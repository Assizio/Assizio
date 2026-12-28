"""Adapter and browser fixtures for the shared builder. No live connections."""
import csv
from io import StringIO
import re
from urllib.parse import urlencode

from lxml.html import document_fromstring
from starlette.datastructures import QueryParams

from app.register.services import list_filters as lf
from tests.html_query import asset_tags, one, text
from tests.test_asset_grouped import _assert_columns, _search_form
from tests.test_asset_grouped import estate as tagged_estate  # noqa: F401 (pytest fixture)
from tests.test_list_filters import FIELDS, group, term


def model():
    fields = [FIELDS[0], lf.Field("tags", "Tags", "tags", None, (
        ("1", "Infra"), ("2", "Production"), ("3", "EUC"), ("4", "Retired"), ("5", "Long" * 25),
    )), *FIELDS[1:], lf.Field("owner", "Owner", "choice", None, search_url="/fixture-owners")]
    columns = [lf.Column("name", "Name", True), lf.Column("tags", "Tags"), lf.Column("owner", "Owner")]
    root = group(group(term("tags", "has_all", "1", "2")),
                 group(term("tags", "has_any", "3"), term("name", "ends_with", "02")), match="any")
    params = QueryParams([("stage", "active"), ("stage", "loan"), ("page", "8"), ("sort", "name"),
                          ("expr", lf.encode(dict(v=1, root=root))), ("columns", "tags,name,owner")])
    return lf.controls("example", "/example", params, fields, columns, ["name", "tags"], 2,
                       all_url="/example?all=1", save_url="/save", teams=[dict(value="2", label="Operations")],
                       visible_export_url="/visible", full_export_url="/full")


def render(app, controls):
    template = app.state.templates.env.from_string(
        '{% from "_macros.html" import list_controls with context %}{{ list_controls(model) }}')
    return template.render(model=controls, csrf_token="fixture")


def _assert_context(html):
    doc = document_fromstring(html)
    stages = _search_form(doc).xpath(".//input[@name='stage' and @type='hidden' and not(@disabled)]")
    assert stages == doc.xpath("//*[@name='stage']")
    assert [field.get("value") for field in stages] == ["active", "loan"]
    assert 'name="page"' not in html and not doc.xpath("//*[@name='page']")
    _assert_columns(doc, "tags,name,owner")
    save = one(doc.xpath("//form[@data-save-view and @method='post' and @action='/save']"), "save view")
    one(save.xpath(".//input[@type='hidden' and @name='csrf_token']"), "save view CSRF field")
    for url, label in (("/visible", "Export visible columns"), ("/full", "Full export")):
        link = one(doc.xpath("//*[@data-list-controls]//a[@href=$url]", url=url), label)
        assert text(link) == label


def _assert_explorer_label(html):
    doc = document_fromstring(html)
    form = _search_form(doc)
    field = one(form.xpath(".//input[@name='q' and @type='search']"), "search field")
    assert field.get("id") and doc.xpath("//*[@id=$id]", id=field.get("id")) == [field]
    label = one(form.xpath(".//label[@for=$id]", id=field.get("id")), "search label")
    assert text(label) == "Asset or person"


def _assert_all_link(html, href):
    links = document_fromstring(html).xpath("//*[@data-list-controls]//a")
    link = one([a for a in links if text(a) == "All"], "All link")
    assert link.get("href") == href


def test_controls_preserve_context_and_pause_unavailable_filters(app):
    html = render(app, model())
    _assert_context(html)
    _assert_explorer_label(render(app, dict(model(), key="explorer_start")))
    assert "2 matches" in html and "Operations" in html
    _assert_all_link(render(app, dict(model(), all_url=None)), "/example?all=1")
    company = render(app, dict(model(), all_url=None, action="/example?company=1"))
    # Both All and Clear all use this fallback URL.
    links = document_fromstring(company).xpath("//a[@href='/example?company=1&all=1']")
    assert company.count('href="/example?company=1&amp;all=1"') == len(links)
    _assert_all_link(company, "/example?company=1&all=1")
    restricted = render(app, dict(model(), can_share=False, columns=[]))
    assert "Operations" not in restricted and "data-list-columns" not in restricted
    paused = render(app, dict(model(), error="Choose another field."))
    doc = document_fromstring(paused)
    alert = one(doc.xpath("//*[@data-list-controls]//*[@role='alert']"), "paused controls")
    assert "Choose another field." in text(alert)
    assert not doc.xpath("//form")
    assert '<form' not in paused and '/save' not in paused and '/visible' not in paused


def test_support_operator_gets_list_controls_without_register_preferences(app, db):
    from tests.test_problem_reports_pages import _support

    reports = _support(app, db).get("/support/reports")
    assert reports.status_code == 200
    assert reports.text.count("/static/js/list-controls.js") == 1
    assert "data-save-view" not in reports.text and "/list-views" not in reports.text


def test_ordered_columns_follow_matching_assets(db, admin_client):
    """Small #577 fixture. Keep the two large measurements in the release slot."""
    from tests.estate_data import seed

    estate = seed(db, 108)
    root = group(term("tags", "has_any", str(estate.tag)), term("name", "matches", "Estate laptop ??????"),
                 group(*(term("name", "ends_with", str(i)) for i in (0, 1, 2)), match="any"))
    raw = urlencode({"expr": lf.encode(dict(v=1, root=root))})
    expected = [i for i in range(108) if i % 10 in (0, 2)]
    labels = [f"HW-{i:06}" for i in expected]
    projection = raw + "&columns=name,tags,asset_tag,days_in_stage"
    page = admin_client.get("/assets?" + projection)
    assert page.status_code == 200
    assert f"{len(expected)} matches" in page.text
    doc = document_fromstring(page.text)
    _assert_columns(doc, "name,tags,asset_tag,days_in_stage")
    assert asset_tags(page.text, r"HW-\d+") == labels
    # Also catch extra tag marks outside the asset rows, as the original page-wide check did.
    marks = [text(node) for node in doc.xpath("//*[@class]")
             if "tag" in node.classes and re.fullmatch(r"HW-\d+", text(node))]
    assert marks == labels
    records = []
    for number in range(1, 4):
        api = admin_client.get(f"/api/v1/assets?{raw}&page={number}&limit=10").json()
        assert api["total"] == len(expected)
        records.extend(item["id"] for item in api["items"])
    assert records == [estate.devices[i] for i in expected]
    exported = admin_client.get("/export/assets.csv?" + projection + "&projection=visible")
    assert exported.status_code == 200
    heading, *rows = csv.reader(StringIO(exported.content.decode("utf-8-sig")))
    assert heading == ["Name", "Tags", "Asset ID", "Days in stage"]
    assert [row[2] for row in rows] == labels
    assert all(row[1] == "North" for row in rows)


def test_reopen_ordered_group_as_a_restricted_recipient(app, db, admin_client, tagged_estate):
    """Unavailable tag choices pause the expression. A permitted expression still respects row scope."""
    from app.models import AccessLimit, ListView, Team, TeamMember, User
    from tests.test_saved_filters_pages import _client, _user

    items, tag_ids = tagged_estate
    infra, production, euc, _ = map(str, tag_ids)
    owner = db.query(User).filter_by(email="admin@example.test").one()
    recipient = _user(db)
    team = Team(name="Fleet", name_key="fleet")
    db.add(team)
    db.flush()
    db.add_all(TeamMember(team_id=team.id, user_id=p.id) for p in (owner, recipient))
    db.add(AccessLimit(tag_id=tag_ids[0], user_id=recipient.id))
    db.commit()
    reader = _client(app, recipient)

    def share(root):
        query = urlencode(dict(expr=lf.encode(dict(v=1, root=root)), sort="name", dir="asc",
                               columns="tags,name,asset_tag"))
        saved = admin_client.post("/list-views?action=/assets", data={
            "key": "assets", "team_id": team.id, "name": "Fleet laptops", "query": query,
            "csrf_token": admin_client.csrf_token,
        })
        assert saved.status_code == 303, saved.text
        view = db.query(ListView).filter_by(name="Fleet laptops").one()
        return f"/assets?saved_view={view.id}"

    link = share(group(group(term("tags", "has_all", infra, production)),
                       group(term("tags", "has_any", euc), term("name", "ends_with", "02")), match="any"))
    own = admin_client.get(link, follow_redirects=True)
    assert "2 matches" in own.text
    assert [a.name for a in items if a.asset_tag in own.text] == ["LON-01", "LON-02"]
    paused = reader.get(link, follow_redirects=True)
    doc = document_fromstring(paused.text)
    assert text(one(doc.xpath("//h1"), "page heading")) == "View paused"
    assert any("Choose a valid filter" in text(alert) for alert in doc.xpath("//*[@role='alert']"))
    assert all(a.asset_tag not in paused.text for a in items)

    updated = share(group(term("name", "matches", "LON-*"),
                          group(term("name", "ends_with", "01"), term("name", "ends_with", "02"), match="any")))
    assert updated == link
    page = reader.get(link, follow_redirects=True)
    doc = document_fromstring(page.text)
    count = one(doc.xpath("//*[@data-list-controls]//*[@data-matches]"), "recipient match count")
    assert text(count) == "1 match"
    _assert_columns(doc, "tags,name,asset_tag")
    assert [a.name for a in items if a.asset_tag in page.text] == ["LON-01"]
    query = page.url.query.decode()
    # The API accepts predicates and paging only. Presentation options must fail explicitly.
    assert reader.get("/api/v1/assets?" + query).status_code == 400
    response = reader.get("/api/v1/assets", params={"expr": QueryParams(query)["expr"]})
    assert response.status_code == 200 and response.json()["total"] == 1
    assert [row["id"] for row in response.json()["items"]] == [items[0].id]
    exported = reader.get("/export/assets.csv?" + query + "&projection=visible")
    assert exported.status_code == 200
    heading, row = csv.reader(StringIO(exported.content.decode("utf-8-sig")))
    assert heading == ["Tags", "Name", "Asset ID"] and row[1:] == ["LON-01", items[0].asset_tag]


def test_reconciliation_form_is_not_a_shareable_list(db, admin_client, tagged_estate):
    import pytest

    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Reconciliation report requires Assizio Intelligence")
    from app.models import AccessLimit
    from app.platform.services import access
    from tests.test_saved_filters_pages import _client, _user

    path = "/software/evidence/review"
    page = admin_client.get(path + "?page=1")
    assert page.status_code == 200
    assert "data-list-controls" not in page.text and "data-save-view" not in page.text
    for query in ("q=test", "columns=name", "saved_view=1", "page=1&page=2", "expr=broken"):
        assert admin_client.get(path + "?" + query).status_code == 400
    # Register owners are exempt from tag limits. Use an ordinary administrator.
    admin = _user(db, "limited-admin@example.test", role="admin")
    db.add(AccessLimit(tag_id=tagged_estate[1][0], user_id=admin.id))
    db.commit()
    assert access.is_limited(db, admin)
    assert _client(admin_client.app, admin).get(path).status_code == 403


def test_list_controls_renders_the_query_ribbon(app):
    """Every list shares the Query ribbon: Views menu, Share and export, Columns, + Filter and pills from the tree."""
    controls = dict(model(), views=[dict(label="Mine", href="/example?saved_view=7", id=7, shared=False),
                                    dict(label="Team", href="/example?saved_view=8", id=8, shared=True)])
    doc = document_fromstring(render(app, controls))
    ribbon = one(doc.xpath("//*[@data-list-controls and @data-query-ribbon]"), "ribbon")
    assert [text(a) for a in ribbon.xpath(".//nav[@aria-label='Saved views']/a")][:1] == ["All"]
    assert ribbon.xpath(".//nav[@aria-label='Saved views']//a[@href='/example?saved_view=8']//*[text()='Shared']")
    one(ribbon.xpath(".//*[@data-list-save]"), "Save view")
    one(ribbon.xpath(".//*[@data-list-add]"), "+ Filter")
    one(ribbon.xpath(".//*[@data-list-columns]"), "Columns")
    one(ribbon.xpath(".//*[@data-list-link]"), "Copy link")
    assert ribbon.xpath(".//a[@class='qry-x' and contains(@aria-label, 'Remove filter')]")
    assert any(text(a) == "Clear all" for a in ribbon.xpath(".//a"))
    plain = document_fromstring(render(app, dict(model(), fields=[], columns=[], save_url=None, expr=None, tree=None)))
    assert not plain.xpath("//*[@data-list-add or @data-list-columns or @data-list-save]")
    assert not any(text(a) == "Clear all" for a in plain.xpath("//a"))


def test_filter_trigger_uses_anchored_popover_menu_with_no_js_fallback(app):
    """#673: + Filter renders a DDR-006 popover_menu with native popovertarget, Close, Apply, Edit all filters and GET fallback."""
    doc = document_fromstring(render(app, model()))
    wrap = one(doc.xpath("//*[@data-list-add and @data-filter-popover]"), "+ Filter popover wrapper")
    menu = one(wrap.xpath("./div[contains(@class, 'control-menu')]"), "popover_menu container")
    trigger = one(menu.xpath("./button[@type='button' and @popovertarget]"), "+ Filter trigger")
    target = trigger.get("popovertarget")
    assert target == "qry-filter-example" and "control-trigger" in trigger.classes
    panel = one(menu.xpath("./div[@id=$id and @popover='auto' and @role='group']", id=target), "anchored popover")
    assert "control-popover" in panel.classes and panel.get("aria-labelledby") == f"{target}-title"
    one(panel.xpath("./p[@id=$id]", id=f"{target}-title"), "popover title")
    close = one(panel.xpath("./button[@type='button' and @popovertarget=$id and @popovertargetaction='hide']", id=target), "Close")
    assert text(close) == "Close"
    actions = one(panel.xpath(".//*[@data-filter-popover-actions]"), "enhanced actions")
    assert "hidden" in actions.attrib
    assert text(one(actions.xpath("./button[@data-filter-apply]"), "Apply")) == "Apply"
    advanced = one(actions.xpath("./button[@data-filter-advanced]"), "Edit all filters")
    assert text(advanced) == "Edit all filters" and advanced.get("aria-haspopup") == "dialog"
    body = one(panel.xpath(".//*[@data-filter-popover-body]"), "no-JS body")
    assert body.xpath(".//a[@href]"), "working no-JS fallback link inside popover"
