"""Page tests for the search results page, the top bar form, the palette dialog, the help
sections (2.37.0, issue 84). The smoke script's own checks are in test_smoke_search.py."""
import re
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring, tostring

from app import models
from tests.html_query import one, text as html_text

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")

KIND_ORDER = ["asset", "person", "team", "contract", "supplier", "request", "location"]


def _by_class(root, tag, token):
    return one([node for node in root.iter(tag) if token in node.classes], f"{tag}.{token}")


def _search_field(doc, form, field_id, label):
    assert form.get("role") == "search" and form.get("method") == "get" and form.get("action") == "/search"
    field = one(doc.xpath("//*[@id=$id]", id=field_id), field_id)
    assert form.xpath(".//input[@type='search' and @name='q']") == [field]
    assert html_text(one(form.xpath(".//label[@for=$id]", id=field_id), label)) == label
    return field


def _quick_form(doc):
    return one(doc.xpath("//*[@data-list-controls]//form[@role='search']"), "quick search form")


def _groups(doc):
    groups = [node for node in doc.xpath("//*[@class]") if "search-group" in node.classes]
    for group in groups:
        assert group.tag == "section" and "card" in group.classes
        assert re.fullmatch(r"results-[a-z]+", group.get("id", ""))
        assert doc.xpath("//*[@id=$id]", id=group.get("id")) == [group]
    return groups


def _group(doc, kind):
    return one([g for g in _groups(doc) if g.get("id") == f"results-{kind}"], kind)


def _hit(section, href, label):
    hits = _by_class(section, "ul", "search-hits")
    link = one(hits.xpath("./li/a[@href=$url]", url=href), label)
    assert html_text(link) == label
    return link.getparent()


def _pager(page, href, label):
    pager = _by_class(_group(document_fromstring(page), "asset"), "nav", "pager")
    assert pager.get("aria-label") == "Pages"
    link = one(pager.xpath(".//a"), label)
    assert link.get("href") == href and html_text(link) == label
    # Protect one layer of entities so the same link must carry the escaped query.
    raw = _by_class(_group(document_fromstring(page.replace("&", "&amp;")), "asset"), "nav", "pager")
    assert one(raw.xpath(".//a"), label).get("href") == href.replace("&", "&amp;")
    return link


def _client(app, db, role, email):
    user = models.User(email=email, display_name=f"{role.title()} Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    client.user = user
    return client


@pytest.fixture()
def marigold(db, make_asset, make_contract):
    """One matching row per kind, all sharing the word 'marigold'."""
    rows = {}
    rows["asset"] = make_asset(name="Marigold laptop")
    rows["asset"].hostname = "marigold-01"
    rows["person"] = models.User(email="marigold.adams@example.test", display_name="Marigold Adams",
                                 role="viewer", is_active=True)
    rows["team"] = models.Team(name="Marigold Crew", name_key="marigold crew", source="manual")
    rows["contract"] = make_contract(name="Marigold Lease")
    rows["supplier"] = models.Supplier(name="Marigold Foundry", country="United Kingdom")
    rows["request"] = models.SoftwareRequest(application_name="Marigold Suite", decision="pending",
                                             fs_ticket="SR-90001")
    rows["location"] = models.Location(name="Marigold Hall", kind="Office", address="4 Marigold Way")
    db.add(rows["person"])
    db.add(rows["team"])
    db.add(rows["supplier"])
    db.add(rows["request"])
    db.add(rows["location"])
    db.commit()
    return rows


LEVELS = [("staff", "search.staff@example.test"), ("viewer", "search.viewer@example.test"),
          ("editor", "search.editor@example.test"), ("admin", "search.admin@example.test")]


def level_client(app, db, level):
    role, email = next(entry for entry in LEVELS if entry[0] == level)
    return _client(app, db, role, email)


@pytest.fixture()
def viewer_client(app, db):
    return _client(app, db, "viewer", "search.viewer@example.test")


# ------------------------------------------------------------------ the page per level
@pytest.mark.parametrize("level", [role for role, _ in LEVELS])
def test_search_opens_for_every_signed_in_level(app, db, level):
    client = level_client(app, db, level)
    assert client.get("/search?q=marigold").status_code == 200


@pytest.mark.parametrize("level", ["viewer", "editor", "admin"])
def test_register_levels_get_the_register_purpose_line(app, db, level):
    page = level_client(app, db, level).get("/search?q=marigold").text
    assert "Everything in the register that matches your search, grouped by type." in page


def test_staff_get_their_own_purpose_line(app, db):
    page = level_client(app, db, "staff").get("/search?q=marigold").text
    assert "Your own items that match your search." in page
    assert "Everything in the register" not in page


def test_the_page_title_says_search(app, db):
    page = level_client(app, db, "viewer").get("/search?q=marigold").text
    assert "Search &middot; " in page


# ------------------------------------------------------------------ the form at the top
def test_the_form_at_the_top_of_the_page(app, db):
    page = level_client(app, db, "viewer").get("/search?q=marigold").text
    doc = document_fromstring(page)
    form = _quick_form(doc)
    assert _search_field(doc, form, "q-search", "Quick search").get("value") == "marigold"
    assert html_text(one(form.xpath(".//button[@type='submit']"), "search submit button")) == "Search"


def test_the_field_is_not_autofocused_and_holds_no_hidden_type_without_a_kind(app, db):
    page = level_client(app, db, "viewer").get("/search?q=marigold").text
    assert "autofocus" not in page
    doc = document_fromstring(page)
    _quick_form(doc)
    assert not doc.xpath("//*[@name='type']")


# ------------------------------------------------------------------ the empty states
def test_a_query_too_short_asks_for_two_characters(app, db):
    page = level_client(app, db, "viewer").get("/search?q=x").text
    assert "Type at least two characters to search." in page
    note = _by_class(document_fromstring(page), "p", "search-note")
    assert "Nothing matches" not in html_text(note)


def test_a_missing_query_asks_for_two_characters(app, db):
    page = level_client(app, db, "viewer").get("/search").text
    assert "Type at least two characters to search." in page


def test_nothing_matches_names_the_query(app, db):
    page = level_client(app, db, "viewer").get("/search?q=zzqqxx").text
    note = _by_class(document_fromstring(page), "p", "search-note")
    assert html_text(note) == "Nothing matches zzqqxx. Check the spelling, or try fewer words."
    assert html_text(one(note.xpath(".//b"), "unmatched query")) == "zzqqxx"


def test_markup_in_the_query_arrives_as_text(app, db):
    page = level_client(app, db, "viewer").get("/search?q=<script>alert(1)</script>").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)" not in page


# ------------------------------------------------------------------ the count and the groups
def test_the_count_line_is_singular_for_one_hit(app, db, make_asset):
    make_asset(name="Vellum laptop")
    page = level_client(app, db, "viewer").get("/search?q=vellum").text
    assert html_text(_by_class(document_fromstring(page), "p", "search-count")) == "1 result"


def test_the_count_line_is_plural_for_several_hits(app, db, make_asset):
    make_asset(name="Vellum alpha")
    make_asset(name="Vellum beta")
    page = level_client(app, db, "viewer").get("/search?q=vellum").text
    assert html_text(_by_class(document_fromstring(page), "p", "search-count")) == "2 results"


def test_one_section_per_group_in_kind_order_with_the_right_ids_and_headings(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold").text
    doc = document_fromstring(page)
    groups = _groups(doc)
    assert [group.get("id") for group in groups] == [f"results-{kind}" for kind in KIND_ORDER]
    labels = ["Assets", "People", "Teams", "Contracts", "Suppliers", "Software requests", "Locations"]
    for group, kind, label in zip(groups, KIND_ORDER, labels, strict=True):
        title_id = f"results-{kind}-title"
        assert group.get("aria-labelledby") == title_id
        heading = one(doc.xpath("//*[@id=$id]", id=title_id), title_id)
        assert group.xpath(".//h2") == [heading] and html_text(heading) == label


def test_an_asset_hit_links_by_name_with_tag_and_host_as_the_detail(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold").text
    asset = marigold["asset"]
    hit = _hit(_group(document_fromstring(page), "asset"), f"/assets/{asset.id}", "Marigold laptop")
    assert html_text(_by_class(hit, "span", "search-hit__detail")) == f"{asset.asset_tag}, marigold-01"


def test_a_person_hit_links_to_the_person_page(app, db, viewer_client, marigold):
    # 2.41.0 (#251): the person's own page (2.40.0), no longer the filtered People list.
    page = viewer_client.get("/search?q=marigold").text
    _hit(_group(document_fromstring(page), "person"), f'/people/{marigold["person"].id}', "Marigold Adams")
    assert "/people?q=" not in page


def test_a_hit_without_a_detail_shows_no_detail_span(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold").text
    section = _group(document_fromstring(page), "team")
    _hit(section, f'/teams/{marigold["team"].id}', "Marigold Crew")
    assert "search-hit__detail" not in tostring(section, encoding="unicode", with_tail=False)


def test_a_location_hit_links_to_the_filtered_location_list(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold").text
    href = f'/locations?{urlencode({"q": "Marigold Hall"})}'
    _hit(_group(document_fromstring(page), "location"), href, "Marigold Hall")


def test_the_hits_share_a_plain_list_with_a_detail_span_after_the_label(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold").text
    section = _group(document_fromstring(page), "asset")
    hit = _hit(section, f'/assets/{marigold["asset"].id}', "Marigold laptop")
    detail = _by_class(hit, "span", "search-hit__detail")
    link = hit.find("a")
    assert list(hit) == [link, detail] and len(detail) == 0
    assert re.fullmatch(r"/assets/\d+", link.get("href"))
    assert not (hit.text or "").strip() and all(not (node.tail or "").strip() for node in hit)


# ------------------------------------------------------------------ more than a group shows
def test_see_every_match_in_assets_appears_only_above_the_group_limit(app, db, viewer_client, make_asset):
    for n in range(11):
        make_asset(name=f"Zircon {n}")
    page = viewer_client.get("/search?q=zircon").text
    assert "See every match in assets" in page
    assert "/search?q=zircon&amp;type=asset" in page


def test_no_see_every_match_link_within_the_group_limit(app, db, viewer_client, make_asset):
    for n in range(10):
        make_asset(name=f"Zircon {n}")
    page = viewer_client.get("/search?q=zircon").text
    assert "See every match" not in page


# ------------------------------------------------------------------ listing one kind
def test_one_kind_shows_the_heading_line_and_the_way_back(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold&type=asset").text
    doc = document_fromstring(page)
    assert html_text(_by_class(doc, "h2", "search-kind-line")) == "Assets matching marigold"
    back = one(doc.xpath("//main//a[@href='/search?q=marigold']"), "back link")
    assert html_text(back) == "Back to every result"
    kind = one(_quick_form(doc).xpath(".//input[@name='type']"), "record type")
    assert kind.get("type") == "hidden" and kind.get("value") == "asset"


def test_one_kind_hides_the_all_types_count_line(app, db, viewer_client, marigold):
    page = viewer_client.get("/search?q=marigold&type=asset").text
    assert "search-count" not in page


def test_the_first_page_of_52_offers_only_the_next_page(app, db, viewer_client, make_asset):
    for n in range(52):
        make_asset(name=f"Zircon {n}")
    page = viewer_client.get("/search", params={"q": "zircon", "type": "asset"}).text
    _pager(page, "/search?q=zircon&type=asset&page=2", "Next page")
    assert "Next page" in page and "Previous page" not in page


def test_the_second_page_of_52_offers_only_the_previous_page(app, db, viewer_client, make_asset):
    for n in range(52):
        make_asset(name=f"Zircon {n}")
    page = viewer_client.get("/search", params={"q": "zircon", "type": "asset", "page": "2"}).text
    assert "Previous page" in page and "Next page" not in page
    link = _pager(page, "/search?q=zircon&type=asset", "Previous page")
    assert {"btn", "secondary"} <= set(link.classes)


# ------------------------------------------------------------------ Staff only see their own
def test_staff_find_an_asset_in_their_name_and_link_to_my_items(app, db, make_asset):
    client = level_client(app, db, "staff")
    asset = make_asset(name="Vellum laptop in my name")
    asset.assigned_user_id = client.user.id
    db.commit()
    page = client.get("/search?q=vellum").text
    _hit(_group(document_fromstring(page), "asset"), "/my-assets", "Vellum laptop in my name")


def test_staff_do_not_find_an_asset_that_is_not_theirs(app, db, make_asset):
    client = level_client(app, db, "staff")
    mine = make_asset(name="Zephyr laptop in my name")
    mine.assigned_user_id = client.user.id
    db.commit()
    make_asset(name="Zephyr tower in the register")
    page = client.get("/search?q=zephyr").text
    assert "Zephyr laptop in my name" in page
    assert "Zephyr tower in the register" not in page


def test_staff_see_no_other_kinds(app, db, make_asset, db_session=None):
    client = level_client(app, db, "staff")
    asset = make_asset(name="Quillon laptop in my name")
    asset.assigned_user_id = client.user.id
    db.commit()
    db.add(models.Location(name="Quillon Hall", kind="Office"))
    db.commit()
    page = client.get("/search?q=quillon").text
    doc = document_fromstring(page)
    assert [g.get("id") for g in _groups(doc)] == ["results-asset"]
    assert not doc.xpath("//*[@id='results-location']")
    assert 'id="results-location"' not in page


def test_staff_get_no_paging_across_the_register(app, db, viewer_client, make_asset):
    for n in range(11):
        make_asset(name=f"Umberstone {n}")
    assert "See every match" in viewer_client.get("/search?q=umberstone").text


# ------------------------------------------------------------------ the top bar
@pytest.mark.parametrize("level", [role for role, _ in LEVELS])
def test_the_top_bar_search_form_posts_to_search_for_every_level(app, db, level):
    page = level_client(app, db, level).get("/search?q=marigold").text
    doc = document_fromstring(page)
    bar = _by_class(doc, "header", "appbar")
    form = _by_class(bar, "form", "search-form")
    _search_field(doc, form, "global-search", "Search the register")


@pytest.mark.parametrize("level", ["viewer", "editor", "admin"])
def test_the_top_bar_holds_the_palette_button_for_register_levels(app, db, level):
    page = level_client(app, db, level).get("/search?q=marigold").text
    bar = _by_class(document_fromstring(page), "header", "appbar")
    button = one(bar.xpath(".//button[@data-palette-open]"), "palette button")
    assert html_text(_by_class(button, "span", "search-btn__label")) == "Search or jump to"


def test_staff_have_the_plain_form_and_no_palette_button(app, db):
    page = level_client(app, db, "staff").get("/search?q=marigold").text
    doc = document_fromstring(page)
    form = _by_class(_by_class(doc, "header", "appbar"), "form", "search-form")
    _search_field(doc, form, "global-search", "Search the register")
    assert all("search-btn" not in node.classes for node in doc.xpath("//*[@class]"))
    assert "data-palette" not in page and 'class="search-btn"' not in page


# ------------------------------------------------------------------ the palette dialog
def test_the_dialog_builds_groups_in_the_results_container(app, db, viewer_client):
    page = viewer_client.get("/assets").text
    dialog = _by_class(document_fromstring(page), "dialog", "palette")
    assert "data-palette-assets" not in tostring(dialog, encoding="unicode", with_tail=False)
    box = one(dialog.xpath(".//*[@role='listbox' and @data-palette-list]"), "palette list")
    results = one(box.xpath("./*[@data-palette-results]"), "results container")
    pages = one(box.xpath("./*[@role='group' and @aria-labelledby='palette-g-pages']"), "pages group")
    assert box.index(results) < box.index(pages)


def test_the_dialog_and_its_field_are_named_for_the_register(app, db, viewer_client):
    page = viewer_client.get("/assets").text
    dialog = _by_class(document_fromstring(page), "dialog", "palette")
    field = one(dialog.xpath(".//input[@data-palette-input and @role='combobox']"), "palette input")
    label = "Search the register, pages and help"
    assert dialog.get("aria-label") == field.get("aria-label") == label
    assert field.get("placeholder") == label


def test_the_dialog_empty_text_names_names_tags_and_people(app, db, viewer_client):
    page = viewer_client.get("/assets").text
    assert "Nothing matches. Try a name, a tag, a person or a page's name." in page


# ------------------------------------------------------------------ the palette script
def palette_block():
    return APP_JS[APP_JS.index("command palette (2.32.0)"):]


def test_the_top_result_becomes_current_when_the_groups_arrive_unless_the_arrows_moved():
    block = (ROOT / "app/static/js/app.js").read_text()
    block = block[block.index("command palette (2.32.0)"):]
    assert "if (!moved) { setActive(null); }" in block
    assert block.count("moved = true;") == 1 and block.count("moved = false;") == 2  # declared, reset on typing


def test_the_script_fetches_the_groups_feed_and_says_what_it_does():
    block = palette_block()
    assert "2.37.0 groups from /search/all" in block
    assert 'fetch("/search/all?q=" + encodeURIComponent(query)' in block
    assert "/search/assets" not in block and "showAssets" not in block


def test_the_script_builds_the_groups_with_text_content_only():
    block = palette_block()
    assert "data-palette-results" in block and "data-palette-assets" not in block
    assert "textContent" in block and "innerHTML" not in block
    assert 'box.setAttribute("data-palette-group", "r-" + kind);' in block
    assert 'option("palette-r-" + kind + "-" + i, result.href)' in block
    assert 'all.appendChild(textEl("span", "See every result on the results page"));' in block


def test_the_script_only_accepts_the_links_the_page_hands_out():
    block = palette_block()
    assert '/^\\/(assets\\/[0-9]+|my-assets|teams\\/[0-9]+|contracts\\/[0-9]+|requests\\/[0-9]+|licences\\/[0-9]+|people\\/[0-9]+|suppliers\\/[0-9]+|(locations|search)\\?[^#\\s]*)$/.test(href)' in block
    assert '/^[a-z]+$/.test(kind)' in block


def test_the_script_hides_a_result_group_without_visible_results():
    block = palette_block()
    refresh = block[block.index("function refresh()"):block.index("function option(")]
    assert 'palette.querySelectorAll("[data-palette-group]")' in refresh


def test_the_script_builds_the_heading_before_the_options():
    block = palette_block()
    show = block[block.index("function showGroups("):block.index("function fetchGroups(")]
    assert show.index('box.appendChild(heading)') < show.index("box.appendChild(link)")


# ------------------------------------------------------------------ help
@pytest.mark.parametrize("level", ["viewer", "editor", "admin"])
def test_the_getting_started_help_page_holds_the_searching_section(app, db, level):
    response = level_client(app, db, level).get("/help/getting-started")
    assert response.status_code == 200
    page = response.text
    assert "Searching" in [html_text(h) for h in document_fromstring(page).xpath("//article//section/h2")]
    assert "software requests and locations at once" in page
    assert "custom fields included" in page
    assert ("You only find what you could already open, and the search only offers pages your access level "
            "can open.") in page
    assert "Finding a page or an asset" not in page  # the 2.32.0 section described the old asset-only search


def test_staff_cannot_open_the_getting_started_searching_section(app, db):
    assert level_client(app, db, "staff").get("/help/getting-started").status_code == 403


@pytest.mark.parametrize("level", [role for role, _ in LEVELS])
def test_the_portal_help_page_holds_the_items_searching_section(app, db, level):
    response = level_client(app, db, level).get("/help/portal")
    assert response.status_code == 200
    page = response.text
    assert "Searching your items" in [html_text(h) for h in document_fromstring(page).xpath("//article//section/h2")]
    assert "their tag, name, serial number, manufacturer and model" in page
    assert "You only find your own items." in page


# ------------------------------------------------------------------ the palette feed
def test_the_all_feed_answers_with_groups_and_the_page_link(app, db, viewer_client, marigold):
    body = viewer_client.get("/search/all", params={"q": "marigold"}).json()
    assert [group["kind"] for group in body["groups"]] == KIND_ORDER
    assert body["page"] == "/search?q=marigold"
    assert body["groups"][0]["all"] == "/search?q=marigold&type=asset"
    first = body["groups"][0]["results"][0]
    assert first["label"] == "Marigold laptop" and first["href"] == f'/assets/{marigold["asset"].id}'


def test_the_all_feed_page_is_empty_when_nothing_matches(app, db, viewer_client):
    body = viewer_client.get("/search/all", params={"q": "zzqqxx"}).json()
    assert body["groups"] == [] and body["page"] == ""


# ------------------------------------------------------------------ signed out
def test_signed_out_search_is_sent_to_the_sign_in_page(client):
    response = client.get("/search?q=marigold")
    assert response.status_code == 303
    assert response.headers["location"].startswith(f"/login?next={quote('/search?q=marigold', safe='')}")


# ------------------------------------------------------------------ #464 statement timeout
def test_search_page_handles_statement_timeout_cleanly(app, db, viewer_client, make_asset, monkeypatch):
    from sqlalchemy import text
    from app.register.routes import search as search_routes
    from app.register.services import search as search_service

    make_asset(name="Marigold timeout laptop")
    monkeypatch.setattr(search_routes, "STATEMENT_TIMEOUT_MS", 50)

    def slow(session, scope, q, **kwargs):
        session.execute(text("SELECT pg_sleep(0.5)"))
        return search_service.Results(str(q))

    monkeypatch.setattr(search_service, "run", slow)
    response = viewer_client.get("/search?q=marigold")
    assert response.status_code == 200
    assert "The search took too long to run." in response.text
    doc = document_fromstring(response.text)
    assert "The search took too long to run." in html_text(_by_class(doc, "p", "search-note"))
    assert "Nothing matches marigold" not in html_text(doc)
    assert "Nothing matches <b>marigold</b>" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert db.execute(text("SELECT current_setting('statement_timeout')")).scalar() != "50ms"


def test_search_all_sets_statement_timeout_and_returns_clean_json_on_timeout(
        app, db, viewer_client, make_asset, monkeypatch):
    from sqlalchemy import text
    from app.register.routes import search as search_routes
    from app.register.services import search as search_service

    make_asset(name="Marigold palette laptop")
    monkeypatch.setattr(search_routes, "STATEMENT_TIMEOUT_MS", 50)

    def slow(session, scope, q, **kwargs):
        session.execute(text("SELECT pg_sleep(0.5)"))
        return search_service.Results(str(q))

    monkeypatch.setattr(search_service, "run", slow)
    response = viewer_client.get("/search/all", params={"q": "marigold"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["timed_out"] is True
    assert body["groups"] == [] and body["page"] == ""
    assert body["query"] == "marigold"
    assert "took too long" in body["message"]
    assert db.execute(text("SELECT current_setting('statement_timeout')")).scalar() != "50ms"

