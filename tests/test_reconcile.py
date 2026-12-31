"""Reconciliation rules (app/connectors/reconcile.py) and the connector registry, with a fake connector."""
from __future__ import annotations

from datetime import datetime

import pytest
from lxml.html import document_fromstring

from app.connectors import registry
from app.connectors.base import Connector, ConnectorError, DiscoveredDevice, DiscoveredSoftware
from app.models import Asset, AuditEvent, Integration, IntegrationRun, SourceRecord, User
from app.connectors.reconcile import execute_sync, match_asset, run_sync
from tests.html_query import one, text

T1 = datetime(2026, 11, 1, 9, 0)
T2 = datetime(2026, 11, 2, 9, 0)


class FakeConnector(Connector):
    kind = "fake"
    provides_software = False

    def __init__(self, devices=(), software=(), fail_after: int | None = None, error: Exception | None = None,
                 secrets: dict | None = None):
        super().__init__({}, secrets or {"client_secret": "s3cr3t-value"}, client=object())
        self.devices, self.software = list(devices), software
        self.fail_after, self.error = fail_after, error
        self.provides_software = bool(software)

    def test(self) -> str:
        return "ok"

    def fetch_devices(self):
        for i, dev in enumerate(self.devices):
            if self.fail_after is not None and i == self.fail_after:
                raise self.error or ConnectorError("boom")
            yield dev

    def fetch_software(self):
        self.inventory_complete = False
        yield from self.software
        self.inventory_complete = True


def dev(source="intune", ext="d1", **kw) -> DiscoveredDevice:
    return DiscoveredDevice(source=source, external_id=ext, **kw)


@pytest.fixture()
def integration(db):
    def _make(kind="intune") -> Integration:
        row = Integration(kind=kind, enabled=True, settings={})
        db.add(row)
        db.commit()
        return row
    return _make


def sync(db, integration_row, *devices, software=()):
    result = run_sync(db, integration_row, FakeConnector(devices, software), f"connector:{integration_row.kind}")
    db.commit()
    return result


# ----------------------------------------------------------------- creation
def test_unknown_device_becomes_discovered_asset(db, integration):
    intune = integration("intune")
    result = sync(db, intune, dev(hostname="LT-001.example.local", serial_number="ABC123", last_seen=T1,
                                  assigned_user_email="Admin@Example.test", extra={"form": "mobile"}))
    assert (result.fetched, result.created) == (1, 1)
    asset = db.query(Asset).one()
    assert asset.discovered is True and asset.source == "intune"
    assert asset.asset_tag == "HW-000001" and asset.category == "hardware" and asset.subtype == "Mobile device"
    assert asset.owner_id is None and asset.classification is None
    assert asset.assigned_user_id == db.query(User).filter_by(email="admin@example.test").one().id
    record = db.query(SourceRecord).one()
    assert record.asset_id == asset.id and record.payload["last_seen"] == T1.isoformat()
    assert db.query(AuditEvent).filter_by(action="create", actor="connector:intune").count() == 1


def test_resync_without_changes_writes_no_update_audit(db, integration):
    intune = integration("intune")
    sync(db, intune, dev(hostname="lt-001", last_seen=T1))
    result = sync(db, intune, dev(hostname="lt-001", last_seen=T2))
    assert (result.created, result.updated, result.unchanged) == (0, 0, 1)
    assert db.query(Asset).one().last_seen == T2
    assert db.query(AuditEvent).filter_by(action="update").count() == 0


def test_virtual_device_goes_to_virtual_category_and_tags_continue(db, integration, make_asset):
    make_asset(category="virtual")  # VM-000001 already used
    sync(db, integration("tenable"), dev("tenable", "t1", hostname="vm1", is_virtual=True),
         dev("tenable", "t2", hostname="vm2", is_virtual=True))
    tags = sorted(a.asset_tag for a in db.query(Asset).filter_by(source="tenable"))
    assert tags[0].endswith("000002") and tags[1].endswith("000003")


def test_retired_in_source_is_not_created(db, integration):
    result = sync(db, integration("tenable"), dev("tenable", "gone", hostname="old", retired_in_source=True))
    assert (result.created, result.skipped) == (0, 1)
    assert db.query(Asset).count() == 0


# ----------------------------------------------------------------- matching
@pytest.mark.parametrize(
    ("asset_kw", "dev_kw", "reason"),
    [
        ({"entra_device_id": "AAAA-BBBB-CCCC-DDDD"}, {"entra_device_id": "aaaa-bbbb-cccc-dddd"}, "entra_device_id"),
        ({"serial_number": " SN-42 "}, {"serial_number": "sn-42"}, "serial"),
        ({"mac_addresses": ["AA-BB-CC-DD-EE-FF"]}, {"mac_addresses": ["aa:bb:cc:dd:ee:ff"]}, "mac"),
        ({"hostname": "WS-9.example.local"}, {"hostname": "ws-9"}, "hostname"),
    ],
)
def test_match_steps(db, make_asset, asset_kw, dev_kw, reason):
    asset = make_asset(name="Manual", **asset_kw)
    found, why = match_asset(db, dev(**dev_kw))
    assert (found.id if found else None, why) == (asset.id, reason)


def test_placeholder_serial_never_matches(db, make_asset):
    make_asset(serial_number="To be filled by O.E.M.")
    assert match_asset(db, dev(serial_number="To be filled by O.E.M."))[1] == "none"


def test_serial_match_only_among_device_categories(db, make_asset):
    make_asset(category="software", serial_number="LIC-1")
    assert match_asset(db, dev(serial_number="LIC-1"))[1] == "none"


def test_serial_match_refused_when_the_entra_device_ids_differ(db, integration, make_asset, admin_client):
    """#114: a cloned VM keeps its template's serial; differing Entra device ids say it is another machine."""
    template = make_asset(name="Template", category="virtual", serial_number="VMware-42 11",
                          entra_device_id="11111111-aaaa-bbbb-cccc-000000000001")
    found, why = match_asset(db, dev(serial_number="vmware-42 11", entra_device_id="11111111-AAAA-BBBB-CCCC-000000000002"))
    assert found is None and why == f"conflict:{template.asset_tag}:serial:different Entra device id"
    result = sync(db, integration("intune"), dev("intune", "clone", serial_number="VMware-42 11",
                                                 entra_device_id="11111111-aaaa-bbbb-cccc-000000000002"))
    assert (result.created, result.conflicts) == (1, 1)
    clone = db.query(Asset).filter_by(source="intune").one()
    assert f"same serial number as {template.asset_tag} but different Entra device id" in clone.notes
    for tab in ("history", "discovery"):
        page = admin_client.get(f"/assets/{clone.id}?tab={tab}").text
        assert "Why the records were kept apart" in page and "Same serial number, different Entra device id." in page
        headings = document_fromstring(page).iter("h2")
        heading = one([h for h in headings if text(h) == "Why the records were kept apart"], "separation heading")
        links = heading.getparent().xpath(".//a[@href=$url]", url=f"/assets/{template.id}")
        assert text(one(links, "other record")) == template.asset_tag


@pytest.mark.parametrize("asset_entra,dev_entra", [(None, "E-2"), ("E-1", None), ("e-1 ", "E-1")])
def test_serial_match_stands_without_a_contradicting_entra_id(db, make_asset, asset_entra, dev_entra):
    """#114: a re-enrolled device (new id in Intune or Defender, same serial) still finds its asset."""
    asset = make_asset(name="Laptop", serial_number="SN-114", entra_device_id=asset_entra)
    found, why = match_asset(db, dev(serial_number="sn-114", entra_device_id=dev_entra))
    assert (found.id if found else None, why) == (asset.id, "entra_device_id" if asset_entra and dev_entra else "serial")


def test_shared_serial_filter_lists_possible_duplicates(db, make_asset):
    """#114: the asset list's "Shares a serial number" filter, compared as the connectors compare serials."""
    from app.models import today_utc
    from app.register.services import assets as asset_service

    a = make_asset(name="Clone A", category="virtual", serial_number="VM-1")
    b = make_asset(name="Clone B", category="virtual", serial_number=" vm-1 ")
    make_asset(name="Alone", category="hardware", serial_number="SN-ALONE")
    make_asset(name="OEM 1", category="hardware", serial_number="To be filled by O.E.M.")
    make_asset(name="OEM 2", category="hardware", serial_number="To be filled by O.E.M.")
    make_asset(name="Zeros 1", category="hardware", serial_number="0000000")
    make_asset(name="Zeros 2", category="hardware", serial_number="0000000")
    make_asset(name="Licence 1", category="software", serial_number="KEY-1")
    make_asset(name="Licence 2", category="software", serial_number="KEY-1")
    gone = make_asset(name="Clone C", category="virtual", serial_number="VM-2")
    make_asset(name="Clone D", category="virtual", serial_number="VM-2", lifecycle_stage="disposed")
    clause = asset_service.filter_clause("shared_serial", today_utc())
    assert {x.id for x in db.query(Asset).filter(clause)} == {a.id, b.id}
    assert gone.id not in {x.id for x in db.query(Asset).filter(clause)}


def test_ambiguous_hostname_creates_new_asset_with_note(db, integration, make_asset):
    make_asset(hostname="dup.example.local")
    make_asset(hostname="DUP")
    result = sync(db, integration("defender"), dev("defender", "m1", hostname="dup"))
    assert (result.created, result.ambiguous) == (1, 1)
    new = db.query(Asset).filter_by(source="defender").one()
    assert "more than one existing asset" in new.notes


def test_source_record_wins_over_other_keys(db, integration, make_asset):
    intune = integration("intune")
    sync(db, intune, dev(hostname="first"))
    other = make_asset(hostname="renamed")
    sync(db, intune, dev(hostname="renamed"))  # same external id, new name
    assert db.query(Asset).filter_by(source="intune").count() == 1
    assert db.query(SourceRecord).one().asset_id != other.id


# ------------------------------------------------------------ field ownership
def test_matched_asset_keeps_human_fields_and_fills_blanks_only(db, integration, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    asset = make_asset(name="CEO laptop", serial_number="SN-1", owner_id=admin.id, classification="Confidential",
                       lifecycle_stage="in_use", manufacturer="Dell", notes="Keep")
    sync(db, integration("intune"), dev(serial_number="sn-1", hostname="ceo-lt", manufacturer="Lenovo",
                                        model="X1", os_name="Windows", os_version="11", last_seen=T1))
    db.refresh(asset)
    assert (asset.owner_id, asset.classification, asset.notes, asset.name) == (admin.id, "Confidential", "Keep", "CEO laptop")
    assert asset.serial_number == "SN-1" and asset.manufacturer == "Dell"      # not overwritten
    assert (asset.hostname, asset.model) == ("ceo-lt", "X1")                    # blanks filled
    assert (asset.os_name, asset.os_version, asset.last_seen) == ("Windows", "11", T1)
    assert asset.discovered is False and asset.source == "manual"
    update = db.query(AuditEvent).filter_by(action="update").one()
    assert set(update.changes) >= {"hostname", "model", "os_name"} and "last_seen" not in update.changes


def test_source_priority_stops_flapping(db, integration, make_asset):
    asset = make_asset(hostname="srv-1")
    sync(db, integration("intune"), dev("intune", "i1", hostname="srv-1", os_name="Windows Server 2022"))
    sync(db, integration("tenable"), dev("tenable", "t1", hostname="srv-1", os_name="Microsoft Windows"))
    db.refresh(asset)
    assert asset.os_name == "Windows Server 2022"
    assert asset.attributes["field_sources"]["os_name"] == "intune"


def test_mac_addresses_are_unioned(db, integration, make_asset):
    asset = make_asset(hostname="pc", mac_addresses=["aa:bb:cc:dd:ee:01"])
    sync(db, integration("defender"), dev("defender", "m", hostname="pc", mac_addresses=["AA-BB-CC-DD-EE-02"]))
    db.refresh(asset)
    assert asset.mac_addresses == ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]


def test_disposed_asset_still_reporting_is_flagged(db, integration, make_asset):
    make_asset(hostname="binned", lifecycle_stage="disposed")
    result = sync(db, integration("defender"), dev("defender", "m", hostname="binned"))
    assert result.reappeared == 1 and "disposed" in result.notes[0]
    assert db.query(Asset).count() == 1


# ------------------------------------------------------------------ software
def test_software_ingests_into_unified_inventory_without_flat_assets(db, integration):
    """Wave 15 (Item 21): all connectors ingest software into SoftwareSnapshot/SoftwareObservation, never flat software assets."""
    from app.models import SoftwareObservation, SoftwareSnapshot

    tool = integration("vcenter")
    software = [
        DiscoveredSoftware("vcenter", "Microsoft", "Edge", "120.0", "m1"),
        DiscoveredSoftware("vcenter", "microsoft", "edge", "121.0", "m2"),
        DiscoveredSoftware("vcenter", "Microsoft", "Edge", "121.0", "m3"),
    ]
    result = sync(db, tool, dev("vcenter", "m1", hostname="a"), software=software)
    assert result.software_titles == 0
    assert db.query(Asset).filter_by(category="software").count() == 0
    assert db.query(SoftwareSnapshot).filter_by(integration_id=tool.id, complete=True).count() == 1
    obs = db.query(SoftwareObservation).filter_by(integration_id=tool.id, closed_at=None).all()
    assert len(obs) == 3
    sync(db, tool, dev("vcenter", "m1", hostname="a"), software=software[:1])
    assert db.query(Asset).filter_by(category="software").count() == 0
    assert db.query(SoftwareObservation).filter_by(integration_id=tool.id, device="m1", closed_at=None).count() == 1


def test_a_device_whose_only_match_was_deleted_mid_sync_matches_nothing(db, make_asset):
    from app.connectors.reconcile import _Index

    asset = make_asset(name="Gone soon", serial_number="SN-GONE")
    index = _Index(db)
    db.delete(asset)
    db.flush()
    assert match_asset(db, dev(serial_number="sn-gone"), index) == (None, "none")


def test_nul_characters_in_a_vendors_text_are_dropped_not_stored(db, integration):
    nul = chr(0)
    sync(db, integration("intune"), dev(hostname=f"lt{nul}-001", serial_number=f"S{nul}N1", model=f"M{nul}1",
                                        mac_addresses=[f"aa:bb{nul}"], extra={f"k{nul}": [f"v{nul}"]}))
    asset = db.query(Asset).one()
    assert asset.name and nul not in asset.name and nul not in (asset.serial_number or "")
    assert db.query(SourceRecord).one().payload["extra"] == {"k": ["v"]}


def test_a_failing_service_desk_check_does_not_undo_a_finished_sync(db, integration, monkeypatch):
    from app.connectors import reconcile

    def broken(_db):
        raise RuntimeError("service desk down")

    monkeypatch.setattr(reconcile.service_desk, "check_after_sync", broken)
    intune = integration("intune")
    run = execute_sync(db, intune, FakeConnector([dev(hostname="x")]), "admin@example.test")
    assert run is not None and run.status == "ok"
    db.expire_all()
    assert db.query(IntegrationRun).one().status == "ok" and db.query(Asset).count() == 1


# --------------------------------------------------------------- execute_sync
def test_execute_sync_records_a_successful_run(db, integration):
    intune = integration("intune")
    run = execute_sync(db, intune, FakeConnector([dev(hostname="x")]), "admin@example.test")
    assert (run.status, run.fetched, run.created) == ("ok", 1, 1)
    assert intune.last_status == "ok" and intune.last_run_at is not None
    assert db.query(AuditEvent).filter_by(action="sync", entity_type="integration").count() == 1


def test_failed_sync_rolls_back_everything_and_scrubs_secrets(db, integration):
    intune = integration("intune")
    connector = FakeConnector([dev(ext="a", hostname="a"), dev(ext="b", hostname="b")], fail_after=1,
                              error=ConnectorError("token s3cr3t-value rejected"))
    run = execute_sync(db, intune, connector, "admin@example.test")
    assert run.status == "error" and "s3cr3t-value" not in run.error and "***" in run.error
    assert db.query(Asset).count() == 0 and db.query(SourceRecord).count() == 0
    assert db.query(Integration).one().last_status == "error"


def test_unexpected_error_message_is_generic(db, integration):
    run = execute_sync(db, integration("intune"), FakeConnector([dev()], fail_after=0, error=KeyError("s3cr3t-value")),
                       "admin@example.test")
    assert run.status == "error" and run.error.startswith("Internal error (KeyError)")


def test_wrong_source_in_connector_output_fails_the_run(db, integration):
    run = execute_sync(db, integration("intune"), FakeConnector([dev(source="snow")]), "admin@example.test")
    assert run.status == "error" and "expected 'intune'" in run.error


def test_second_sync_refused_while_one_is_running(app, db, integration):
    """2.14.0: "running" means a live process holds the run's lock, not just a row saying so."""
    from sqlalchemy import text

    from app.connectors.reconcile import RUN_LOCK_CLASS

    intune = integration("intune")
    run = IntegrationRun(integration_id=intune.id, status="running")
    db.add(run)
    db.commit()
    with app.state.engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": run.id})
        try:
            with pytest.raises(ValueError, match="already running"):
                execute_sync(db, intune, FakeConnector([]), "admin@example.test")
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": run.id})
    # With nobody holding the lock the row is a dead run: the next sync marks it abandoned and runs.
    new = execute_sync(db, intune, FakeConnector([]), "admin@example.test")
    db.refresh(run)
    assert new.status == "ok" and run.status == "error" and run.error.startswith("Abandoned")


# ------------------------------------------------------------------ registry
def test_registry_rejects_unknown_kind():
    with pytest.raises(ValueError, match="Unknown connector kind"):
        registry.get_connector_class("nope")


def test_build_connector_needs_encryption_key_for_stored_secrets(db, integration):
    row = integration("intune")
    row.secrets_encrypted = "gAAAA-not-really"
    with pytest.raises(ValueError):
        registry.build_connector(row, None)


def test_connector_http_setting_needs_the_deployment_switch(db, integration):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Snow connector requires Assizio Intelligence")
    row = integration("snow")
    row.settings = {"base_url": "http://slm.example.local", "username": "u", "allow_http": "yes"}
    assert registry.build_connector(row, None).settings["allow_http"] == "no"
    assert registry.build_connector(row, None, allow_http=True).settings["allow_http"] == "yes"


def test_build_connector_wrong_key_is_a_value_error(db, integration, app):
    from cryptography.fernet import Fernet

    from app.security import SecretBox

    row = integration("intune")
    row.secrets_encrypted = SecretBox(Fernet.generate_key().decode()).encrypt({"client_secret": "x"})
    with pytest.raises(ValueError, match="cannot be decrypted"):
        registry.build_connector(row, app.state.secret_box)
