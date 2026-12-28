"""Lists with the filter bar (2.25.0): the asset list's views row, filter bar, chips, sort links, tool marks,
health and empty states; the other lists' bars and empty states; the purpose lines.

The filters themselves are unchanged (app/register/services/asset_filters.py and each list's route); these tests pin what the
pages show and that every link keeps the existing parameter names.
"""
from __future__ import annotations

import html
from datetime import timedelta

import pytest
from lxml.html import document_fromstring, tostring
from sqlalchemy import event

from app.connectors.base import SecurityCounts
from app.models import Integration, SoftwareRequest, SourceRecord, User, utcnow
from app.register.routes.assets import SORT_FIELDS
from app.connectors.services import device_security
from app.register.services import list_view
from app.register.services import saved_filters as sf
from tests.html_query import asset_tags, one, text
from tests.template_files import TemplateTree

_n = [0]


def _sign_in(app, user):
    from fastapi.testclient import TestClient

    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _user(db, role="viewer", email=None):
    _n[0] += 1
    user = User(email=email or f"{role}{_n[0]}@example.test", display_name=f"{role.title()} {_n[0]}", role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def _record(db, asset, source, days_ago, retired=False):
    _n[0] += 1
    db.add(SourceRecord(source=source, external_id=f"{source}-{asset.id}-{_n[0]}", asset_id=asset.id,
                        synced_at=utcnow() - timedelta(days=days_ago), retired_in_source=retired))
    db.commit()


def _chip_links(page: str) -> list[str]:
    doc = document_fromstring(page)
    links = doc.xpath("//*[@data-chip-remove]")
    assert links == doc.xpath("//li/a[@data-chip-remove and string(@href)]")
    return [a.get("href") for a in links]


def _chips(page):
    group = one(document_fromstring(page).find_class("fchips"), "applied filters")
    result = []
    for chip in group.findall("li"):
        words = one(chip.find_class("fchip__text"), "filter description")
        label, value = words.getchildren()
        assert text(words) == f"{text(label)} {text(value)}"
        remove = one(chip.xpath("./a[@data-chip-remove]"), "remove filter")
        assert remove.get("aria-label") == f"Remove filter: {text(words)}"
        result.append((text(label), text(value)))
    return result


def _builder_count(page, count, wording):
    output = one(document_fromstring(page).xpath("//output[@data-count]"), "filter count")
    assert text(output) == str(count)
    assert text(output.getparent()) == f"{count} {wording}"


def _matches(page):
    doc = document_fromstring(page)
    controls = one(doc.xpath("//*[@data-list-controls]"), "list controls")
    output = one(doc.xpath("//output[@data-matches]"), "match count")
    assert controls in output.iterancestors() and output.get("aria-live") == "polite"
    assert "result__count" in output.getparent().classes and text(output.getparent()) == text(output)
    return text(output)


def _table(page):
    return one(document_fromstring(page).find_class("list--assets"), "assets table")


def _column(table, cls):
    return one([h for h in table.xpath("./thead/tr/th[@scope='col']") if cls in h.classes], cls)


def _cell(table, asset, cls):
    rows = table.xpath("./tbody/tr[td/a[@href=$url]]", url=f"/assets/{asset.id}")
    row = one(rows, asset.name)
    return one([td for td in row.findall("td") if cls in td.classes], cls)


def _sort(page, cls, direction, href):
    heading = _column(_table(page), cls)
    assert heading.get("aria-sort") == direction
    link = one(heading.xpath("./a"), "sort link")
    assert "sort" in link.classes and link.get("href") == href
    assert f'href="{html.escape(href)}"' in page
    return text(link)


# --------------------------------------------------------------------------- list_view helpers
def test_list_url_drops_one_pair_a_name_or_keeps_some():
    pairs = [("seen_by", "vcenter"), ("seen_by", "tenable"), ("stage", "in_use"), ("q", " ")]
    assert list_view.list_url("/assets", pairs) == "/assets?seen_by=vcenter&seen_by=tenable&stage=in_use"
    assert list_view.list_url("/assets", pairs, drop=("seen_by", "vcenter")) == "/assets?seen_by=tenable&stage=in_use"
    assert list_view.list_url("/assets", pairs, drop="seen_by") == "/assets?stage=in_use"
    assert list_view.list_url("/assets", pairs, keep=("stage",)) == "/assets?stage=in_use"
    assert list_view.list_url("/assets", []) == "/assets"


def test_chips_skip_the_search_and_unknown_names_and_encode_values():
    pairs = [("q", "dell"), ("stage", "in_use"), ("department", "R&D <x>"), ("other", "1"), ("sort", "name")]
    chips = list_view.chips("/assets", pairs, {"stage": "Stage", "department": "Department"},
                            lambda name, value: "In use" if name == "stage" else None)
    assert [(c.label, c.value) for c in chips] == [("Stage", "In use"), ("Department", "R&D <x>")]
    assert chips[0].remove_href == "/assets?q=dell&department=R%26D+%3Cx%3E&other=1&sort=name"
    assert chips[1].remove_href == "/assets?q=dell&stage=in_use&other=1&sort=name"


# --------------------------------------------------------------------------- the asset list's bar
def test_asset_list_bar_is_a_plain_get_form_with_the_old_parameter_names(admin_client, make_asset):
    make_asset(name="has-a-department", department="Ops")  # 2.39.0: departments in use are offered in the step
    page = admin_client.get("/assets").text
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@action='/assets' and @aria-label='Search the list']"), "asset search")
    assert "filterbar__form" in form.classes and form.get("method") == "get" and form.get("role") == "search"
    query = one(form.xpath(".//input[@name='q']"), "search query")
    assert query.get("id")
    assert text(one(form.xpath(".//label[@for=$key]", key=query.get("id")), "search label")) == "Search"
    button = one(form.xpath(".//button[@type='submit']"), "search button")
    assert set(button.classes) == {"btn", "secondary", "small", "filterbar__go"} and text(button) == "Search"
    assert "Apply filters" not in page
    assert "Clear all" not in page and "data-chip-remove" not in page
    assert _table(page).xpath("./thead//a[contains(@href, 'sort=name')]")
    for name in ("category", "stage", "owner", "classification", "source", "department", "filter",
                 "seen_by_any", "not_seen_by"):
        field = "seen_by" if name in {"seen_by_any", "not_seen_by"} else name
        op = "is_not" if name == "not_seen_by" else "is"
        step = document_fromstring(admin_client.get(f"/assets?fb={field}&fbop={op}").text)
        assert step.xpath("//form[@data-builder-values]//input[@name=$name]", name=name), name


def test_each_applied_filter_is_a_chip_whose_link_drops_only_it(admin_client, db, make_asset):
    owner = _user(db, "editor")
    make_asset(name="Kit", owner_id=owner.id)
    page = admin_client.get(f"/assets?stage=in_use&owner={owner.id}&seen_by=vcenter&seen_by=tenable&q=kit"
                            "&sort=name&dir=desc&comparison_at=2025-06-20T12:01:02Z").text
    clock = "&comparison_at=2025-06-20T12%3A01%3A02Z"
    chips = _chips(page)
    assert ("Lifecycle stage is", "In use") in chips
    assert ("Owner is", owner.display_name) in chips
    # Legacy all-of links still use CONNECTOR_KINDS order.
    assert ("Seen by is all of", "Tenable and vCenter") in chips
    links = _chip_links(page)
    assert len(links) == 3  # one chip per filter; the search text stays in its field, not a chip
    assert all("sort=name" in h and "dir=desc" in h for h in links)  # sort and direction kept
    assert next(h for h in links if "stage=" not in h) == f"/assets?q=kit&owner={owner.id}&seen_by=tenable&seen_by=vcenter&sort=name&dir=desc" + clock
    assert next(h for h in links if "seen_by" not in h) == f"/assets?q=kit&stage=in_use&owner={owner.id}&sort=name&dir=desc" + clock
    assert next(h for h in links if "owner=" not in h) == "/assets?q=kit&stage=in_use&seen_by=tenable&seen_by=vcenter&sort=name&dir=desc" + clock
    clear = "/assets?sort=name&dir=desc" + clock
    assert f'href="{html.escape(clear)}"' in page
    assert any(text(a) == "Clear all" for a in document_fromstring(page).xpath(
        "//*[@data-builder]//a[@href=$url]", url=clear))
    _builder_count(page, 0, "assets match")


def test_invalid_asset_filters_pause_until_cleared(admin_client, make_asset):
    make_asset(name="Listed thing")
    paused = admin_client.get("/assets?category=bogus&stage=nope&owner=%C2%B2")
    assert paused.status_code == 200 and "View paused" in paused.text
    assert any("Choose a valid filter" in text(a) for a in document_fromstring(paused.text).xpath("//*[@role='alert']"))
    assert "Listed thing" not in paused.text and "data-chip-remove" not in paused.text
    assert "data-matches" not in paused.text and "data-count" not in paused.text
    assert 'href="/assets?all=1"' in paused.text
    page = admin_client.get("/assets?all=1", follow_redirects=True).text
    assert "Listed thing" in page and "data-chip-remove" not in page
    _builder_count(page, 1, "asset")
    assert _matches(page) == "1 match"


def test_named_custom_and_no_owner_filters_read_in_words(admin_client, make_asset):
    make_asset(name="Lonely")
    page = admin_client.get("/assets?owner=none&filter=warranty_due").text
    chips = _chips(page)
    assert ("Owner is", "No owner") in chips
    assert ("Quick filter is", "Warranty due") in chips


def test_a_deactivated_owner_chip_still_names_them(admin_client, db, make_asset):
    gone = User(email="gone@example.test", display_name="Gone Person", role="editor", is_active=False)
    db.add(gone)
    db.commit()
    make_asset(name="Left behind", owner_id=gone.id)
    page = admin_client.get(f"/assets?owner={gone.id}").text
    assert ("Owner is", "Gone Person") in _chips(page)


def test_the_alert_hand_back_stays_in_the_form_and_every_link(admin_client):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Alert hand-back requires Assizio Intelligence")
    page = admin_client.get("/assets?alert=new&stage=in_use").text
    doc = document_fromstring(page)
    assert doc.xpath("//form[@action='/assets']//input[@type='hidden' and @name='alert' and @value='new']")
    assert _chip_links(page) == ["/assets?alert=new"]
    assert any(text(a) == "Clear all" for a in doc.xpath("//*[@data-builder]//a[@href='/assets?alert=new']"))
    assert "Use this filter for an alert" in page


def test_the_export_link_still_carries_the_whole_query(admin_client):
    page = admin_client.get("/assets?stage=in_use&seen_by=vcenter&comparison_at=2025-06-20T12:01:02Z").text
    assert 'href="/export/assets.csv?stage=in_use&amp;seen_by=vcenter&amp;comparison_at=2025-06-20T12%3A01%3A02Z"' in page


def test_sort_links_keep_the_filters_and_mark_the_current_column(admin_client, make_asset):
    make_asset(name="A thing")
    page = admin_client.get("/assets").text
    _sort(page, "c-tag", "ascending", "/assets?sort=asset_tag&dir=desc")
    page = admin_client.get("/assets?stage=in_use&sort=name&dir=desc").text
    _sort(page, "c-name", "descending", "/assets?stage=in_use&sort=name&dir=asc")
    _sort(page, "c-tag", None, "/assets?stage=in_use&sort=asset_tag&dir=asc")
    # DDR-020: Category and Next review are hidden by default, so ask for them.
    shown = "columns=asset_tag,name,category,stage,warranty,review"
    kept = "columns=asset_tag%2Cname%2Ccategory%2Cstage%2Cwarranty%2Creview"  # sort links re-encode the commas
    page = admin_client.get(f"/assets?stage=in_use&{shown}&sort=name&dir=desc").text
    for field in ("asset_tag", "name", "category", "lifecycle_stage", "warranty_end", "next_review"):
        assert field in SORT_FIELDS
        assert f"sort={field}" in page
    category = admin_client.get(f"/assets?stage=in_use&{shown}&sort=category&dir=asc").text
    assert _sort(category, "c-cat", "ascending", f"/assets?stage=in_use&sort=category&dir=desc&{kept}") == "Category"


def test_rows_show_tag_in_mono_name_with_host_and_owner_with_team(admin_client, db, make_asset):
    owner = _user(db, "editor")
    laptop = make_asset(name="Dell Latitude", hostname="LAP-LDN-0412", owner_id=owner.id, owner_group="Finance")
    shared = make_asset(name="Shared kit", owner_group="Estates")
    page = admin_client.get("/assets").text
    assert laptop.asset_tag in asset_tags(page, r"HW-\d+")
    # 2.40.0: the type tile is the cell's last child, after the host name.
    table = _table(page)
    name, sub, tile = _cell(table, laptop, "c-name").getchildren()
    assert name.tag == "a" and name.get("href") == f"/assets/{laptop.id}" and text(name) == "Dell Latitude"
    # DDR-020: the line under the name reads category, subtype, then the host name in mono.
    assert sub.tag == "small" and "cell-sub" in sub.classes and text(sub).startswith("Hardware")
    assert text(one(sub.find_class("mono"), "host name")) == "LAP-LDN-0412"
    assert "type-tile" in tile.classes and tile.get("aria-hidden") == "true"
    for asset, primary, secondary in ((laptop, owner.display_name, "Finance"), (shared, "Estates", "Team")):
        main, detail = _cell(table, asset, "c-user").getchildren()
        assert main.tag == "b" and text(main) == primary
        assert detail.tag == "small" and text(detail) == secondary


# --------------------------------------------------------------------------- tool marks and health
def test_tool_marks_show_only_switched_on_tools_in_each_state(admin_client, db, make_asset):
    db.add_all([Integration(kind="vcenter", enabled=True, settings={"seen_within_days": "7"}),
                Integration(kind="tenable", enabled=True, settings={}),
                Integration(kind="defender", enabled=False, settings={})])
    db.commit()
    asset = make_asset(name="Server")
    _record(db, asset, "vcenter", 1)
    _record(db, asset, "tenable", 40)
    _record(db, asset, "defender", 1)
    page = admin_client.get("/assets").text
    table = _table(page)
    assert text(_column(table, "c-tools")) == "Seen by"
    cell = _cell(table, asset, "c-tools")
    marks = one(cell.find_class("tools"), "tool marks").find_class("tool")
    assert any(set(m.classes) == {"tool"} and m.get("title") == "Seen by vCenter" for m in marks)
    assert any(set(m.classes) == {"tool", "is-missing"} and
               m.get("title") == "Not seen by Tenable within its period" for m in marks)
    assert "Defender" not in tostring(cell, encoding="unicode", with_tail=False)
    assert "Dashed: listed before, not within the tool's period" in page


def test_a_switched_on_tool_with_no_record_is_marked_never_seen(admin_client, db, make_asset):
    db.add(Integration(kind="intune", enabled=True, settings={}))
    db.commit()
    asset = make_asset(name="Unknown to Intune")
    cell = _cell(_table(admin_client.get("/assets").text), asset, "c-tools")
    mark = one(cell.find_class("tool"), "Intune mark")
    assert set(mark.classes) == {"tool", "is-off"} and mark.get("title") == "Never seen by Intune"


def test_no_tool_column_or_legend_when_no_tool_is_switched_on(admin_client, make_asset):
    make_asset(name="Plain")
    page = admin_client.get("/assets").text
    head = one(_table(page).findall("thead"), "asset headings")
    assert "c-tools" not in tostring(head, encoding="unicode", with_tail=False)
    assert not document_fromstring(page).find_class("legend-line")


def test_health_from_the_counts_and_nothing_where_no_tool_reported(admin_client, db, make_asset):
    crit, high, eos, clean, none = (make_asset(name=n) for n in ("Crit", "High", "Eos", "Clean", "None"))
    for n, asset in enumerate((crit, high, clean)):
        db.add(SourceRecord(source="tenable", external_id=f"t-{n}", asset_id=asset.id, synced_at=utcnow()))
    db.add(SourceRecord(source="defender", external_id="d-1", asset_id=eos.id, synced_at=utcnow()))
    db.flush()
    device_security.store(db, "tenable", {"t-0": SecurityCounts(critical=1, high=0, medium=0, low=0),
                                          "t-1": SecurityCounts(critical=0, high=2, medium=0, low=0),
                                          "t-2": SecurityCounts(critical=0, high=0, medium=4, low=9)},
                          {"t-0", "t-1", "t-2"})
    device_security.store(db, "defender", {"d-1": SecurityCounts(eos=1, eos_upcoming=0, weaknesses=3)}, {"d-1"})
    db.commit()
    marks = device_security.health_for_assets(db, [crit.id, high.id, eos.id, clean.id, none.id])
    assert {k: (v.tone, v.text) for k, v in marks.items()} == {
        crit.id: ("bad", "Critical"), high.id: ("warn", "Attention"), eos.id: ("warn", "Attention"),
        clean.id: ("ok", "Healthy")}
    page = admin_client.get("/assets").text
    table = _table(page)
    assert text(_column(table, "c-health")) == "Health"
    for asset, tone, label in ((crit, "bad", "Critical"), (clean, "ok", "Healthy")):
        badge = one(_cell(table, asset, "c-health").find_class("badge"), asset.name)
        assert set(badge.classes) == {"badge", tone} and text(badge) == label
    missing = [n for n in table.getroottree().getroot().find_class("visually-hidden") if text(n) == "Not reported"]
    assert one(missing, "unreported health").getparent() == _cell(table, none, "c-health")


def test_no_health_column_without_counts(admin_client, make_asset):
    make_asset(name="Plain")
    assert "c-health" not in admin_client.get("/assets").text


def test_the_list_page_statement_count_does_not_grow_with_rows(app, admin_client, db, make_asset):
    """Tool marks and health are read in fixed statements: 3 rows and 20 rows cost the same."""
    db.add_all([Integration(kind="vcenter", enabled=True, settings={}), Integration(kind="tenable", enabled=True, settings={})])
    db.commit()

    def add(count, start):
        for n in range(start, start + count):
            owner = User(email=f"o{n}@example.test", display_name=f"O {n}", role="editor", is_active=False)
            db.add(owner)
            db.commit()
            asset = make_asset(name=f"Row {n}", owner_id=owner.id, hostname=f"host-{n}")
            _record(db, asset, "vcenter", 1)
            db.add(SourceRecord(source="tenable", external_id=f"tn-{n}", asset_id=asset.id, synced_at=utcnow()))
            db.flush()
            device_security.store(db, "tenable", {f"tn-{n}": SecurityCounts(critical=n % 2, high=0, medium=0, low=0)},
                                  {f"tn-{n}"})
            db.commit()

    def count():
        statements: list[str] = []

        def record(conn, cursor, statement, params, context, executemany):
            if "FROM app_settings" in statement or "FROM categories" in statement or "AS renewals_overdue" in statement:
                return
            statements.append(statement)

        db.expire_all()
        event.listen(app.state.engine, "before_cursor_execute", record)
        try:
            assert admin_client.get("/assets").status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", record)
        return len(statements)

    add(3, 0)
    small = count()
    add(17, 3)
    assert count() == small


# --------------------------------------------------------------------------- views row and saved filters
def _views(page):
    nav = one(document_fromstring(page).find_class("views"), "saved views")
    assert nav.tag == "nav" and nav.get("aria-label") == "Saved views"
    return nav


def _save_menus(page):
    return [n for n in document_fromstring(page).find_class("save-view") if "sort-view" not in n.classes]


def test_views_row_lists_saved_filters_and_marks_the_open_one(app, db):
    user = _user(db)
    sf.save(db, user, "In use", "stage=in_use", SORT_FIELDS)
    db.commit()
    c = _sign_in(app, user)
    page = c.get("/assets").text
    nav = _views(page)
    first = one(nav.xpath("./a[@href='/assets']"), "all assets")
    assert text(first) == "All assets" and first.get("aria-current") == "page"
    nav = _views(c.get("/assets?stage=in_use").text)
    saved = one(nav.xpath("./a[@href='/assets?stage=in_use']"), "saved view")
    assert saved.get("aria-current") == "page" and text(saved) == "In use"
    assert saved.xpath("./*[1][self::svg]") and not (saved.text or "").strip()
    first = one(nav.xpath("./a[@href='/assets']"), "all assets")
    assert text(first) == "All assets" and "aria-current" not in first.attrib


def test_all_bypasses_a_default_view_so_it_never_bounces_back(app, db):
    # #673: the Query ribbon's Views menu. A default view redirects the bare list, so All must carry all=1.
    user = _user(db, "admin")
    c = _sign_in(app, user)
    form = {"key": "assets", "name": "Mine", "default": "1", "query": "stage=in_use", "csrf_token": c.csrf_token}
    assert c.post("/list-views?action=/assets", data=form).status_code == 303
    assert c.get("/assets").status_code == 303
    nav = _views(c.get("/assets?all=1").text)
    first = one(nav.xpath("./a[@href='/assets?all=1']"), "all assets")
    assert text(first) == "All assets" and first.get("aria-current") == "page"


def test_no_views_row_without_saved_filters(app, db):
    assert not document_fromstring(_sign_in(app, _user(db)).get("/assets").text).find_class("views")


def test_save_view_sits_in_the_result_line_only_when_filtered(app, db):
    c = _sign_in(app, _user(db))
    assert not _save_menus(c.get("/assets").text)
    page = c.get("/assets?stage=in_use").text
    # 2.39.0: the Sort menu comes first in the result line, then Save view.
    save = one(_save_menus(page), "save view")
    actions = save.getparent()
    assert "result__actions" in actions.classes and actions.index(save) == 1
    sort = actions[0]
    assert sort.tag == save.tag == "details"
    assert set(sort.classes) == {"menu", "save-view", "sort-view"} and set(save.classes) == {"menu", "save-view"}
    assert save.xpath(".//form[@method='post' and @action='/assets/saved-filters']")


# --------------------------------------------------------------------------- empty states
def _empty(page):
    return one(document_fromstring(page).find_class("empty"), "empty state")


def _empty_title(state):
    return text(one(state.xpath(".//h2"), "empty state heading"))


def _empty_action(state, href):
    link = one(state.xpath(".//a[@href=$url]", url=href), href)
    assert set(link.classes) == {"btn"}
    return text(link)


def test_nothing_matches_offers_clear_all(admin_client, make_asset):
    # DDR-019: a search that finds nothing keeps the toolbar and shows the small drawn message naming the search.
    make_asset(name="Something")
    page = admin_client.get("/assets?q=zzzz&sort=name").text
    doc = document_fromstring(page)
    assert doc.find_class("qry"), "the toolbar stays for a search that found nothing"
    assert not doc.find_class("empty")
    state = one(doc.find_class("no-matches"), "no matches")
    assert text(one(state.find_class("empty-inline__title"), "title")) == "No assets match \u201czzzz\u201d"
    link = one(state.xpath(".//a[@href=$url]", url="/assets?sort=name"), "clear link")
    assert text(link) == "Clear the search and filters"
    assert state.find_class("empty-inline__art")


def test_an_empty_register_offers_new_asset_only_to_editors(app, db):
    editor_page = _sign_in(app, _user(db, "editor")).get("/assets").text
    state = _empty(editor_page)
    assert _empty_title(state) == "No assets yet"
    assert _empty_action(state, "/assets/new") == "New asset"
    viewer_page = _sign_in(app, _user(db, "viewer")).get("/assets").text
    assert _empty_title(_empty(viewer_page)) == "No assets yet"
    assert not document_fromstring(viewer_page).xpath("//*[@href='/assets/new']")
    assert 'href="/assets/new"' not in viewer_page


@pytest.mark.parametrize("path,filtered,title,action", [
    ("/contracts", "/contracts?kind=licence", "No contracts", "/contracts/new"),
    ("/people", "/people?q=zzzz", "No people", "/people/new"),
    ("/suppliers", "/suppliers?q=zzzz", "No suppliers", "/suppliers/new"),
    ("/locations", "/locations?q=zzzz", "No locations", "/locations/new"),
    ("/requests", "/requests?decision=denied", "No ", "/requests/new"),
])
def test_other_lists_have_both_empty_states(app, db, path, filtered, title, action):
    # DDR-019: a filter that finds nothing keeps the toolbar and shows the small "no matches" message; a list with
    # nothing in it yet shows the drawn panel and no toolbar.
    editor = _sign_in(app, _user(db, "editor"))
    page = editor.get(filtered).text
    doc = document_fromstring(page)
    assert not doc.find_class("empty")
    state = one(doc.find_class("no-matches"), "no matches")
    assert text(one(state.find_class("empty-inline__title"), "title")).startswith(title)
    # Requests always asks for the whole list, so a default view is not applied again (#812).
    clear = one(state.xpath(".//a[@href=$url]", url=path + ("?all=1" if path == "/requests" else "")), "clear link")
    assert text(clear) == "Clear the search and filters"
    if path != "/people":  # people always holds the signed-in user
        page = editor.get(path).text
        assert _empty_action(_empty(page), action)
        nothing = document_fromstring(page)
        assert not nothing.xpath("//*[@data-list-controls]") and not nothing.find_class("filterbar")
        viewer_page = _sign_in(app, _user(db, "viewer")).get(path).text
        assert not [a for a in document_fromstring(viewer_page).xpath("//a[@href=$url]", url=action)
                    if "btn" in a.classes]


# --------------------------------------------------------------------------- the other lists' bars
def test_contract_chips_name_the_values_and_ignore_bad_ones(admin_client, db, make_contract):
    owner = _user(db, "editor")
    make_contract(name="Deal", reference="D-1", owner_id=owner.id, kind="licence")
    page = admin_client.get(f"/contracts?kind=licence&owner={owner.id}&due=90").text
    chips = _chips(page)
    assert ("Kind is", "Licence") in chips
    assert ("Owner is", owner.display_name) in chips
    assert any(label.startswith("Due") for label, _ in chips)
    assert _chip_links(page)[0] == f"/contracts?owner={owner.id}&due=90"
    page = admin_client.get("/contracts?kind=bogus&due=7").text
    assert "data-chip-remove" not in page and "Clear all" not in page


def test_request_chips(admin_client, db):
    db.add(SoftwareRequest(application_name="Visio", requester_email="a@example.test", decision="approved"))
    db.commit()
    paused = admin_client.get("/requests?decision=approved&application_type=nonsense")
    assert paused.status_code == 400 and "View paused" in paused.text
    assert "Visio" not in paused.text and "data-chip-remove" not in paused.text
    page = admin_client.get("/requests?decision=approved").text
    assert "Visio" in page and _matches(page) == "1 match"
    assert ("Decision is", "Approved") in _chips(page)
    group = one(document_fromstring(page).find_class("fchips"), "applied filters")
    assert "Application type" not in tostring(group, encoding="unicode", with_tail=False)
    assert _chip_links(page) == ["/requests"]


@pytest.mark.parametrize("path,key", [("/people", "people"), ("/suppliers", "suppliers"),
                                      ("/locations", "locations"), ("/teams", "teams"), ("/discovered", "discovery")])
def test_each_list_shows_its_result_count(admin_client, path, key):
    # A search always shows the toolbar, even on a list with nothing in it yet (DDR-019).
    empty = admin_client.get(path, params={"q": "NoSuchListRow69742"})
    assert empty.status_code == 200 and empty.text.count("data-list-controls") == 1
    controls = one(document_fromstring(empty.text).xpath("//*[@data-list-controls]"), "list controls")
    search = one(controls.xpath(".//form[@role='search' and @action=$path]", path=path), "list search")
    assert search.get("aria-label") == f"Search {key}"
    assert _matches(empty.text) == "0 matches"
    page = admin_client.get(path)
    assert page.status_code == 200
    if "data-list-controls" in page.text:
        number, noun = _matches(page.text).split(" ")
        assert number.isdecimal() and number != "0" and noun == ("match" if number == "1" else "matches")
    else:
        assert document_fromstring(page.text).find_class("empty"), "a list with nothing yet shows its empty state"


# --------------------------------------------------------------------------- purpose lines
@pytest.mark.parametrize("path,purpose", [
    ("/assets", "Every device and service in the register, with its owner, its stage and the tools that see it."),
    ("/discovered", "Devices a connector found that nobody has triaged yet."),
    ("/import/assets", "Add or update assets in bulk from a CSV file."),
    ("/contracts", "Warranties, support, licences, subscriptions and other agreements"),
    ("/renewals", "Contracts still open for renewal that end in the next 365 days"),
    ("/suppliers", "The companies you buy from"),
    ("/people", "Everyone who can own assets or sign in"),
    ("/teams", "Groups of people who own assets together."),
    ("/locations", "The sites and rooms where physical assets are kept"),
    ("/requests", "Record each decision here so approved software traces back to its approval."),
])
def test_each_list_page_has_a_purpose_line(admin_client, path, purpose):
    page = admin_client.get(path).text
    line = one(document_fromstring(page).find_class("page-sub"), "purpose")
    assert line.tag == "p" and purpose in text(line), path
    assert "\u2014" not in text(line) and "\u2013" not in text(line) and "&mdash;" not in text(line)


def test_the_list_templates_carry_no_dashes_in_their_wording():
    from pathlib import Path

    root = TemplateTree()
    for name in ("assets_list", "discovered", "import", "contracts_list", "renewals", "suppliers_list",
                 "people_list", "teams_list", "locations_list", "requests_list"):
        text = (root / f"{name}.html").read_text()
        assert "—" not in text and "–" not in text and "&mdash;" not in text, name


def test_teams_cards_show_where_it_came_from_and_the_counts_in_words(app, db):
    from app.register.models import Team, TeamMember

    team = Team(name="Platform", name_key="platform", source="entra")
    db.add(team)
    db.commit()
    member = _user(db, "staff")
    db.add(TeamMember(team_id=team.id, user_id=member.id, source="entra"))
    db.commit()
    page = _sign_in(app, _user(db, "editor")).get("/teams").text
    table = one(document_fromstring(page).xpath("//table[contains(@class,'is-cards')]"), "teams table")
    row = one(table.xpath("./tbody/tr"), "team row")
    assert text(one(row.xpath("./td[@data-card='title']"), "title")) == "Platform"
    assert text(one(row.xpath("./td[contains(@class,'card-summary')]"), "summary")) == "Entra department1 member · 0 assets"
    assert text(one(row.xpath("./td[contains(@class,'card-chip')]"), "chip")) == ""
