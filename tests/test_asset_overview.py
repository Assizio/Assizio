"""DDR-025: the asset Overview's Summary and Timeline layouts, the Layout switch and the remembered choice."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import User
from app.register.services import asset_overview as ov
from app.register.services.verdict import Sentence
from tests.html_query import one, text

TODAY = date(2026, 12, 13)


def _asset(**kw):
    base = dict(id=7, name="WMS-DB-01", subtype=None, location=None, owner=None, owner_group=None, department=None,
                custodian=None, lifecycle_stage="in_use", purchase_date=None, deployed_date=None, last_reviewed=None,
                warranty_end=None, support_end=None, end_of_life=None, disposal_date=None, next_review=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_choose_layout_prefers_the_query_then_the_cookie_then_summary():
    assert ov.choose_layout(None, None) == ("summary", False)
    assert ov.choose_layout(None, "timeline") == ("timeline", False)
    assert ov.choose_layout("timeline", None) == ("timeline", True)
    assert ov.choose_layout("timeline", "timeline") == ("timeline", False)
    assert ov.choose_layout("sideways", "bogus") == ("summary", False)


@pytest.mark.parametrize("value,expected", [
    ("/assets/3?tab=overview", "/assets/3?tab=overview"), ("//evil.example", "/"), ("https://evil.example", "/"),
    ("/\\evil", "/"), ("", "/"), (None, "/"),
])
def test_safe_next_stays_on_this_site(value, expected):
    assert ov.safe_next(value) == expected


@pytest.mark.parametrize("start,end,label", [
    (date(2026, 11, 13), TODAY, "30 days"), (date(2026, 12, 12), TODAY, "1 day"),
    (date(2024, 1, 2), date(2026, 11, 3), "3 years"), (date(2026, 1, 1), TODAY, "11 months"), (date(2020, 1, 1), TODAY, "7 years"),
])
def test_gap_label(start, end, label):
    assert ov.gap_label(start, end) == label


def test_life_spaces_events_marks_the_span_after_support_and_leaves_an_open_end():
    asset = _asset(deployed_date=date(2024, 1, 2), support_end=date(2026, 11, 13), next_review=date(2027, 3, 13))
    events = ov.life(asset, TODAY, str)
    assert [(e.label, e.tone, e.gap, e.span) for e in events] == [
        ("Deployed", "past", "3 years", "past"),
        ("Support ended", "warn", "30 days", "warn"),
        ("Today", "today", "90 days", "future"),
        ("Next review", "future", "not planned", "future"),
        ("End of life", "open", "", ""),
    ]
    assert events[1].note == "30 days ago" and events[3].note == "in 90 days"
    assert ov.life_answer(asset, TODAY, {"in_use": "In use"}) == "In use, past support"


def test_a_disposed_asset_has_no_open_end_or_review():
    asset = _asset(lifecycle_stage="disposed", deployed_date=date(2020, 1, 1), disposal_date=date(2025, 6, 1),
                   next_review=date(2027, 1, 1))
    assert [e.label for e in ov.life(asset, TODAY, str)] == ["Deployed", "Disposed", "Today"]


def test_attention_pairs_problems_with_one_action_and_puts_them_first():
    sentences = [Sentence("No owner.", "warn", "owner"), Sentence("Tenable counts 4 critical vulnerabilities.", "bad", "critical"),
                 Sentence("Checked out to Ann.", "info", "checkout")]
    rows = ov.attention(_asset(), sentences, [("Warranty ends soon. Renew it.", "warranty")], None,
                        can_edit=False, can_confirm=False)
    assert [(r.tone, r.text, r.action, r.href) for r in rows] == [
        ("bad", "Tenable counts 4 critical vulnerabilities.", "See vulnerabilities", "/assets/7#vulnerabilities"),
        ("warn", "No owner.", "", ""),
        ("warn", "Warranty ends soon. Renew it.", "See the suggestion", "/suggestions?check=warranty"),
    ]


def test_summary_names_the_kind_place_and_people():
    owner = SimpleNamespace(id=3, display_name="Andrew Collins", email="a@example.test")
    asset = _asset(subtype="Virtual machine", location=SimpleNamespace(name="Slough Data Centre"), owner=owner,
                   owner_group="IT", custodian=SimpleNamespace(id=4, display_name="Priya Shah", email="p@example.test"))
    first, second = ov.summary(asset, "Virtual machine / container")
    assert "".join(p.text for p in first) == "WMS-DB-01 is a virtual machine at Slough Data Centre."
    assert "".join(p.text for p in second) == "Owned by Andrew Collins (IT) and looked after by Priya Shah."
    assert [p.person_id for p in second if p.person_id] == [3, 4]


# ------------------------------------------------------------------------------------------------- the page
def _client(app, db, role="admin"):
    user = User(email=f"{role}.overview@example.test", display_name="Overview Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def test_summary_is_the_default_and_the_switch_remembers_timeline(app, db, make_asset):
    asset = make_asset(name="Overview laptop", next_review=date(2020, 1, 1))
    client = _client(app, db)
    doc = document_fromstring(client.get(f"/assets/{asset.id}").text)
    current = one(doc.xpath("//nav[@class='layout-switch']//a[@aria-current='true']"), "current layout")
    assert text(current) == "Summary"
    assert doc.xpath("//div[contains(@class, 'ov-tiles')]") and not doc.xpath("//ol[@class='lifeline']")
    assert one(doc.xpath("//section[contains(@class, 'attn')]//h2"), "attention").text == "Needs attention"
    assert not doc.xpath("//header[@class='record']//div[contains(@class, 'verdict')]")
    assert not doc.xpath("//aside[contains(@class, 'health-panel')]")

    response = client.get(f"/assets/{asset.id}?tab=overview&layout=timeline")
    assert "asset_layout=timeline" in response.headers["set-cookie"]
    assert "HttpOnly" in response.headers["set-cookie"]
    doc = document_fromstring(client.get(f"/assets/{asset.id}").text)  # the cookie now chooses
    assert text(one(doc.xpath("//nav[@class='layout-switch']//a[@aria-current='true']"), "current")) == "Timeline"
    assert doc.xpath("//p[contains(@class, 'ov-summary')]")
    assert one(doc.xpath("//section[contains(@class, 'attn')]//h2"), "attention").text == "Needs attention"
    assert one(doc.xpath("//h2[@id='ov-q-life']"), "life heading").text == "Where is it in its life?"
    assert one(doc.xpath("//h2[@id='ov-q-protected']"), "protection heading").text == "Is it protected?"
    assert doc.xpath("//ol[@class='lifeline']/li") and not doc.xpath("//div[contains(@class, 'ov-tiles')]")


def test_other_tabs_keep_the_verdict_and_health(app, db, make_asset):
    asset = make_asset(name="Overview desktop")
    client = _client(app, db)
    doc = document_fromstring(client.get(f"/assets/{asset.id}?tab=history").text)
    assert doc.xpath("//header[@class='record']//div[contains(@class, 'verdict')]")
    assert doc.xpath("//aside[contains(@class, 'health-panel')]")
    assert not doc.xpath("//nav[@class='layout-switch']")


def test_the_account_menu_saves_the_choice_and_returns_only_to_this_site(app, db, make_asset):
    client = _client(app, db, "viewer")
    page = client.get("/assets").text
    token = one(document_fromstring(page).xpath("//form[@action='/account/asset-layout']//input[@name='csrf_token']"),
                "csrf").get("value")
    response = client.post("/account/asset-layout",
                           data={"csrf_token": token, "layout": "timeline", "next": "https://evil.example/x"})
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert "asset_layout=timeline" in response.headers["set-cookie"]
    response = client.post("/account/asset-layout", data={"layout": "summary", "next": "/assets"})
    assert response.status_code in (400, 403)


def test_intune_is_not_expected_on_a_virtual_machine(app, db, make_asset):
    from app.models import Integration

    db.add_all([Integration(kind="intune", enabled=True, settings={}), Integration(kind="defender", enabled=True, settings={})])
    db.commit()
    vm = make_asset(name="Overview VM", category="virtual")
    laptop = make_asset(name="Overview laptop two", subtype="Laptop")
    client = _client(app, db)
    doc = document_fromstring(client.get(f"/assets/{vm.id}").text)
    rows = [text(li) for li in doc.xpath("//ul[@class='ov-tools']/li")]
    assert rows, doc.xpath("string(//section[@aria-labelledby='ov-q-protected'])")
    tools = {next(w for w in ("Intune", "Defender") if w in row): row for row in rows if "Intune" in row or "Defender" in row}
    assert tools["Intune"].endswith("Not expected") and tools["Defender"].endswith("Never seen")
    assert text(one(doc.xpath("//section[@aria-labelledby='ov-q-protected']//p[@class='ov-answer']"), "answer")) == (
        "Seen by 0 of 1 tool")
    doc = document_fromstring(client.get(f"/assets/{laptop.id}").text)
    assert "Not expected" not in text(one(doc.xpath("//ul[@class='ov-tools']"), "tools"))

def test_device_tools_do_not_apply_to_a_saas_service(app, db, make_asset):
    """#628 recheck: a SaaS service is not "Seen by 0 of 2 tools" and has no empty vulnerability or software card."""
    from app.connectors.services import sightings
    from app.models import Integration

    db.add_all([Integration(kind=k, enabled=True, settings={}) for k in ("tenable", "vcenter", "defender")])
    db.commit()
    saas = make_asset(name="Overview SaaS", category="cloud_service")
    assert all(not row.expected for row in sightings.asset_rows(db, saas.id))
    assert sightings.not_a_device(db, "cloud_service") and not sightings.not_a_device(db, "virtual")
    assert not sightings.not_a_device(db, "hardware") and not sightings.not_a_device(db, None)
    doc = document_fromstring(_client(app, db).get(f"/assets/{saas.id}").text)
    answer = one(doc.xpath("//section[@aria-labelledby='ov-q-protected']//p[@class='ov-answer']"), "answer")
    assert text(answer) == "Device tools do not apply" and not doc.xpath("//ul[@class='ov-tools']")
    assert not doc.xpath("//*[@id='vulnerabilities']") and not doc.xpath("//*[@data-software-posture]")
