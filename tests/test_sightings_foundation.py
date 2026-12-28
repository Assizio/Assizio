"""Which tools see each asset (2.7.0): the foundation rules in app/connectors/services/sightings.py (FINAL).

Pins: the "seen" period per tool, synced_at (not the tool's own last-activity date) deciding it,
records retired in the tool never counting, the seen_by / not_seen_by filters on the list, the
export and the API, the asset page rows, migration 0010 and reconcile's retired flag.

Core's tests. Those that need ee/ are in ee/tests/test_sightings_foundation.py.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlsplit

import pytest
from lxml.html import document_fromstring
from sqlalchemy import event

from app.connectors import base
from app.connectors.base import DiscoveredDevice
from app.connectors.reconcile import run_sync
from app.connectors.services import sightings
from app.constants import CONNECTOR_KINDS
from app.models import Integration, SourceRecord, utcnow
from tests.html_query import one, text as node_text  # noqa: F401


NOW = datetime(2026, 11, 27, 12, 0, 0)


_n = [0]


def _integration(db, kind, enabled=True, **settings):
    db.add(Integration(kind=kind, enabled=enabled, settings=settings or {}))
    db.commit()


def _record(db, asset, source, synced_at, last_seen=None, retired=False):
    _n[0] += 1
    db.add(SourceRecord(source=source, external_id=f"{source}-{asset.id}-{_n[0]}", asset_id=asset.id,
                        synced_at=synced_at, last_seen=last_seen, retired_in_source=retired))
    db.commit()


def _ids(query):
    return sorted(a.id for a in query.all())


@pytest.mark.parametrize("raw,days", [(None, 30), ("", 30), ("14", 14), ("1", 1), ("365", 365), ("0", 30),
                                       ("366", 30), ("abc", 30), ("٣", 30), (" 7 ", 7)])
def test_seen_within_days_parses_and_falls_back(raw, days):
    assert base.seen_within_days({"seen_within_days": raw}) == days


@pytest.mark.parametrize("raw,ok", [("", True), (None, True), ("30", True), ("0", False), ("366", False),
                                     ("2.5", False), ("-1", False), ("²", False)])
def test_seen_within_problems(raw, ok):
    assert (base.seen_within_problems({"seen_within_days": raw}) == []) is ok


def test_periods_default_for_tools_not_set_up(db):
    _integration(db, "vcenter", seen_within_days="7")
    days = sightings.periods(db)
    assert days["vcenter"] == 7 and days["tenable"] == 30 and set(days) == set(CONNECTOR_KINDS)


# ------------------------------------------------------------------ parsing
def test_parse_drops_unknown_and_orders_by_kind():
    flt = sightings.parse_tools({"seen_by": ["tenable", "vcenter", "vcenter", "bogus"], "not_seen_by": "defender"})
    assert flt.seen == ("tenable", "vcenter") and flt.not_seen == ("defender",)
    assert flt.query_pairs() == [("seen_by", "tenable"), ("seen_by", "vcenter"), ("not_seen_by", "defender")]
    assert not sightings.parse_tools({}) and sightings.parse_tools({"seen_by": "azure"})


def test_parse_strict_names_the_parameter():
    with pytest.raises(ValueError, match="Unknown seen_by: bogus"):
        sightings.parse_tools({"seen_by": ["bogus"]}, strict=True)
    with pytest.raises(ValueError, match="Unknown not_seen_by"):
        sightings.parse_tools({"not_seen_by": ["x"]}, strict=True)
    with pytest.raises(ValueError, match="both name vcenter"):
        sightings.parse_tools({"seen_by": ["vcenter"], "not_seen_by": ["vcenter"]}, strict=True)


def test_describe():
    flt = sightings.ToolFilter(seen=("vcenter",), not_seen=("tenable", "defender"))
    assert flt.describe() == "Seen by vCenter; not seen by Tenable or Defender"
    assert sightings.ToolFilter(not_seen=("tenable",)).describe() == "Not seen by Tenable"


# ------------------------------------------------------------------ the rules
def test_seen_uses_synced_at_not_the_tools_own_date(db, make_asset):
    from app.models import Asset

    _integration(db, "defender")
    listed_recently = make_asset(name="Listed recently, idle for months")
    _record(db, listed_recently, "defender", NOW - timedelta(days=1), last_seen=NOW - timedelta(days=200))
    active_but_unlisted = make_asset(name="Recent activity, not listed for 40 days")
    _record(db, active_but_unlisted, "defender", NOW - timedelta(days=40), last_seen=NOW - timedelta(days=1))
    query = sightings.apply_tools(db.query(Asset), sightings.ToolFilter(seen=("defender",)), db, NOW)
    assert _ids(query) == [listed_recently.id]


def test_each_tool_uses_its_own_period(db, make_asset):
    from app.models import Asset

    _integration(db, "vcenter", seen_within_days="7")
    _integration(db, "tenable", seen_within_days="60")
    vm = make_asset(name="vm", category="virtual")
    _record(db, vm, "vcenter", NOW - timedelta(days=10))
    _record(db, vm, "tenable", NOW - timedelta(days=50))
    assert _ids(sightings.apply_tools(db.query(Asset), sightings.ToolFilter(seen=("vcenter",)), db, NOW)) == []
    assert _ids(sightings.apply_tools(db.query(Asset), sightings.ToolFilter(seen=("tenable",)), db, NOW)) == [vm.id]
    found = sightings.for_assets(db, [vm.id], NOW)[vm.id]
    assert found["vcenter"].state == "not_recent" and found["vcenter"].period_days == 7
    assert found["tenable"].seen and found["tenable"].period_days == 60


def test_boundary_of_the_period(db, make_asset):
    from app.models import Asset

    _integration(db, "snow", seen_within_days="5")
    on_edge = make_asset(name="edge")
    _record(db, on_edge, "snow", NOW - timedelta(days=5))
    past = make_asset(name="past")
    _record(db, past, "snow", NOW - timedelta(days=5, seconds=1))
    assert _ids(sightings.apply_tools(db.query(Asset), sightings.ToolFilter(seen=("snow",)), db, NOW)) == [on_edge.id]
    found = sightings.for_assets(db, [on_edge.id, past.id], NOW)
    assert found[on_edge.id]["snow"].state == "seen" and found[past.id]["snow"].state == "not_recent"


def test_retired_records_never_count(db, make_asset):
    from app.models import Asset

    _integration(db, "tenable")
    gone = make_asset(name="terminated in Tenable")
    _record(db, gone, "tenable", NOW - timedelta(hours=1), retired=True)
    assert _ids(sightings.apply_tools(db.query(Asset), sightings.ToolFilter(seen=("tenable",)), db, NOW)) == []
    assert _ids(sightings.apply_tools(db.query(Asset), sightings.ToolFilter(not_seen=("tenable",)), db, NOW)) == [gone.id]
    found = sightings.for_assets(db, [gone.id], NOW)[gone.id]["tenable"]
    assert found.state == "retired" and found.listed_at is None and found.records == 1
    # a second, live record of the same asset makes it seen again
    _record(db, gone, "tenable", NOW - timedelta(hours=2))
    assert sightings.for_assets(db, [gone.id], NOW)[gone.id]["tenable"].seen


def test_in_one_tool_but_not_another(db, make_asset):
    from app.models import Asset

    for kind in ("vcenter", "tenable", "defender"):
        _integration(db, kind)
    both = make_asset(name="both", category="virtual")
    _record(db, both, "vcenter", NOW - timedelta(days=1))
    _record(db, both, "tenable", NOW - timedelta(days=1))
    only_vc = make_asset(name="only vcenter", category="virtual")
    _record(db, only_vc, "vcenter", NOW - timedelta(days=1))
    stale_tenable = make_asset(name="vcenter, tenable stale", category="virtual")
    _record(db, stale_tenable, "vcenter", NOW - timedelta(days=1))
    _record(db, stale_tenable, "tenable", NOW - timedelta(days=90))
    other = make_asset(name="nothing")
    flt = sightings.parse_tools({"seen_by": ["vcenter"], "not_seen_by": ["tenable"]})
    assert _ids(sightings.apply_tools(db.query(Asset), flt, db, NOW)) == sorted([only_vc.id, stale_tenable.id])
    flt = sightings.parse_tools({"seen_by": ["vcenter", "tenable"]})
    assert _ids(sightings.apply_tools(db.query(Asset), flt, db, NOW)) == [both.id]
    flt = sightings.parse_tools({"not_seen_by": ["vcenter", "tenable"]})
    assert _ids(sightings.apply_tools(db.query(Asset), flt, db, NOW)) == [other.id]
    # a tool nobody set up sees nothing
    flt = sightings.parse_tools({"not_seen_by": ["azure"]})
    assert len(_ids(sightings.apply_tools(db.query(Asset), flt, db, NOW))) == 4


def test_records_without_an_asset_and_other_assets_are_ignored(db, make_asset):
    _integration(db, "snow")
    mine = make_asset(name="mine")
    db.add(SourceRecord(source="snow", external_id="orphan", asset_id=None, synced_at=NOW))
    db.commit()
    assert sightings.for_assets(db, [mine.id], NOW) == {}
    assert sightings.for_assets(db, [], NOW) == {}


def test_for_assets_is_two_statements_for_any_number(db, make_asset, app):
    _integration(db, "intune")
    assets = [make_asset(name=f"a{i}") for i in range(12)]
    for asset in assets:
        _record(db, asset, "intune", NOW - timedelta(days=1), last_seen=NOW - timedelta(days=2))
    statements: list[str] = []
    engine = db.get_bind()

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        found = sightings.for_assets(db, [a.id for a in assets], NOW)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(found) == 12 and len(statements) == 2, statements
    one = found[assets[0].id]["intune"]
    assert one.listed_at == NOW - timedelta(days=1) and one.activity_at == NOW - timedelta(days=2)


def test_asset_rows_list_configured_tools_and_tools_with_records(db, make_asset):
    _integration(db, "vcenter")
    _integration(db, "intune", enabled=False)
    asset = make_asset(name="x")
    _record(db, asset, "snow", NOW - timedelta(days=2))  # Snow was never set up here, but has a record
    rows = {row.sighting.kind: row for row in sightings.asset_rows(db, asset.id, NOW)}
    assert set(rows) == {"vcenter", "intune", "snow"}
    assert rows["vcenter"].sighting.state == "never" and rows["vcenter"].enabled
    assert rows["intune"].configured and not rows["intune"].enabled
    assert rows["snow"].sighting.seen and not rows["snow"].configured
    assert [r.sighting.kind for r in sightings.asset_rows(db, asset.id, NOW)] == ["intune", "snow", "vcenter"]


# ------------------------------------------------------------------ reconcile and migration
class _Fake:
    provides_software = False

    def __init__(self, devices):
        self.devices = devices

    def fetch_devices(self):
        return iter(self.devices)


def test_reconcile_sets_and_clears_the_retired_flag(db, make_asset):
    integration = Integration(kind="tenable", enabled=True, settings={})
    db.add(integration)
    db.commit()
    asset = make_asset(name="srv01", hostname="srv01", serial_number="SER-1")
    dev = DiscoveredDevice(source="tenable", external_id="t-1", serial_number="SER-1", retired_in_source=True)
    run_sync(db, integration, _Fake([dev]), "test")
    db.commit()
    record = db.query(SourceRecord).filter_by(external_id="t-1").one()
    assert record.asset_id == asset.id and record.retired_in_source is True
    dev.retired_in_source = False
    run_sync(db, integration, _Fake([dev]), "test")
    db.commit()
    db.refresh(record)
    assert record.retired_in_source is False


# ------------------------------------------------------------------ list, export and API
@pytest.fixture()
def estate(db, make_asset):
    now = utcnow()
    _integration(db, "vcenter", seen_within_days="7")
    _integration(db, "tenable")
    vm_ok = make_asset(name="VM covered", category="virtual")
    _record(db, vm_ok, "vcenter", now - timedelta(days=1))
    _record(db, vm_ok, "tenable", now - timedelta(days=1))
    vm_gap = make_asset(name="VM gap", category="virtual")
    _record(db, vm_gap, "vcenter", now - timedelta(days=1))
    vm_old = make_asset(name="VM left vCenter", category="virtual")
    _record(db, vm_old, "vcenter", now - timedelta(days=8))
    return {"ok": vm_ok, "gap": vm_gap, "old": vm_old}


def test_asset_list_filters_and_keeps_the_filter_when_paging(admin_client, estate, make_asset):
    page = admin_client.get("/assets?seen_by=vcenter&not_seen_by=tenable").text
    assert "VM gap" in page and "VM covered" not in page and "VM left vCenter" not in page
    page = admin_client.get("/assets?seen_by=vcenter").text
    assert "VM gap" in page and "VM covered" in page and "VM left vCenter" not in page
    page = admin_client.get("/assets?seen_by=vcenter&seen_by=bogus").text
    assert "View paused" in page and all(asset.name not in page for asset in estate.values())
    for i in range(55):
        make_asset(name=f"Filler {i}", category="virtual")
    page = admin_client.get("/assets?not_seen_by=vcenter").text
    links = document_fromstring(page).xpath("//*[starts-with(@href, '/assets?')]")
    pager = [a.get("href") for a in links if "page=2" in a.get("href")]
    assert pager and all("not_seen_by=vcenter" in href for href in pager), pager
    next_link = one([a for a in links if a.tag == "a" and node_text(a) == "Next"], "next assets page")
    assert next_link.get("href") in pager
    for href in pager:
        params = parse_qsl(urlsplit(href).query)
        assert ("page", "2") in params and ("not_seen_by", "vcenter") in params, href


def test_export_honours_the_filter(admin_client, estate):
    response = admin_client.get("/export/assets.csv?seen_by=vcenter&not_seen_by=tenable")
    names = [row["name"] for row in csv.DictReader(io.StringIO(response.text))]
    assert names == ["VM gap"]


def test_api_filter_seen_by_json_and_errors(admin_client, estate):
    body = admin_client.get("/api/v1/assets?seen_by=vcenter").json()
    by_name = {item["name"]: item for item in body["items"]}
    assert set(by_name) == {"VM covered", "VM gap"}
    assert set(by_name["VM covered"]["seen_by"]) == {"vcenter", "tenable"}
    assert set(by_name["VM gap"]["seen_by"]) == {"vcenter"}
    detail = admin_client.get(f"/api/v1/assets/{estate['old'].id}").json()
    assert detail["seen_by"] == {}
    bad = admin_client.get("/api/v1/assets?seen_by=bogus")
    assert bad.status_code == 400 and "Unknown seen_by" in bad.text
    both = admin_client.get("/api/v1/assets?seen_by=tenable&not_seen_by=tenable")
    assert both.status_code == 400


def test_filter_values_are_bound_not_interpolated(admin_client, estate):
    nasty = "vcenter' OR '1'='1"
    assert admin_client.get("/api/v1/assets", params={"seen_by": nasty}).status_code == 400
    page = admin_client.get("/assets", params={"not_seen_by": nasty}).text
    assert "View paused" in page and all(asset.name not in page for asset in estate.values())
    valid = admin_client.get("/assets", params={"not_seen_by": "tenable"}).text
    assert "VM gap" in valid and "VM covered" not in valid
