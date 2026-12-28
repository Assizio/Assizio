"""Record pages with the record header (2.26.0): breadcrumbs, the header with its verdict and key facts, the health
panel's tool marks, the section navigation over the tabs, the history timeline, and the same header on the
contract, request and team pages.

The verdict sentences themselves are tested in tests/test_record_verdict.py; these tests pin what the pages show,
that every tab is still a ?tab= link, that viewers see no actions they cannot use, and that the pages read no more
statements than before.
"""
from __future__ import annotations

from datetime import timedelta
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.connectors.base import SecurityCounts
from app.models import (AuditEvent, Integration, SoftwareRequest, SoftwareReview, SourceRecord, User, today_utc,
                        utcnow)
from app.register.routes.assets import DETAIL_TABS
from app.collaboration.services import checkouts
from app.connectors.services import device_security
from app.register.services import teams
from tests.html_query import one, text
from tests.template_files import TemplateTree

_n = [0]


def _sign_in(app, user):
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    return c


def _user(db, role="viewer", name=None):
    _n[0] += 1
    user = User(email=f"{role}{_n[0]}@example.test", display_name=name or f"{role.title()} {_n[0]}", role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def _source_span(source: str, node: HtmlElement) -> slice:
    """Keep original entities and raw exclusions inside a DOM-selected element.

    Match the opening tag by document order, including nested elements of the same type.
    Serialising the DOM would normalise entities, attributes and quotation marks.
    """
    elements = list(node.getroottree().getroot().iter(node.tag))
    starts, ends, stack = [], {}, []
    offsets = [0] + [i + 1 for i, char in enumerate(source) if char == "\n"]

    class Bounds(HTMLParser):
        def source_position(self):
            line, column = self.getpos()
            return offsets[line - 1] + column

        def handle_starttag(self, tag, attrs):
            if tag == node.tag:
                stack.append(len(starts))
                starts.append(self.source_position())

        def handle_endtag(self, tag):
            if tag == node.tag:
                ends[stack.pop()] = self.source_position()

    parser = Bounds()
    parser.feed(source)
    parser.close()
    assert len(starts) == len(elements) and not stack, node.tag
    index = elements.index(node)
    return slice(starts[index], ends[index])


def _raw_element(source: str, node: HtmlElement) -> str:
    return source[_source_span(source, node)]


def _main(page: str) -> HtmlElement:
    return one(document_fromstring(page).xpath("//main[@id='main']"), "main content")


def _marked(root, token, tag=None):
    return one([el for el in root.iterdescendants(tag) if token in el.classes], token)


def _path(page, href):
    path = _marked(page.getroottree().getroot(), "path", "nav")
    assert path.xpath(".//a[@href=$url]", url=href), href
    return path


def _header(page):
    return _marked(page, "record", "header")


def _title(page):
    title = one(list(page.iter("h1")), "record title")
    assert _header(page) in title.iterancestors()
    return text(title)


def _verdict(page: HtmlElement) -> tuple[str, str]:
    box = _marked(_header(page), "verdict")
    tone, = [name.removeprefix("verdict--") for name in box.classes if name.startswith("verdict--")]
    return tone, text(one(list(box.iter("p")), "verdict sentences"))


def _facts(page, expected):
    facts = _marked(_header(page), "record-facts", "dl")
    terms = list(facts.iter("dt"))
    assert [text(term) for term in terms] == expected
    assert all("fact" in term.classes for term in terms)
    values = [one(term.xpath("following-sibling::*[1][self::dd]"), text(term)) for term in terms]
    assert values == list(facts.iter("dd"))
    return values


def _history_heading(page):
    return one([h for h in page.iter("h2") if text(h) == "History"], "History heading")


# DDR-025: the Overview shows the summary and Needs attention instead; every other tab keeps this header.
# --------------------------------------------------------------------------- the asset page
def test_the_asset_header_has_breadcrumbs_identifiers_verdict_and_four_facts(admin_client, db, make_asset):
    asset = make_asset(name="Dell Latitude 7450", hostname="LAP-LDN-0412", subtype="Laptop", owner_group="Finance",
                       lifecycle_stage="in_use", next_review=today_utc() + timedelta(days=200))
    full = admin_client.get(f"/assets/{asset.id}?tab=history").text
    page = _main(full)
    path = _path(page, "/assets")
    # The path is area, then page, then the record; only the record is the current page.
    assert any(text(link) == "Inventory" for link in path.xpath(".//a[@href='/assets'][@aria-current='true']"))
    assert any(text(link) == "All assets" for link in path.xpath(".//a[@href='/assets'][@aria-current='true']"))
    assert len(path.xpath(".//*[@aria-current='page']")) == 1
    current = one(path.xpath("./ol/li[last()]/*[last()][@aria-current='page']"), "current asset")
    assert "tag" in current.classes and text(current) == asset.asset_tag
    ids = _marked(_header(page), "record__ids")
    assert text(_marked(ids, "tag")) == asset.asset_tag
    assert text(_marked(ids, "host")) == "LAP-LDN-0412"
    assert text(_marked(ids, "kind")) == "Hardware · Laptop"
    badge = _marked(ids, "badge")
    assert "ok" in badge.classes and text(badge) == "In use"
    assert _title(page) == "Dell Latitude 7450"
    assert _verdict(page) == ("ok", "Nothing needs attention.")
    _facts(page, ["Owner", "Location", "Classification", "Next review"])


def test_an_open_check_out_leads_the_facts_and_the_verdict(admin_client, db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    person = _user(db, name="Priya Shah")
    asset = make_asset(name="Laptop", owner_id=admin.id)
    checkouts.check_out(db, asset, person, admin, {}, utcnow())
    db.commit()
    page = _main(admin_client.get(f"/assets/{asset.id}?tab=history").text)
    assert _verdict(page) == ("info", "Checked out to Priya Shah.")
    recipient = _facts(page, ["Checked out to", "Owner", "Location", "Classification"])[0]
    since = one(recipient.xpath("./small"), "check-out date")
    assert text(since).startswith("Since ") and text(recipient).removesuffix(text(since)).strip() == "Priya Shah"


def test_critical_vulnerabilities_make_the_box_red_and_other_sentences_follow(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", owner_group="Finance", next_review=today_utc() + timedelta(days=10))
    db.add(Integration(kind="tenable", enabled=True, settings={}))
    db.add(SourceRecord(source="tenable", external_id="t-1", asset_id=asset.id, synced_at=utcnow()))
    db.commit()
    device_security.store(db, "tenable", {"t-1": SecurityCounts(critical=2, high=1, medium=0, low=0)}, {"t-1"}, utcnow())
    db.commit()
    tone, sentences = _verdict(_main(admin_client.get(f"/assets/{asset.id}?tab=history").text))
    assert tone == "bad"
    assert sentences.startswith("Tenable counts 2 critical vulnerabilities. Review due on ")


def test_the_health_panel_shows_tool_marks_and_why_a_tool_is_amber(admin_client, db, make_asset):
    asset = make_asset(name="Laptop", owner_group="Finance")
    db.add_all([Integration(kind="intune", enabled=True, settings={}),
                Integration(kind="tenable", enabled=True, settings={"seen_within_days": "7"})])
    db.add_all([SourceRecord(source="intune", external_id="i-1", asset_id=asset.id, synced_at=utcnow()),
                SourceRecord(source="tenable", external_id="t-1", asset_id=asset.id,
                             synced_at=utcnow() - timedelta(days=12))])
    db.commit()
    page = _main(admin_client.get(f"/assets/{asset.id}?tab=history").text)
    panel = _marked(page, "health-panel", "aside")
    assert "card" in panel.classes
    for name, letter, missing in (("Intune", "I", False), ("Tenable", "T", True)):
        label = one([el for el in panel.find_class("hlist__tool")
                     if text(el).removeprefix(letter).strip() == name], name)
        mark = _marked(label, "tool")
        assert mark.get("aria-hidden") == "true" and text(mark) == letter
        assert ("is-missing" in mark.classes) == missing and "is-off" not in mark.classes
        if missing:
            row = one(label.xpath("ancestor::li[1]"), name)
            assert text(_marked(row, "why")).endswith("past its 7-day period")
    assert "Tenable has not seen it for 12 days." in _verdict(page)[1]


@pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): the Check-out tab shows while check-outs are on
def test_every_tab_is_still_a_link_and_the_current_one_is_marked(admin_client, make_asset):
    asset = make_asset(name="Laptop")
    for tab in DETAIL_TABS:
        page = _main(admin_client.get(f"/assets/{asset.id}?tab={tab}").text)
        nav = _marked(page, "secnav", "nav")
        assert "tabs" in nav.classes and nav.get("aria-label") == "Sections of this asset"
        links = list(nav.iter("a"))
        assert [a.get("href") for a in links] == [f"/assets/{asset.id}?tab={key}" for key in DETAIL_TABS]
        current = links[list(DETAIL_TABS).index(tab)]
        assert nav.find_class("active") == nav.xpath(".//*[@aria-current='page']") == [current]


def test_the_history_tab_is_a_timeline_newest_first(admin_client, db, make_asset):
    asset = make_asset(name="Laptop")
    for days, summary in ((5, "Older change"), (1, "Newer change")):
        db.add(AuditEvent(at=utcnow() - timedelta(days=days), actor="pat@example.test", action="update",
                          entity_type="asset", entity_id=asset.id, summary=summary,
                          changes={"model": [None, "Latitude"]}))
    db.commit()
    full = admin_client.get(f"/assets/{asset.id}?tab=history").text
    heading = _history_heading(_main(full))
    timeline = _marked(heading.getparent(), "timeline", "ol")
    start = _source_span(full, heading).stop
    stop = _source_span(full, timeline).start
    assert start < stop and "<table" not in full[start:stop].lower()
    events = timeline.findall("li")
    newer, older = [one([event for event in events if any(text(el) == label for el in event.iterdescendants())],
                        label) for label in ("Newer change", "Older change")]
    assert events.index(newer) < events.index(older)
    accent = _marked(timeline, "node--accent")
    assert "node" in accent.classes and events[0] in accent.iterancestors()
    for event in (newer, older):
        assert "pat@example.test · update" in text(event)
        actor = one(list(event.iter("small")), "actor and action")
        assert "pat@example.test &middot; update" in _raw_element(full, actor)
        field = _marked(event, "changes__field")
        change = one(field.xpath("ancestor::li[1]"), "field change")
        assert text(field) == "model" and text(change) == "model: not set → Latitude"
        assert ": not set &rarr; Latitude" in _raw_element(full, change)


def test_a_viewer_sees_the_header_without_actions(app, db, make_asset):
    asset = make_asset(name="Laptop")
    viewer = _sign_in(app, _user(db))
    full = viewer.get(f"/assets/{asset.id}").text
    page = _main(full)
    head = _header(page)
    assert not head.find_class("actions") or "/edit" not in _raw_element(full, head)
    edit = f"/assets/{asset.id}/edit"
    assert f'href="{edit}"' not in full
    assert not page.getroottree().xpath("//*[@href=$url]", url=edit)


# --------------------------------------------------------------------------- contract, request and team pages
def test_the_contract_header_says_when_notice_is_due(admin_client, db, make_contract):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    contract = make_contract(name="Microsoft 365 E5", reference="EA-7731", status="in_review", owner_id=admin.id,
                             end_date=today_utc() + timedelta(days=45), notice_days=60)
    full = admin_client.get(f"/contracts/{contract.id}").text
    page = _main(full)
    path = _path(page, "/contracts")
    current = one(path.xpath("./ol/li[last()]/*[@aria-current='page']"), "current contract")
    assert text(current) == "Microsoft 365 E5"
    assert text(_marked(_header(page), "tag")) == "EA-7731" and _title(page) == "Microsoft 365 E5"
    # #628: the notice is a banner above the body, with the term (start, notice, end) and a bar for the time gone.
    notice = _marked(page, "rec-notice")
    tone, = [name.removeprefix("verdict--") for name in notice.classes if name.startswith("verdict--")]
    assert tone == "warn" and text(one(list(notice.iter("p")), "notice sentences")).startswith("The notice date passed on ")
    assert not _header(page).xpath(".//*[contains(@class, 'verdict')]")
    _marked(page, "rec-body")


def test_the_contract_notice_shows_the_term_and_a_bar_only_with_start_and_end_dates(admin_client, db, make_contract):
    today = today_utc()
    with_term = make_contract(name="Term contract", status="in_review", start_date=today - timedelta(days=100),
                              end_date=today + timedelta(days=100), notice_days=30)
    without = make_contract(name="No start contract", status="in_review", end_date=today + timedelta(days=100))
    notice = _marked(_main(admin_client.get(f"/contracts/{with_term.id}").text), "rec-notice")
    assert [text(dt) for dt in notice.xpath(".//dl/div/dt")] == ["Start", "Notice", "End"]
    bar = _marked(notice, "rec-term__bar")
    assert "rec-term__bar--p50" in bar.classes and bar.get("role") == "img" and "50 per cent" in bar.get("aria-label")
    plain = _marked(_main(admin_client.get(f"/contracts/{without.id}").text), "rec-notice")
    assert not plain.xpath(".//dl") and not plain.find_class("rec-term__bar")


def test_the_request_header_counts_reviews(admin_client, db):
    req = SoftwareRequest(application_name="Visio Plan 2", decision="approved", fs_ticket="SR-1042")
    db.add(req)
    db.flush()
    db.add(SoftwareReview(request_id=req.id, stage="secops", outcome="rejected"))
    db.commit()
    full = admin_client.get(f"/requests/{req.id}").text
    page = _main(full)
    _path(page, "/requests")
    assert _title(page) == "Visio Plan 2"
    assert _verdict(page) == ("warn", "Rejected at SecOps threat and security review. 4 of 5 reviews not recorded. "
                                      "No asset is recorded for this approved request yet.")
    history = _history_heading(page).getparent()
    assert any("timeline" in ol.classes for ol in history.iter("ol")) or any(
        text(p) == "No history yet." for p in history.iter("p"))


def test_the_team_header_warns_about_a_team_with_assets_and_no_members(admin_client, db, make_asset):
    team, errors = teams.create(db, "Repairs", "tests")
    assert not errors
    make_asset(name="Bench laptop", owner_group="Repairs")
    db.commit()
    full = admin_client.get(f"/teams/{team.id}").text
    page = _main(full)
    _path(page, "/teams")
    assert _title(page) == "Repairs"
    assert _verdict(page) == ("warn", "Owns 1 asset but has no members.")
    teams.add_member(db, team, db.query(User).filter_by(email="admin@example.test").one(), "tests")
    db.commit()
    assert _verdict(_main(admin_client.get(f"/teams/{team.id}").text)) == ("ok", "Nothing needs attention.")


def test_the_record_templates_carry_no_dashes_in_their_wording():
    root = TemplateTree()
    for name in ("asset_detail", "contract_detail", "request_detail", "team_detail", "_timeline"):
        text = (root / f"{name}.html").read_text()
        assert "—" not in text and "–" not in text and "&mdash;" not in text, name
