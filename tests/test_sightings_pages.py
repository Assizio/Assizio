"""Which tools see each asset (2.7.0): the pages and controls on top of the foundation.

Pins: the Seen by / Not seen by value steps of the filter builder on the asset list, the chips an old
tool link shows, the describe line and the empty state they drive, the export link carrying repeated
pairs, the asset page's "Seen by"
table (four states, dates, periods, suffixes, links) and its Overview row, escaping, the agent
coverage explanation, the help section, and the per-connector period field on the form.

Core's tests. Those that need ee/ are in ee/tests/test_sightings_pages.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from lxml.html import document_fromstring

from app import constants
from app.connectors.services.sightings import TOOL_LABELS
from app.models import Integration, SourceRecord, User, utcnow
from app.register.services.filter_values import TOOL_NAMES
from app.templating import fmt_date
from tests.html_query import filter_group, one, text  # noqa: F401


_n = [0]


def _integration(db, kind, enabled=True, **settings):
    db.add(Integration(kind=kind, enabled=enabled, settings=settings or {}))
    db.commit()


def _record(db, asset, source, synced_at, last_seen=None, retired=False):
    _n[0] += 1
    db.add(SourceRecord(source=source, external_id=f"{source}-{asset.id}-{_n[0]}", asset_id=asset.id,
                        synced_at=synced_at, last_seen=last_seen, retired_in_source=retired))
    db.commit()


@pytest.fixture()
def viewer_client(client, db):
    """A signed-in viewer-role user (the pattern from tests/test_auth_dashboard.py)."""
    viewer = User(email="viewer@example.test", display_name="Vera Viewer", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    response = client.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _four_states(db, make_asset):
    """One asset, one row of each of the four states, on one page.

    intune: set up but switched off, no record (never, "switched off", period 7);
    tenable: set up and on, no record (never);
    snow: no integration, only a retired record (retired, "not set up");
    vcenter: set up and on, listed yesterday (seen, period 7);
    configmgr: no integration, listed 40 days ago (not_recent, "not set up", default 30).
    """
    now = utcnow()
    asset = make_asset(name="Four states")
    _integration(db, "intune", enabled=False, seen_within_days="7")
    _integration(db, "tenable", enabled=True)
    _integration(db, "vcenter", enabled=True, seen_within_days="7")
    _record(db, asset, "vcenter", now - timedelta(days=1), last_seen=now - timedelta(days=2))
    _record(db, asset, "snow", now - timedelta(hours=1), last_seen=now - timedelta(days=3), retired=True)
    _record(db, asset, "configmgr", now - timedelta(days=40), last_seen=now - timedelta(days=41))
    return asset, now


# ------------------------------------------------------------------- the list filters

def _check_tools(page, title, name, selected=None):
    group = filter_group(page, title)
    assert text(one(group.getroottree().xpath("//*[@id='fb-title']"), "filter title")) == title
    boxes = group.xpath(".//input[@type='checkbox'][@name=$name]", name=name)
    assert len(boxes) == len(constants.CONNECTOR_KINDS)
    for kind in constants.CONNECTOR_KINDS:
        box = one([box for box in boxes if box.get("value") == kind], kind)
        assert text(box.getparent()) == TOOL_NAMES[kind]
        assert ("checked" in box.attrib) == (kind == selected), kind


def test_both_seen_by_steps_offer_all_seven_tools(viewer_client):
    seen = viewer_client.get("/assets?fb=seen_by&fbop=is").text
    not_seen = viewer_client.get("/assets?fb=seen_by&fbop=is_not").text
    _check_tools(seen, "Seen by is", "seen_by_any")
    _check_tools(not_seen, "Seen by is not", "not_seen_by")


def test_the_seen_by_steps_follow_the_query(viewer_client):
    seen = viewer_client.get("/assets?fb=seen_by&fbop=is&seen_by_any=vcenter").text
    _check_tools(seen, "Seen by is", "seen_by_any", "vcenter")
    not_seen = viewer_client.get("/assets?fb=seen_by&fbop=is_not&not_seen_by=tenable").text
    _check_tools(not_seen, "Seen by is not", "not_seen_by", "tenable")


def test_an_old_seen_by_link_shows_its_chips_and_keeps_the_tool_marks(viewer_client, db, make_asset):
    _integration(db, "vcenter", enabled=True)
    asset = make_asset(name="Marked asset")
    now = utcnow()
    _record(db, asset, "vcenter", now - timedelta(days=1), last_seen=now - timedelta(days=1))
    page = viewer_client.get("/assets?seen_by=vcenter&not_seen_by=tenable").text
    doc = document_fromstring(page)
    chips = [node for node in doc.xpath("//li//*[@class]") if "fchip__text" in node.classes]
    old = one([chip for chip in chips if text(chip) == "Seen by is vCenter"], "legacy filter")
    assert not old.xpath("ancestor-or-self::a | .//a")  # not editable
    other = one([chip for chip in chips if text(chip) == "Seen by is not Tenable"], "negative filter")
    for chip, value in ((old, "vCenter"), (other, "Tenable")):
        assert text(one(chip.xpath(".//b | .//strong"), "filter value")) == value
    row = one(doc.xpath("//tbody/tr[td//a[@href=$url]]", url=f"/assets/{asset.id}"), "marked asset")
    assert "Marked asset" in text(row)
    assert any("tool" in node.classes for node in row.xpath("./td//*"))


def test_describe_line_appears_only_when_filtering(viewer_client):
    assert "Showing assets:" not in viewer_client.get("/assets").text
    page = viewer_client.get("/assets?seen_by=vcenter&not_seen_by=tenable").text
    assert "Showing assets: Seen by vCenter; not seen by Tenable." in page
    assert "Seen means the tool's last sync that listed the asset is within the period set on that connector." in page


def test_empty_state_clear_wording_with_only_a_tool_filter(viewer_client, make_asset):
    make_asset(name="Alone")
    page = viewer_client.get("/assets?seen_by=intune").text
    doc = document_fromstring(page)
    state = one(doc.find_class("no-matches"), "no matches")
    assert text(one(state.find_class("empty-inline__title"), "title")) == "No assets match these filters"
    assert "Clear the search and filters" in [text(a) for a in state.xpath(".//a[@href]")]


def test_export_link_carries_both_repeated_parameters(viewer_client):
    page = viewer_client.get("/assets?seen_by=vcenter&seen_by=tenable&not_seen_by=snow").text
    doc = document_fromstring(page)
    exports = doc.xpath("//a[starts-with(@href, '/export/assets.csv?')]")
    link = one([a for a in exports if text(a) == "Export CSV"], "CSV export")
    assert "seen_by=vcenter&seen_by=tenable&not_seen_by=snow" in link.get("href")


def test_tool_filters_narrow_the_list_rows(viewer_client, db, make_asset):
    """The page the filters drive actually drops the rows they should drop."""
    now = utcnow()
    seen = make_asset(name="Seen by vCenter")
    idle = make_asset(name="Idle")
    _integration(db, "vcenter", enabled=True)
    _record(db, seen, "vcenter", now - timedelta(days=1))
    _record(db, idle, "vcenter", now - timedelta(days=90))
    page = viewer_client.get("/assets?seen_by=vcenter").text
    assert "Seen by vCenter" in page and "Idle" not in page
    page = viewer_client.get("/assets?not_seen_by=vcenter").text
    assert "Idle" in page and "Seen by vCenter" not in page


# ------------------------------------------------------------------- the asset page table

def _seen_panel(page):
    headings = [h for h in document_fromstring(page).iter("h2") if text(h) == "Seen by"]
    return one(headings, "Seen by heading").getparent()


def _tool_row(panel, kind):
    link = one(panel.xpath(".//tbody/tr/td//a[@href=$url]", url=f"/assets?seen_by={kind}"), kind)
    assert text(link) == TOOL_LABELS[kind]
    row = one(link.xpath("ancestor::tr"), f"{kind} row")
    headers = row.xpath("ancestor::table/thead/tr/th[@scope='col']")
    cells = dict(zip(map(text, headers), row.findall("td"), strict=True))
    assert len(cells) == len(headers) and link in cells["Tool"].iterdescendants()
    return cells


def _overview_tools(page):
    terms = [dt for dt in document_fromstring(page).xpath("//dl/dt") if text(dt) == "Seen by"]
    term = one(terms, "Seen by term")
    return text(one(term.xpath("following-sibling::*[1][self::dd]"), "Seen by value"))


def test_asset_page_table_shows_each_state_with_its_tone(viewer_client, db, make_asset):
    asset, _ = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    panel = _seen_panel(page)
    for kind, tone, label in (("vcenter", "ok", "Seen"), ("configmgr", "warn", "Not seen recently"),
                              ("snow", "muted", "Reported as retired by the tool"), ("tenable", "warn", "Never seen")):
        status = _tool_row(panel, kind)["Status"]
        badge = one([el for el in status.xpath(".//*") if "badge" in el.classes], kind)
        assert tone in badge.classes and text(badge) == label


def test_asset_page_table_shows_both_dates_and_their_placeholders(viewer_client, db, make_asset):
    asset, now = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    panel = _seen_panel(page)
    listed, activity = "Last listed by a sync", "Last activity the tool reported"
    vc, cm = _tool_row(panel, "vcenter"), _tool_row(panel, "configmgr")
    snow, tenable = _tool_row(panel, "snow"), _tool_row(panel, "tenable")
    assert text(vc[listed]) == fmt_date(now - timedelta(days=1))
    assert text(vc[activity]) == fmt_date(now - timedelta(days=2))
    assert text(cm[listed]) == fmt_date(now - timedelta(days=40))
    assert text(cm[activity]) == fmt_date(now - timedelta(days=41))
    assert text(snow[activity]) == fmt_date(now - timedelta(days=3))
    assert text(snow[listed]) == text(tenable[listed]) == "Never"
    assert text(tenable[activity]) == "Not reported"


def test_asset_page_table_takes_the_period_from_the_settings(viewer_client, db, make_asset):
    asset, _ = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    panel = _seen_panel(page)
    for kind, period in (("vcenter", "7 days"), ("intune", "7 days"), ("configmgr", "30 days")):
        assert text(_tool_row(panel, kind)["Counts as seen for"]) == period


def test_asset_page_table_marks_switched_off_and_not_set_up(viewer_client, db, make_asset):
    asset, _ = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    panel = _seen_panel(page)
    assert text(_tool_row(panel, "intune")["Tool"]) == "Intune (switched off)"
    assert text(_tool_row(panel, "snow")["Tool"]) == "Snow (not set up)"
    assert text(_tool_row(panel, "tenable")["Tool"]) == "Tenable"


def test_asset_page_tool_labels_link_to_the_filter(viewer_client, db, make_asset):
    asset, _ = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    panel = _seen_panel(page)
    for kind, label in (("vcenter", "vCenter"), ("configmgr", "Configuration Manager")):
        tool = _tool_row(panel, kind)["Tool"]
        assert text(one(tool.xpath(".//a"), kind)) == label


def test_asset_page_table_explains_which_date_decides(viewer_client, db, make_asset):
    asset, _ = _four_states(db, make_asset)
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    assert "The last activity date is the tool's own record, shown for information; it does not decide whether the asset counts as seen." in page


def test_asset_page_table_says_when_no_tool_has_reported(viewer_client, make_asset):
    asset = make_asset(name="Quiet")
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    assert "No connected tool has reported this asset." in [text(p) for p in _seen_panel(page).iter("p")]


def test_overview_seen_by_row_lists_the_tools_that_see(viewer_client, db, make_asset):
    now = utcnow()
    asset = make_asset(name="Covered")
    _integration(db, "vcenter", enabled=True)
    _integration(db, "tenable", enabled=True)
    _record(db, asset, "vcenter", now - timedelta(days=1))
    _record(db, asset, "tenable", now - timedelta(days=2))
    page = viewer_client.get(f"/assets/{asset.id}").text
    assert _overview_tools(page) == "Tenable, vCenter"  # constants.CONNECTOR_KINDS order


def test_overview_seen_by_row_when_nothing_sees(viewer_client, make_asset):
    asset = make_asset(name="Unseen")
    page = viewer_client.get(f"/assets/{asset.id}").text
    assert _overview_tools(page) == "No connected tool"


def test_asset_page_escapes_a_script_in_the_name(viewer_client, make_asset):
    asset = make_asset(name="<script>alert(1)</script>")
    page = viewer_client.get(f"/assets/{asset.id}?tab=discovery").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page


def test_asset_list_escapes_a_script_in_the_name(viewer_client, make_asset):
    make_asset(name="<script>alert(1)</script>")
    page = viewer_client.get("/assets").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page


def test_help_section_explains_which_tools_see_each_asset(admin_client):
    page = admin_client.get("/help/connectors").text
    assert "Which tools see each asset" in [text(h) for h in document_fromstring(page).iter("h2")]
    assert "Counts as seen for (days)" in page
    assert "seen_by" in page
    assert "retired or terminated" in page


# ------------------------------------------------------------------- access

def test_viewer_can_read_the_asset_list(viewer_client, make_asset):
    make_asset(name="Listed")
    assert viewer_client.get("/assets?seen_by=vcenter").status_code == 200
    _check_tools(viewer_client.get("/assets?fb=seen_by&fbop=is").text, "Seen by is", "seen_by_any")


def test_viewer_can_read_the_asset_page(viewer_client, make_asset):
    asset = make_asset(name="Read me")
    response = viewer_client.get(f"/assets/{asset.id}?tab=discovery")
    assert response.status_code == 200
    _seen_panel(response.text)


def test_anonymous_is_redirected_from_both_pages(client, make_asset):
    asset = make_asset(name="Locked")
    for path in ("/assets?seen_by=vcenter", f"/assets/{asset.id}?tab=discovery"):
        response = client.get(path)
        assert response.status_code in (302, 303)
        assert "/login" in response.headers["location"]
