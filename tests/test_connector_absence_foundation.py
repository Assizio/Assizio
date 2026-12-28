"""Retiring machines a connector keeps missing (2.21.0, FINAL): the retire fields in connectors/base.py
on vCenter, Configuration Manager and Azure, app/connectors/services/source_presence.py (due_for_retirement,
retire_missing_machines) and the step reconcile.execute_sync runs after a successful sync.

Core's tests. Those that need ee/ are in ee/tests/test_connector_absence_foundation.py.
"""

from __future__ import annotations

import datetime as dt

import pytest

from app.connectors import base
from app.connectors.base import DiscoveredDevice
from app.connectors.reconcile import execute_sync
from app.connectors.services import source_presence
from app.models import Asset, AssetCheckout, AuditEvent, Integration, IntegrationRun, SourceRecord, utcnow


def _integration(db, kind="vcenter", **settings) -> Integration:
    integration = Integration(kind=kind, enabled=True, settings=settings)
    db.add(integration)
    db.flush()
    now = utcnow()
    db.add(IntegrationRun(integration_id=integration.id, status="ok", started_at=now - dt.timedelta(hours=1),
                          finished_at=now - dt.timedelta(minutes=50)))
    db.commit()
    return integration


def _missing(db, make_asset, name, days, kind="vcenter", stage="in_use"):
    """An asset the source last listed `days` ago."""
    asset = make_asset(name=name, category="virtual", lifecycle_stage=stage)
    seen = utcnow() - dt.timedelta(days=days)
    # 2.47.0: a record belongs to the connection that listed it (the first of its kind here).
    owner = db.query(Integration).filter_by(kind=kind).order_by(Integration.id).first()
    db.add(SourceRecord(source=kind, external_id=f"{kind}:{name}", asset_id=asset.id, last_seen=seen, synced_at=seen,
                        integration_id=owner.id if owner else None))
    db.commit()
    return asset


def _due(db, kind="vcenter", grace=7, after=30):
    return [row.asset.name for row in source_presence.due_for_retirement(db, kind, grace, after)]


def test_readers_default_to_off_and_thirty_days():
    assert base.retire_missing({}) is False and base.retire_missing({"retire_missing": "no"}) is False
    assert base.retire_missing({"retire_missing": "yes"}) is True
    assert base.retire_after_days({}) == 30 == base.retire_after_days({"retire_after_days": "0"})
    assert base.retire_after_days({"retire_after_days": "731"}) == 30
    assert base.retire_after_days({"retire_after_days": "90"}) == 90
    assert base.retire_after_days({"retire_after_days": "\u0661\u0662"}) == 30  # non-ASCII digits


# --------------------------------------------------------------------------- who is due
def test_due_after_the_review_period_and_the_further_days(db, make_asset):
    _integration(db)
    _missing(db, make_asset, "gone38", 38)
    _missing(db, make_asset, "gone36", 36)
    _missing(db, make_asset, "gone10", 10)
    assert _due(db) == ["gone38"]
    assert _due(db, after=2) == ["gone38", "gone36", "gone10"]


def test_only_assets_in_use_are_retired(db, make_asset):
    _integration(db)
    for stage in ("in_stock", "in_repair", "planned", "ordered", "in_use"):
        _missing(db, make_asset, f"m-{stage}", 60, stage=stage)
    assert _due(db) == ["m-in_use"]


def test_an_open_check_out_keeps_the_asset(db, make_asset):
    _integration(db)
    out = _missing(db, make_asset, "out", 60)
    back = _missing(db, make_asset, "back", 60)
    now = utcnow()
    db.add_all([AssetCheckout(asset_id=out.id, recipient_email="a@example.test", recipient_name="A",
                              checked_out_at=now - dt.timedelta(days=90), checked_out_by="admin@example.test"),
                AssetCheckout(asset_id=back.id, recipient_email="b@example.test", recipient_name="B",
                              checked_out_at=now - dt.timedelta(days=90), checked_out_by="admin@example.test",
                              returned_at=now - dt.timedelta(days=80))])
    db.commit()
    assert _due(db) == ["back"]


def test_another_tool_that_still_sees_the_machine_keeps_it(db, make_asset):
    _integration(db)
    alive = _missing(db, make_asset, "alive", 60)
    stale = _missing(db, make_asset, "stale", 60)
    now = utcnow()
    db.add(SourceRecord(source="defender", external_id="d1", asset_id=alive.id, last_seen=now - dt.timedelta(days=1),
                        synced_at=now - dt.timedelta(hours=2)))
    # Listed by Defender's last sync, but with no activity for 50 days: not alive.
    db.add(SourceRecord(source="defender", external_id="d2", asset_id=stale.id, last_seen=now - dt.timedelta(days=50),
                        synced_at=now - dt.timedelta(hours=2)))
    db.commit()
    assert _due(db) == ["stale"]


def test_nothing_is_due_without_a_successful_sync(db, make_asset):
    integration = Integration(kind="vcenter", enabled=True, settings={"retire_missing": "yes"})
    db.add(integration)
    db.flush()
    db.add(IntegrationRun(integration_id=integration.id, status="error", started_at=utcnow()))
    db.commit()
    _missing(db, make_asset, "old", 90)
    assert _due(db) == []


# --------------------------------------------------------------------------- retiring
def test_off_by_default_nothing_changes(db, make_asset):
    integration = _integration(db)
    asset = _missing(db, make_asset, "gone", 90)
    assert source_presence.retire_missing_machines(db, integration) == source_presence.RetireOutcome()
    db.refresh(asset)
    assert asset.lifecycle_stage == "in_use"


def test_retires_with_an_audit_entry_and_deletes_nothing(db, make_asset):
    integration = _integration(db, retire_missing="yes")
    asset = _missing(db, make_asset, "gone", 90)
    keep = _missing(db, make_asset, "recent", 20)
    outcome = source_presence.retire_missing_machines(db, integration)
    assert outcome.retired == (asset.asset_tag,) and outcome.held is None
    db.expire_all()
    assert db.get(Asset, asset.id).lifecycle_stage == "retired"
    assert db.get(Asset, keep.id).lifecycle_stage == "in_use"
    event = db.query(AuditEvent).filter(AuditEvent.entity_type == "asset", AuditEvent.entity_id == asset.id,
                                        AuditEvent.action == "retire").one()
    assert event.actor == "connector:vcenter" and "not reported by vCenter for 90 days" in event.summary
    assert event.changes["lifecycle_stage"] == ["in_use", "retired"]
    assert db.query(SourceRecord).filter(SourceRecord.asset_id == asset.id).count() == 1


def test_the_per_connector_periods_are_used(db, make_asset):
    integration = _integration(db, "configmgr", retire_missing="yes", missing_after_days="2", retire_after_days="3")
    gone = _missing(db, make_asset, "cm-gone", 6, kind="configmgr")
    _missing(db, make_asset, "cm-recent", 4, kind="configmgr")
    assert source_presence.retire_missing_machines(db, integration).retired == (gone.asset_tag,)


def test_too_many_at_once_retires_nothing(db, make_asset):
    integration = _integration(db, retire_missing="yes")
    for n in range(source_presence.RETIRE_FLOOR + 1):
        _missing(db, make_asset, f"bulk{n}", 60)
    outcome = source_presence.retire_missing_machines(db, integration)
    assert outcome.retired == () and "11 machines are due, more than the 10" in outcome.held
    assert db.query(Asset).filter(Asset.lifecycle_stage == "retired").count() == 0
    held = db.query(AuditEvent).filter(AuditEvent.action == "retire_held").one()
    assert held.entity_type == "integration" and held.entity_id == integration.id


def test_the_limit_grows_with_the_estate(db, make_asset):
    _integration(db)
    assert source_presence.retire_limit(db, "vcenter") == source_presence.RETIRE_FLOOR
    for n in range(150):
        asset = make_asset(name=f"vm{n}", category="virtual")
        db.add(SourceRecord(source="vcenter", external_id=f"vm{n}", asset_id=asset.id, synced_at=utcnow()))
    db.commit()
    assert source_presence.retire_limit(db, "vcenter") == 15


# --------------------------------------------------------------------------- after a sync
class StaticConnector:
    provides_software = False
    secrets: dict = {}

    def __init__(self, devices, fail=False):
        self.devices, self.fail = devices, fail

    def fetch_devices(self):
        if self.fail:
            from app.connectors.base import ConnectorError

            raise ConnectorError("vCenter refused the sign-in")
        return iter(self.devices)

    def fetch_software(self):
        return iter(())


def _device(name):
    return DiscoveredDevice(source="vcenter", external_id=f"vcenter:{name}", hostname=f"{name}.example.local",
                            is_virtual=True, last_seen=utcnow())


def test_a_successful_sync_retires_and_says_so_on_the_run(db, make_asset):
    integration = _integration(db, retire_missing="yes")
    gone = _missing(db, make_asset, "gone", 90)
    run = execute_sync(db, integration, StaticConnector([_device("still-here")]), actor="test")
    db.expire_all()
    run = db.get(IntegrationRun, run.id)
    assert run.status == "ok" and f"Retired 1 missing for too long: {gone.asset_tag}." in run.error
    assert db.get(Asset, gone.id).lifecycle_stage == "retired"


def test_a_failed_sync_retires_nothing(db, make_asset):
    integration = _integration(db, retire_missing="yes")
    gone = _missing(db, make_asset, "gone", 90)
    run = execute_sync(db, integration, StaticConnector([], fail=True), actor="test")
    assert run.status == "error"
    db.expire_all()
    assert db.get(Asset, gone.id).lifecycle_stage == "in_use"


def test_a_failure_while_retiring_leaves_the_sync_ok(db, make_asset, monkeypatch):
    integration = _integration(db, retire_missing="yes")
    gone = _missing(db, make_asset, "gone", 90)

    def boom(*_a, **_k):
        raise RuntimeError("database went away")

    monkeypatch.setattr(source_presence, "retire_missing_machines", boom)
    run = execute_sync(db, integration, StaticConnector([_device("still-here")]), actor="test")
    db.expire_all()
    run = db.get(IntegrationRun, run.id)
    assert run.status == "ok" and "Retiring missing machines failed (RuntimeError)" in run.error
    assert db.get(Asset, gone.id).lifecycle_stage == "in_use"


def test_other_connectors_never_retire(db, make_asset):
    integration = _integration(db, "defender", retire_missing="yes")
    _missing(db, make_asset, "d-gone", 90, kind="defender")
    assert source_presence.retire_missing_machines(db, integration) == source_presence.RetireOutcome()


# --------------------------------------------------------------------------- the list page's context
def test_retire_plan_gives_a_date_or_a_reason(db, make_asset):
    _integration(db)
    gone = _missing(db, make_asset, "gone", 20)
    shelf = _missing(db, make_asset, "shelf", 20, stage="in_stock")
    rows = source_presence.missing_from_source(db, "vcenter", 7)
    plan = source_presence.retire_plan(db, "vcenter", rows, 7, 30)
    assert plan[shelf.id] == source_presence.RetirePlan(None, "Not in use")
    due = plan[gone.id].due_on
    assert plan[gone.id].kept is None and abs((due - utcnow()) - dt.timedelta(days=17)) < dt.timedelta(minutes=5)


def _second_connection(db, kind="vcenter", synced_days=0, **settings):
    """Another connection of the kind, whose last successful sync was ``synced_days`` ago (None: never)."""
    row = Integration(kind=kind, enabled=True, name=f"{kind} 2", name_key=f"{kind} 2", settings=settings)
    db.add(row)
    db.flush()
    if synced_days is not None:
        when = utcnow() - dt.timedelta(days=synced_days)
        db.add(IntegrationRun(integration_id=row.id, status="ok", started_at=when, finished_at=when))
    db.commit()
    return row


def _listed(db, asset, integration, days, name="again"):
    seen = utcnow() - dt.timedelta(days=days)
    db.add(SourceRecord(source=integration.kind, external_id=f"{integration.kind}:{name}:{asset.id}", asset_id=asset.id,
                        last_seen=seen, synced_at=seen, integration_id=integration.id))
    db.commit()


def test_another_connections_sync_never_makes_an_asset_look_missing(db, make_asset):
    _integration(db)  # synced an hour ago, and never listed this asset
    second = _second_connection(db, synced_days=None)
    asset = make_asset(name="vm")
    _listed(db, asset, second, 20)
    assert source_presence.missing_since(db, asset, "vcenter") is None  # no successful sync of its own yet
    when = utcnow() - dt.timedelta(days=20)
    db.add(IntegrationRun(integration_id=second.id, status="ok", started_at=when, finished_at=when))
    db.add(IntegrationRun(integration_id=second.id, status="error", started_at=utcnow(), finished_at=utcnow()))
    db.commit()
    db.query(SourceRecord).update({"synced_at": when + dt.timedelta(minutes=1)})
    db.commit()
    assert source_presence.missing_since(db, asset, "vcenter") is None  # its last good sync listed the asset


# --------------------------------------------------------------------------- partial runs (after 3.19.1)
class SoftwareLeftOut(StaticConnector):
    """Every device read, software not: the run ends partial (one client without a hardware scan date does this)."""

    inventory_omissions = ("Hardware scan date unavailable",)


def _cm_device(name):
    return DiscoveredDevice(source="configmgr", external_id=f"configmgr:{name}", hostname=f"{name}.example.local",
                            last_seen=utcnow())


def _run(db, integration, status, note, hours_ago=0):
    start = utcnow() - dt.timedelta(hours=hours_ago)
    db.add(IntegrationRun(integration_id=integration.id, status=status, error=note, started_at=start,
                          finished_at=start))
    db.commit()


def test_a_partial_run_that_read_every_device_lists_and_retires(db, make_asset):
    integration = _integration(db, "configmgr", retire_missing="yes")
    gone = _missing(db, make_asset, "gone", 90, kind="configmgr")
    run = execute_sync(db, integration, SoftwareLeftOut([_cm_device("still-here")]), actor="test")
    db.expire_all()
    run = db.get(IntegrationRun, run.id)
    assert run.status == "partial" and f"Retired 1 missing for too long: {gone.asset_tag}." in run.error
    assert db.get(Asset, gone.id).lifecycle_stage == "retired"
    assert source_presence.last_successful_sync(db, "configmgr") == run.started_at


@pytest.mark.parametrize("status,note", [
    ("partial", "Configuration Manager file import. 1 device(s). Class coverage unconfirmed. No removals."),
    ("partial", None),
    ("error", f"{source_presence.SOFTWARE_INCOMPLETE} Previous observations retained."),
])
def test_a_run_that_did_not_read_the_device_listing_never_counts(db, make_asset, status, note):
    integration = Integration(kind="configmgr", enabled=True, settings={"retire_missing": "yes"})
    db.add(integration)
    db.commit()
    gone = _missing(db, make_asset, "gone", 90, kind="configmgr")
    _run(db, integration, status, note)
    assert source_presence.last_successful_sync(db, "configmgr") is None
    assert source_presence.missing_from_source(db, "configmgr", 7) == []
    assert source_presence.retire_missing_machines(db, integration) == source_presence.RetireOutcome()
    db.expire_all()
    assert db.get(Asset, gone.id).lifecycle_stage == "in_use"


def test_the_cap_still_holds_a_partial_run(db, make_asset):
    integration = _integration(db, "configmgr", retire_missing="yes")
    for n in range(11):
        _missing(db, make_asset, f"gone-{n:02}", 90, kind="configmgr")
    run = execute_sync(db, integration, SoftwareLeftOut([_cm_device("still-here")]), actor="test")
    db.expire_all()
    assert "Retiring held: 11 machines are due" in db.get(IntegrationRun, run.id).error
    assert db.query(Asset).filter_by(lifecycle_stage="retired").count() == 0
