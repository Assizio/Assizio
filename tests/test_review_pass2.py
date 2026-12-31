"""Regression tests for the findings of code review pass 2 (data model, migrations, integrity)."""

from __future__ import annotations

import threading
import time

from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app import constants, migrate
from app.db import make_session_factory
from app.models import Asset, AuditEvent, Integration, IntegrationRun, Supplier, utcnow
from app.connectors.reconcile import execute_sync, match_asset, run_sync
from app.platform.services import csvio
from app.register.services.assets import apply_asset_form, next_asset_tag

from .test_reconcile import FakeConnector, dev


def _integration(db, kind="intune") -> Integration:
    row = Integration(kind=kind, enabled=True, settings={})
    db.add(row)
    db.commit()
    return row


def _sync(db, integration, *devices):
    result = run_sync(db, integration, FakeConnector(devices), f"connector:{integration.kind}")
    db.commit()
    return result


def _blocked(engine, sql: str) -> str | None:
    """Run ``sql`` on a second connection with a 200 ms lock timeout; the error text if a lock blocked it."""
    with engine.connect() as conn:
        conn.execute(text("SET lock_timeout = '200ms'"))
        try:
            conn.execute(text(sql))
            conn.commit()
        except OperationalError as exc:
            conn.rollback()
            if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
                return str(exc.orig)
            raise
    return None


def _form(asset: Asset, **kw) -> dict:
    base = {"name": asset.name, "category": asset.category, "lifecycle_stage": asset.lifecycle_stage,
            "currency": asset.currency or "GBP", "os_name": asset.os_name or "", "os_version": asset.os_version or "",
            "ip_addresses": ", ".join(asset.ip_addresses or []), "hostname": asset.hostname or "",
            "serial_number": asset.serial_number or ""}
    base.update(kw)
    return base


# --------------------------------------------- 1. manual edits survive syncs
def test_manual_os_edit_survives_the_next_sync_and_clearing_hands_it_back(db, settings):
    intune = _integration(db)
    _sync(db, intune, dev(ext="d1", hostname="lt-1", serial_number="SN1", os_name="Windows", os_version="10.0.19045"))
    asset = db.query(Asset).one()
    assert apply_asset_form(asset, _form(asset, os_version="11 24H2 (checked by hand)"), db, settings) == []
    db.commit()
    assert asset.attributes["field_sources"]["os_version"] == constants.MANUAL_SOURCE
    assert asset.attributes["field_sources"]["os_name"] == "intune"  # unchanged field keeps its owner

    _sync(db, intune, dev(ext="d1", hostname="lt-1", serial_number="SN1", os_name="Windows", os_version="10.0.19045"))
    db.refresh(asset)
    assert asset.os_version == "11 24H2 (checked by hand)"

    assert apply_asset_form(asset, _form(asset, os_version=""), db, settings) == []
    db.commit()
    assert "os_version" not in asset.attributes["field_sources"]
    _sync(db, intune, dev(ext="d1", hostname="lt-1", serial_number="SN1", os_name="Windows", os_version="10.0.26100"))
    db.refresh(asset)
    assert asset.os_version == "10.0.26100"


def test_unchanged_edit_does_not_claim_connector_fields(db, settings):
    intune = _integration(db)
    _sync(db, intune, dev(ext="d1", hostname="lt-1", os_name="Windows", ip_addresses=["10.0.0.5"]))
    asset = db.query(Asset).one()
    assert apply_asset_form(asset, _form(asset, notes="just a note"), db, settings) == []
    assert asset.attributes["field_sources"] == {"os_name": "intune", "ip_addresses": "intune", "hostname": "intune"}


# --------------------------------------------- 2. weak keys never merge different machines
def test_hostname_match_with_different_serial_creates_a_new_asset_with_a_note(db):
    intune = _integration(db)
    _sync(db, intune, dev(ext="d1", hostname="srv01.contoso.com", serial_number="SER-A"))
    first = db.query(Asset).one()
    result = _sync(db, intune, dev(ext="d2", hostname="SRV01", serial_number="SER-B"))
    assert result.created == 1 and result.conflicts == 1
    second = db.query(Asset).filter(Asset.id != first.id).one()
    assert first.asset_tag in second.notes and "different serial number" in second.notes


def test_mac_match_to_an_asset_already_linked_to_another_device_of_that_source_is_a_conflict(db):
    """A shared docking station MAC must not merge two Defender devices."""
    defender = _integration(db, "defender")
    _sync(db, defender, dev(source="defender", ext="m1", hostname="pc-a", mac_addresses=["00:11:22:33:44:55"]))
    asset, reason = match_asset(db, dev(source="defender", ext="m2", hostname="pc-b", mac_addresses=["00-11-22-33-44-55"]))
    assert asset is None and reason.startswith("conflict:") and "already linked to another defender device" in reason


def test_weak_match_without_contradiction_still_merges(db, make_asset):
    asset = make_asset(category="hardware", hostname="lt-9", serial_number=None)
    found, reason = match_asset(db, dev(ext="x9", hostname="lt-9.example.local", serial_number="NEW123"))
    assert found.id == asset.id and reason == "hostname"


# --------------------------------------------- 3. tag allocation cannot collide
def test_concurrent_tag_allocations_get_different_tags(app):
    factory = make_session_factory(app.state.engine)
    tags, errors = [], []
    first_allocated = threading.Event()

    def worker(name: str, pause: float, wait_for_first: bool) -> None:
        db = factory()
        try:
            if wait_for_first:
                first_allocated.wait(5)
            tag = next_asset_tag(db, "hardware")
            if not wait_for_first:
                first_allocated.set()
            time.sleep(pause)  # hold the transaction open, as a slow request or sync would
            db.add(Asset(asset_tag=tag, name=name, category="hardware"))
            db.commit()
            tags.append(tag)
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))
        finally:
            db.close()

    a = threading.Thread(target=worker, args=("A", 0.5, False))
    b = threading.Thread(target=worker, args=("B", 0.0, True))
    a.start(), b.start()
    a.join(10), b.join(10)
    assert errors == []
    assert sorted(tags) == ["HW-000001", "HW-000002"]


def test_sync_fetches_everything_before_taking_the_write_lock(app, db):
    """While the connector is still fetching, other writers must not be blocked: the sync takes
    no row lock (here the hardware tag counter a new device needs) until it has everything."""
    integration = _integration(db)
    blocked = []

    class SlowConnector(FakeConnector):
        def fetch_devices(self):
            yield dev(ext="d1", hostname="new-1")
            problem = _blocked(app.state.engine, "UPDATE tag_counters SET last = last WHERE prefix = 'HW'")
            if problem:
                blocked.append(problem)
            yield dev(ext="d2", hostname="new-2")

    run_sync(db, integration, SlowConnector(), "connector:intune")
    db.commit()
    assert blocked == []
    assert db.query(Asset).count() == 2


# --------------------------------------------- 4. downgrade keeps foreign key links
def test_downgrade_keeps_supplier_links(empty_engine):
    engine = empty_engine
    migrate.upgrade(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO suppliers (name, processes_personal_data, dpa_in_place) VALUES ('Dell', false, false)"))
        supplier_id = conn.execute(text("SELECT id FROM suppliers")).scalar_one()
        conn.execute(text(
            "INSERT INTO assets (asset_tag, name, category, lifecycle_stage, currency, source, discovered, "
            "contains_personal_data, created_at, updated_at, supplier_id) VALUES ('HW-000001', 'Laptop', 'hardware', "
            "'in_use', 'GBP', 'manual', false, false, '2026-11-01', '2026-11-01', :s)"), {"s": supplier_id})
    migrate.downgrade(engine, "0001")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT supplier_id FROM assets")).scalar_one() == supplier_id
    migrate.upgrade(engine)
    assert migrate.pending_model_changes(engine) == []


# --------------------------------------------- 5. CSV round trip
def test_csv_round_trip_keeps_values_that_start_with_a_quote():
    values = ["'=SUM(1)", "=1+1", "'plain quote", "'", "-see notes", "@x"]
    exported = [csvio.neutralise(v) for v in values]
    assert exported[0] == "''=SUM(1)" and exported[3] == "'"
    assert [csvio._unquote(v) for v in exported] == values


# --------------------------------------------- 6. length limits
def test_free_text_longer_than_its_column_is_rejected(db, settings):
    asset = Asset(asset_tag="HW-000009")
    errors = apply_asset_form(asset, {"name": "X", "category": "hardware", "lifecycle_stage": "in_use",
                                      "currency": "GBP", "serial_number": "S" * 121, "tags": ",".join(f"t{i}" for i in range(65))},
                              db, settings)
    assert "Serial number must be at most 120 characters." in errors
    assert any(e.startswith("Tags: at most 64 entries") for e in errors)


def test_connector_values_are_cut_to_column_width(db):
    intune = _integration(db)
    _sync(db, intune, dev(ext="long", hostname="h1", os_name="W" * 300, model="M" * 250))
    asset = db.query(Asset).one()
    assert len(asset.os_name) == 200 and len(asset.model) == 200


# --------------------------------------------- 7. "already running" guard releases its lock
def test_refused_sync_releases_the_write_lock(app, db):
    integration = _integration(db)
    running = IntegrationRun(integration_id=integration.id, status="running", started_at=utcnow())
    db.add(running)
    db.commit()
    from app.connectors.reconcile import RUN_LOCK_CLASS  # 2.14.0: a live sync holds its run lock
    from sqlalchemy import text as sql_text
    holder = app.state.engine.connect()
    holder.execute(sql_text("SELECT pg_advisory_lock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": running.id})
    try:
        execute_sync(db, integration, FakeConnector(), "tester")
        raise AssertionError("expected the guard to refuse")
    except ValueError as exc:
        assert "already running" in str(exc)
    finally:
        holder.invalidate()
        holder.close()
    # The guard locked the integration row; a refusal must release it.
    assert _blocked(app.state.engine, f"UPDATE integrations SET last_status = last_status WHERE id = {integration.id}") is None
    assert db.query(AuditEvent).count() == 0
    assert db.query(Supplier).count() == 0
