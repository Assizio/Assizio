"""Suggestions on record pages, lists and Home, and the label buttons (#97 and #95; docs/RECS-LABELS-SPEC.md calls 6, 15
and 19; Task X4).

The asset page's verdict gets one sentence per current suggestion (its why, then its step) with a link to the
Suggestions page, and \"Missing since\" while an asset is missing. The asset list's Health column gets a mark with the
count. Home gets a panel. Print labels sits on the bulk bar, the asset page and the locations list, and Start a
stock-take on the locations list.

Routes used here are the existing ones (/assets, /assets/{id}, /, /locations) plus /stock-takes/new, /labels and the
Suggestions page, which other tasks add; this file only reads their links and forms. The whole-app route rules in
tests/test_route_security.py are not repeated here: X4 adds no route.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring, tostring
from sqlalchemy import event

from app.models import Location, User, today_utc, utcnow
from app.reporting.routes.dashboard import suggestions_panel
from app.register.services import stocktake, tags
from tests.html_query import one, text as node_text
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_licences_pages import _connect, _product
from tests import paid_rows


def _day(day) -> str:
    """The date as the suggestions and the verdict write it: 5 Dec 2026."""
    return f"{day.day} {day:%b %Y}"


class StatementCounter:
    """Counts the SELECT statements the app runs while the block is open (the pattern of tests/test_review_g3.py)."""

    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, params, context, executemany):
        # The branding, the category registry and the sidebar counts do not grow with rows (see test_review_g3).
        if "FROM app_settings" in statement or "FROM categories" in statement or "AS renewals_overdue" in statement:
            return
        self.statements.append(statement)


def _client(app, person: User) -> TestClient:
    """A signed-in client for ``person``; ``csrf_token`` holds its token for the forms."""
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def people(db):
    out = {"viewer": _user(db, "vi@example.test", "viewer"), "editor": _user(db, "ed@example.test", "editor"),
           "staff": _user(db, "st@example.test", "staff"),
           "gone": _user(db, "gone@example.test", "viewer")}
    out["gone"].is_active = False  # a leaver: their assets are held by a leaver
    db.commit()
    out["admin"] = db.query(User).filter_by(email="admin@example.test").one()
    return out


@pytest.fixture()
def clients(app, people):
    return {role: _client(app, person) for role, person in people.items() if role != "gone"}


@pytest.fixture()
def warranty_asset(make_asset, people):
    """A hardware asset whose warranty ends within the threshold (90 days): the warranty suggestion."""
    return make_asset(name="Warranty soon", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=10))


# ----------------------------------------------------------------------------- the asset page (call 6, call 19)

def _link(scope, href, label):
    link = one(scope.xpath(".//a[@href=$href]", href=href), href)
    assert node_text(link) == label
    return link


def _verdict_link(html, href, label):
    # DDR-025: on the Overview each finding is a Needs attention row with its own action; the row names the check.
    panel = one(document_fromstring(html).xpath("//section[contains(@class, 'attn')]"), "Needs attention")
    link = one(panel.xpath(".//a[@href=$href]", href=href), href)
    assert node_text(link) == ("See the stock-take" if href.startswith("/stock-takes/") else "See the suggestion"), label


def test_asset_page_gives_the_warranty_suggestion_its_why_step_and_link(clients, warranty_asset):
    today = today_utc()
    text = clients["admin"].get(f"/assets/{warranty_asset.id}").text
    why = f"Warranty ends on {_day(warranty_asset.warranty_end)}, within 90 days."
    assert f"{why} Renew the warranty or plan the replacement." in text
    _verdict_link(text, "/suggestions?check=warranty", "See suggestions for warranty ending")
    assert "Nothing needs attention." not in text
    assert warranty_asset.warranty_end > today


def test_asset_page_gives_a_leaver_suggestion_its_sentence_and_link(clients, make_asset, people):
    held = make_asset(name="Leaver laptop", owner_id=people["gone"].id)
    text = clients["admin"].get(f"/assets/{held.id}").text
    assert "Recover the device." in text
    _verdict_link(text, "/suggestions?check=leaver", "See suggestions for held by a leaver")


def test_asset_page_says_missing_since_with_the_stock_take_and_links_to_its_results(clients, make_asset, people, db):
    take = stocktake.start(db, people["admin"], None)
    db.commit()
    missing = make_asset(name="Gone walkabout", owner_id=people["admin"].id, missing_since=today_utc() - timedelta(days=2),
                         missing_stock_take_id=take.id)
    text = clients["admin"].get(f"/assets/{missing.id}").text
    assert f"Missing since {_day(missing.missing_since)} (stock-take {take.id})." in text
    _verdict_link(text, f"/stock-takes/{take.id}/results", f"See stock-take {take.id}")
    assert "Nothing needs attention." not in text


def test_asset_page_missing_without_a_stock_take_has_no_link(clients, make_asset, people):
    missing = make_asset(name="Lost", owner_id=people["admin"].id, missing_since=today_utc() - timedelta(days=1))
    text = clients["admin"].get(f"/assets/{missing.id}").text
    assert f"Missing since {_day(missing.missing_since)}." in text
    assert "/stock-takes/" not in text


def test_asset_page_with_no_suggestions_still_says_nothing_needs_attention(clients, make_asset, people):
    quiet = make_asset(name="Quiet", owner_id=people["admin"].id)
    text = clients["admin"].get(f"/assets/{quiet.id}").text
    assert "Nothing needs attention." in text
    assert "See suggestions" not in text


def test_asset_page_print_labels_is_there_for_viewers_and_editors(clients, warranty_asset):
    for role in ("viewer", "editor", "admin"):
        text = clients[role].get(f"/assets/{warranty_asset.id}").text
        _link(document_fromstring(text), f"/labels?asset={warranty_asset.id}", "Print labels")


def test_asset_page_for_a_tag_hidden_asset_is_not_found_so_nothing_leaks(app, db, make_asset, people):
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    hidden = make_asset(name="Hidden kit", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=3))
    limited = people["editor"]
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    response = _client(app, limited).get(f"/assets/{hidden.id}")
    assert response.status_code == 404
    assert "Hidden kit" not in response.text


# ----------------------------------------------------------------------------- the asset list (call 6, the mark)

def _marks(doc):
    marks = [node for node in doc.iter("*") if "sugg-mark" in node.classes]
    for mark in marks:
        assert mark.tag == "a"
        row = one(mark.xpath("ancestor::tr"), "marked asset row")
        name = one([cell for cell in row.findall("td") if "c-name" in cell.classes], "asset name cell")
        assert one(name.xpath(".//a[@href]"), "asset link").get("href") == mark.get("href")
    return marks


def _assert_mark(doc, asset_id, count):
    mark = one([m for m in _marks(doc) if m.get("href") == f"/assets/{asset_id}"], "suggestion mark")
    words = "1 suggestion" if count == 1 else f"{count} suggestions"
    assert mark.get("title") == mark.get("aria-label") == words
    assert node_text(mark) == str(count)


def test_the_list_marks_a_row_with_suggestions_and_not_the_others(clients, make_asset, warranty_asset, people):
    quiet = make_asset(name="Quiet", owner_id=people["admin"].id)
    text = clients["admin"].get("/assets").text
    doc = document_fromstring(text)
    _assert_mark(doc, warranty_asset.id, 1)
    assert len(_marks(doc)) == 1
    assert f'href="/assets/{quiet.id}" title=' not in text
    assert not doc.xpath("//*[@href=$url and @title]", url=f"/assets/{quiet.id}")


def test_the_mark_counts_every_suggestion_on_the_row(clients, make_asset, people):
    held = make_asset(name="Warranty and leaver", owner_id=people["gone"].id,
                      warranty_end=today_utc() + timedelta(days=4))
    text = clients["admin"].get("/assets").text
    _assert_mark(document_fromstring(text), held.id, 2)


def test_a_list_with_no_suggestions_has_no_mark(clients, make_asset, people):
    make_asset(name="Quiet", owner_id=people["admin"].id)
    text = clients["admin"].get("/assets").text
    assert "sugg-mark" not in text


def test_a_tag_limited_reader_never_sees_a_mark_or_a_row_for_a_hidden_asset(app, db, make_asset, people):
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    inside = make_asset(name="Visible kit", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=5))
    outside = make_asset(name="Hidden kit", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=5))
    assert tags.apply_form_tags(db, inside, "Servers") == []
    db.commit()
    limited = people["editor"]
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    text = _client(app, limited).get("/assets").text
    assert "Hidden kit" not in text
    _assert_mark(document_fromstring(text), inside.id, 1)
    assert f'/assets/{outside.id}' not in text


# ----------------------------------------------------------------------------- Home (call 6, the panel)

def _home_panel(html):
    doc = document_fromstring(html)
    title = one(doc.xpath("//*[@id='sugg-title']"), "Suggestions heading")
    assert node_text(title) == "Suggestions"
    return one(title.xpath("ancestor::section[@aria-labelledby='sugg-title']"), "Suggestions panel")


def _assert_warranty_count(panel):
    link = _link(panel, "/suggestions?check=warranty", "Warranty ending")
    badge = one(link.xpath("following-sibling::*[1]"), "warranty count")
    assert {"badge", "warn"} <= set(badge.classes) and node_text(badge) == "1"


def test_home_panel_for_a_viewer_lists_counts_the_urgent_and_the_whole_list(clients, warranty_asset):
    text = clients["viewer"].get("/").text
    panel = _home_panel(text)
    _assert_warranty_count(panel)
    urgent = one(panel.xpath(".//ol//li[.//a[@href=$href]]", href=f"/assets/{warranty_asset.id}"), "urgent asset")
    assert "Warranty ends on" in node_text(urgent)
    assert [node_text(a) for a in panel.xpath(".//a[@href='/suggestions']")] == ["Open full list", "See all suggestions"]


def test_home_panel_never_shows_the_removed_licence_check(clients, db, warranty_asset):
    """#418: counts and renewals left from before 3.6.0 no longer raise a licence suggestion."""
    _connect(db)
    _product(db, "sku-1", "SPE_E3", "E3")
    for role in ("editor", "viewer"):
        text = clients[role].get("/").text
        assert "Unused licences before renewal" not in text and "check=licence" not in text, role
        _link(_home_panel(text), "/suggestions?check=warranty", "Warranty ending")


def test_home_panel_is_hidden_when_there_are_no_suggestions(clients, make_asset, people):
    make_asset(name="Quiet", owner_id=people["admin"].id)
    text = clients["viewer"].get("/").text
    assert 'id="sugg-title"' not in text
    assert not document_fromstring(text).xpath("//*[@id='sugg-title' or @aria-labelledby='sugg-title']")


def test_home_panel_is_not_made_for_staff_who_are_sent_to_their_portal(app, db, clients, people, warranty_asset):
    response = clients["staff"].get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/my-assets"
    assert suggestions_panel(db, people["staff"]) is None
    assert suggestions_panel(db, people["viewer"]) is not None


def test_home_panel_for_a_tag_limited_reader_counts_only_what_they_may_see(app, db, make_asset, people):
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    inside = make_asset(name="Visible kit", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=5))
    make_asset(name="Hidden kit", owner_id=people["admin"].id, warranty_end=today_utc() + timedelta(days=5))
    tags.apply_form_tags(db, inside, "Servers")
    db.commit()
    limited = people["editor"]
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    text = _client(app, limited).get("/").text
    assert "Visible kit" in text and "Hidden kit" not in text
    _assert_warranty_count(_home_panel(text))


# ----------------------------------------------------------------------------- the bulk bar (call 4)

def test_the_bulk_bar_prints_labels_as_a_get_submit_with_no_csrf_token(clients, warranty_asset):
    for role in ("editor", "admin"):
        text = clients[role].get("/assets").text
        doc = document_fromstring(text)
        form = one(doc.xpath("//*[@id='bulk-form']"), "bulk form")
        assert form.tag == "form" and form.get("method") == "get", role
        button = one(form.xpath(".//button[@formaction='/labels']"), "print labels button")
        assert node_text(button) == "Print labels" and button.get("type") == "submit", role
        assert button.get("formmethod", "get") == "get" and button.get("form", "bulk-form") == "bulk-form", role
        assert "csrf_token" not in tostring(button, encoding="unicode", with_tail=False), role
        assert not form.xpath(".//*[@name='csrf_token' and not(self::button)]"), role
        assert not doc.xpath("//*[@form='bulk-form' and @name='csrf_token' and not(self::button)]"), role


def test_the_list_bar_stays_with_editors_so_a_viewer_prints_from_the_asset_page(clients, warranty_asset):
    """X3 (selection.list_state): the bar's boxes show only to people who may send or tag. A Viewer has no bar, so
    no Print labels there; the asset page still gives the Viewer one."""
    text = clients["viewer"].get("/assets").text
    assert 'id="bulk-form"' not in text
    assert not document_fromstring(text).xpath("//*[@id='bulk-form']")
    assert "Print labels" not in text
    asset_page = clients["viewer"].get(f"/assets/{warranty_asset.id}").text
    _link(document_fromstring(asset_page), f"/labels?asset={warranty_asset.id}", "Print labels")


def test_an_editor_keeps_export_and_gets_print_labels_on_the_bar(clients, warranty_asset):
    text = clients["editor"].get("/assets").text
    assert "Export selection" in text
    assert "Print labels" in text
    assert "Send email" in text


def test_staff_do_not_see_the_asset_list_or_its_bar(clients, warranty_asset):
    response = clients["staff"].get("/assets")
    assert response.status_code != 200 or "Print labels" not in response.text


# ----------------------------------------------------------------------------- the locations list (call 4)

@pytest.fixture()
def site(db, make_asset, people):
    store = Location(name="Store room")
    empty = Location(name="Empty room")
    db.add_all([store, empty])
    db.commit()
    kit = make_asset(name="Stock one", owner_id=people["admin"].id, location_id=store.id)
    return {"store": store, "empty": empty, "kit": kit}


def _location_row(doc, location):
    table = one([t for t in doc.iter("table") if "locations-list" in t.classes], "locations table")
    column = [node_text(h) for h in table.xpath("./thead/tr/th")].index("Name")
    return one([row for row in table.xpath("./tbody/tr") if node_text(row.findall("td")[column]) == location.name], location.name)


def test_the_location_row_has_print_labels_for_everyone_who_sees_assets(clients, site):
    for role in ("viewer", "editor", "admin"):
        text = clients[role].get("/locations").text
        doc = document_fromstring(text)
        _link(_location_row(doc, site["store"]), f'/labels?location={site["store"].id}', "Print labels for this location")
        assert f'href="/labels?location={site["empty"].id}"' not in text, role
        assert not doc.xpath("//*[@href=$url]", url=f'/labels?location={site["empty"].id}'), role
        assert "Print labels for this location" not in node_text(_location_row(doc, site["empty"])), role


def test_a_location_with_no_assets_offers_no_print_link(clients, site):
    text = clients["admin"].get("/locations").text
    assert text.count(">Print labels for this location</a>") == 1


def test_start_a_stock_take_here_is_a_post_form_for_those_who_may_run_one(clients, site):
    text = clients["editor"].get("/locations").text
    row = _location_row(document_fromstring(text), site["store"])
    form = one(row.xpath(".//form[@method='post' and @action='/stock-takes/new']"), "start stock-take")
    assert one(form.xpath(".//input[@name='location_id']"), "location").get("value") == str(site["store"].id)
    assert node_text(one(form.xpath(".//button[@type='submit']"), "start button")) == "Start a stock-take here"
    assert one(form.xpath(".//input[@name='csrf_token']"), "stock-take token").get("value")
    assert "Start a stock-take here" in clients["admin"].get("/locations").text


def test_viewers_do_not_see_start_a_stock_take(clients, site):
    text = clients["viewer"].get("/locations").text
    assert "Start a stock-take here" not in text
    assert "/stock-takes/new" not in text


def test_a_tag_limited_reader_prints_only_the_assets_they_may_see(app, db, make_asset, people, site):
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    shown = make_asset(name="Visible stock", owner_id=people["admin"].id, location_id=site["store"].id)
    hidden = make_asset(name="Hidden stock", owner_id=people["admin"].id, location_id=site["store"].id)
    tags.apply_form_tags(db, shown, "Servers")
    db.commit()
    limited = people["editor"]
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    client = _client(app, limited)
    row = _location_row(document_fromstring(client.get("/locations").text), site["store"])
    _link(row, f'/labels?location={site["store"].id}', "Print labels for this location")
    designer = client.get(f"/labels?location={site['store'].id}").text
    assert "1 label" in designer and "2 labels" not in designer and "3 labels" not in designer
    assert hidden.id != shown.id


# ----------------------------------------------------------------------------- statements (call 6 and the budget)

def test_the_asset_list_statement_count_does_not_grow_with_rows(app, admin_client, db, make_asset):
    """The marks, the bulk bar and the labels add a fixed number of statements however many rows there are."""
    today = today_utc()
    for n in range(3):
        make_asset(name=f"Few {n}", warranty_end=today + timedelta(days=5))
    db.expire_all()
    admin_client.get("/assets")  # warm the caches the page shares with every page
    with StatementCounter(app.state.engine) as few:
        assert admin_client.get("/assets").status_code == 200
    for n in range(20):
        make_asset(name=f"Many {n}", warranty_end=today + timedelta(days=5))
    db.expire_all()
    with StatementCounter(app.state.engine) as many:
        response = admin_client.get("/assets")
        assert response.status_code == 200
    assert len(_marks(document_fromstring(response.text))) == 23
    assert len(many.statements) == len(few.statements), (few.statements, many.statements)


def test_suggestions_and_labels_add_the_same_statements_to_a_page_of_any_size(app, admin_client, db, make_asset):
    """Home and the locations list too: one compute and one id query, however many assets or locations."""
    today = today_utc()
    make_asset(name="One", warranty_end=today + timedelta(days=5))
    db.add(Location(name="One place"))
    db.commit()
    admin_client.get("/")
    admin_client.get("/locations")
    with StatementCounter(app.state.engine) as home_few:
        admin_client.get("/")
    with StatementCounter(app.state.engine) as places_few:
        admin_client.get("/locations")
    for n in range(15):
        make_asset(name=f"Extra {n}", warranty_end=today + timedelta(days=5))
        db.add(Location(name=f"Place {n}"))
    db.commit()
    db.expire_all()
    with StatementCounter(app.state.engine) as home_many:
        admin_client.get("/")
    with StatementCounter(app.state.engine) as places_many:
        admin_client.get("/locations")
    assert len(home_many.statements) == len(home_few.statements)
    assert len(places_many.statements) == len(places_few.statements)
