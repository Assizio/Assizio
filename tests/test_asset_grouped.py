"""Shared filter results under company and tag limits (#119, #549, #606)."""
from dataclasses import replace
from datetime import timedelta
import re
from urllib.parse import urlencode

import pytest
from lxml.html import document_fromstring
from starlette.datastructures import QueryParams

from app.collaboration.services import selection
from app.models import AssetTag, Company, Tag, User, utcnow
from app.register.services import asset_filters, filter_values, list_filters, tags
from app.register.services.search_scope import scope_for
from tests.html_query import one, text


def group(*children, match="all"):
    return dict(match=match, children=list(children))


def term(key, op, *values):
    return dict(field=key, op=op, values=list(map(str, values)))


def query(*children):
    return urlencode({"expr": list_filters.encode(dict(v=1, root=group(*children)))})


@pytest.fixture
def estate(db, make_asset):
    other = Company(name="Other", name_key="other")
    db.add(other)
    labels = ["Infra", "Production", "EUC", "Retired"]
    lookup = {name: Tag(name=name, name_key=name.lower()) for name in labels}
    db.add_all(lookup.values())
    db.flush()
    assets = []
    for name, names in [("LON-01", labels[:2]), ("LON-02", ["EUC"]), ("LON-03", ["Infra", "Retired"]),
                        ("PAR-04", []), ("LON-05", ["Infra", "Production"])]:
        item = make_asset(name=name, **({"company_id": other.id} if name == "LON-05" else {}))
        assets.append(item)
        for label in names:
            db.add(AssetTag(asset_id=item.id, tag_id=lookup[label].id))
    db.commit()
    return assets, [lookup[key].id for key in labels]


def test_exact_results(db, estate, admin_client):
    items, (infra, prod, euc, retired) = estate
    admin = db.query(User).filter_by(email="admin@example.test").one()
    both = term("tags", "has_all", infra, prod)
    mixed = query(term("tags", "has_any", infra, euc), term("name", "matches", "LON-*"),
                  term("tags", "has_none", retired))
    nested = query(group(both, group(term("tags", "has_any", euc), term("name", "ends_with", "02")), match="any"))
    for raw, expected in [(mixed, items[:2]), (query(both), items[:1]),
                          (query(term("tags", "untagged")), items[3:4]), (nested, items[:2])]:
        ids = [a.id for a in expected]
        assert selection.matching_ids(db, admin, "asset", raw) == ids
        response = admin_client.get("/api/v1/assets?" + raw)
        assert response.status_code == 200, response.text
        assert [row["id"] for row in response.json()["items"]] == ids
        for path in ["/assets?", "/export/assets.csv?"]:
            page = admin_client.get(path + raw)
            assert page.status_code == 200
            assert [item.id for item in items if item.asset_tag in page.text] == ids
    scope = scope_for(admin)
    for permitted, expected in [(frozenset(), []), (frozenset([infra]), items[:1])]:
        params = filter_values.permitted("assets", QueryParams(query(term("tags", "has_any", infra),
                                         term("name", "ends_with", "01"))), replace(scope, tag_limit=permitted))
        assert asset_filters.asset_query(db, asset_filters.parse(db, params)).all() == expected
    db.get(Tag, prod).name = "Live"
    db.commit()
    assert selection.matching_ids(db, admin, "asset", query(both)) == [items[0].id]
    db.delete(db.get(Tag, prod))
    db.commit()
    assert "View paused" in admin_client.get("/assets?" + query(both)).text
    assert admin_client.get("/export/assets.csv?" + query(both)).status_code == 400
    assert admin_client.get("/api/v1/assets?" + query(both)).status_code == 400


def test_stage_time(db, make_asset, admin_client):
    asset = make_asset()
    asset.stage_changed_at = utcnow() - timedelta(days=12, hours=1)
    db.commit()
    data = admin_client.get("/api/v1/assets").json()["items"][0]
    assert data["days_in_stage"] == 12
    assert data["entered_stage_at"] == asset.stage_changed_at.isoformat()


def _tag_href(page, asset_id, label):
    doc = document_fromstring(page)
    table = one([t for t in doc.iter("table") if "list--assets" in t.classes], "assets table")
    row = one(table.xpath("./tbody/tr[td//a[@href=$url]]", url=f"/assets/{asset_id}"), "asset row")
    cell = one([td for td in row.findall("td") if "c-tags" in td.classes], "assigned tags")
    link = one([a for a in cell.iter("a") if text(a) == label], label)
    assert link.get("href")
    return link.get("href")


def _search_form(doc):
    controls = one(doc.xpath("//*[@data-list-controls]"), "list controls")
    return one(controls.xpath(".//form[@method='get' and @role='search']"), "list search")


def _assert_columns(doc, expected):
    field = one(_search_form(doc).xpath(".//input[@name='columns']"), "selected columns")
    assert field.get("type") == "hidden" and "disabled" not in field.attrib
    assert field.get("value") == expected


def test_columns_tag_links_and_export(db, admin_client, estate):
    import csv

    assets, labels = estate
    assets[0].stage_changed_at = utcnow() - timedelta(days=7, hours=1)
    db.commit()
    raw = "columns=asset_tag,name,days_in_stage,tags&sort=days_in_stage&dir=desc"
    page = admin_client.get("/assets?" + raw).text
    assert "Days in stage" in page and "Untagged" in page and "Infra · Manual" in page
    assert page.index("LON-01") < page.index("LON-02")
    link = _tag_href(page, assets[0].id, "Infra · Manual")
    result = admin_client.get(link).text
    assert "LON-01" in result and "LON-03" in result and "LON-02" not in result and "LON-05" not in result
    csv_text = admin_client.get("/export/assets.csv?projection=visible&" + raw).text
    rows = list(csv.reader(csv_text.lstrip(chr(65279)).splitlines()))
    assert rows[0] == ["Asset ID", "Name", "Days in stage", "Tags"]
    assert len(rows) == 5 and rows[1][1:] == ["LON-01", "7", "Infra, Production"]


def test_saved_team_view(db, app, admin_client, estate):
    from app.models import AccessLimit, ListView, Team, TeamMember
    from app.register.services import list_views
    from tests.test_saved_filters_pages import _client, _user

    items, (infra, prod, euc, retired) = estate
    owner = db.query(User).filter_by(email="admin@example.test").one()
    reader = _user(db)
    client = _client(app, reader)
    team = Team(name="Operations", name_key="operations")
    db.add(team)
    db.flush()
    db.add_all([TeamMember(team_id=team.id, user_id=p.id) for p in (owner, reader)])
    db.add(AccessLimit(tag_id=infra, user_id=reader.id))
    db.commit()
    raw = query(term("tags", "has_any", infra), term("name", "ends_with", "01"))
    raw += "&category=hardware&category=virtual&sort=name&dir=desc&columns=name,tags,asset_tag"
    form = {"key": "assets", "name": "London", "default": "1", "team_id": str(team.id), "query": raw,
            "csrf_token": admin_client.csrf_token}
    url = "/list-views?action=/assets"
    response = admin_client.post(url, data=form)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/assets?" + str(QueryParams(raw))
    view = db.query(ListView).filter_by(name="London").one()
    saved = f"/assets?saved_view={view.id}"
    assert admin_client.get("/assets").headers["location"] == "/assets?" + str(QueryParams(raw))
    assert admin_client.get("/assets?all=1").status_code == 200
    assert admin_client.get("/assets?q=PAR").status_code == 200
    assert list_views.resolve(db, reader, "assets", {}) == QueryParams()
    assert saved in client.get("/assets").text
    assert selection.matching_ids(db, reader, "asset", f"saved_view={view.id}") == [items[0].id]
    exported = client.get(f"/export/assets.csv?saved_view={view.id}&projection=visible")
    assert exported.status_code == 200 and items[0].asset_tag in exported.text
    assert all(item.asset_tag not in exported.text for item in items[1:])
    reopened = client.get(saved, follow_redirects=True)
    assert reopened.status_code == 200 and items[0].asset_tag in reopened.text
    assert all(item.asset_tag not in reopened.text for item in items[1:])
    _assert_columns(document_fromstring(reopened.text), "name,tags,asset_tag")
    assert client.post(url, data=dict(form, csrf_token=client.csrf_token)).status_code == 403
    assert admin_client.post(url, data=dict(form, query="expr=broken")).status_code == 400
    db.query(TeamMember).filter_by(user_id=owner.id).delete()
    db.commit()
    assert client.get(saved).status_code == 404
    assert list_views.options(db, reader, "assets", "/assets")["views"] == []


def test_list_preferences_do_not_save_a_filter(db, admin_client):
    from app.register.services import list_views

    user = db.query(User).filter_by(email="admin@example.test").one()
    form = {"key": "assets", "preference": "1", "query": "q=London&columns=name,missing,tags,asset_tag",
            "csrf_token": admin_client.csrf_token}
    url = "/list-views?action=/assets"
    assert admin_client.post(url, data=form).status_code == 303
    params = list_views.resolve(db, user, "assets", {})
    assert list(params) == ["columns"]
    assert not list_views.resolve(db, user, "assets_hardware", {})
    assert not list_views.resolve(db, user, "contracts", {})
    assert list_views.resolve(db, user, "assets", {"all": "1"}) == QueryParams("all=1")
    page = admin_client.get("/assets", follow_redirects=True)
    _assert_columns(document_fromstring(page.text), "name,tags,asset_tag")
    assert admin_client.post(url, data=dict(form, key="unregistered")).status_code == 403
    assert admin_client.post("/list-views?action=//example.test", data=form).status_code == 400


def _confirmation(page, path):
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@method='post' and @action=$path]", path=path), "confirm tag changes")
    field = one(form.xpath(".//input[@name='confirmation']"), "confirmation revision")
    assert field.get("type") == "hidden" and "disabled" not in field.attrib
    revision = field.get("value", "")
    assert re.fullmatch("[a-f0-9]+", revision)
    return revision


def test_manual_removal_keeps_the_rule_and_the_one_chip(db, estate, admin_client):
    from app.models import TagRule
    from app.register.services import asset_columns

    assets, (infra, *_) = estate
    asset = assets[0]
    rule = TagRule(name="London", name_key="london", tag_id=infra, query="q=LON")
    db.add(rule)
    db.flush()
    db.add(AssetTag(asset_id=asset.id, tag_id=infra, rule_id=rule.id))
    db.commit()

    def assignment():
        return [tag for tag in asset_columns.assignments(db, [asset.id])[asset.id] if tag["id"] == infra]

    assert assignment() == [dict(id=infra, name="Infra", manual=True, rule=True)]
    assert "Infra · Manual and rule" in admin_client.get("/assets?columns=asset_tag,name,tags").text
    form = dict(kind="asset", ids=[str(asset.id)], tag=str(infra), query="", csrf_token=admin_client.csrf_token)
    path = "/bulk/tags?op=remove"
    preview = admin_client.post(path, data=form)
    assert "1 of 1 selected assets will change" in preview.text
    assert assignment()[0]["manual"]
    form["confirmation"] = _confirmation(preview.text, path)
    assert admin_client.post(path, data=form).status_code == 303
    assert assignment() == [dict(id=infra, name="Infra", manual=False, rule=True)]
    assert "Infra · Rule" in admin_client.get("/assets?columns=asset_tag,name,tags").text
    assert len(admin_client.get("/api/v1/assets?" + query(term("tags", "has_any", infra))).json()["items"]) == 2


def test_bad_groups_cannot_become_defaults_or_alerts(db, admin_client):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Alert rules require Assizio Intelligence")
    from ee.intelligence.reporting.services import email_alerts

    form = dict(key="teams", query="expr=broken", name="Invalid", default="1", csrf_token=admin_client.csrf_token)
    assert admin_client.post("/list-views?action=/teams", data=form).status_code == 400
    with pytest.raises(email_alerts.AlertError):
        email_alerts.parse_filter(db, query(term("name", "matches", "LON-*")))


def test_company_summary_matches_the_register(db, estate, admin_client):
    items, _ = estate
    body = admin_client.get("/api/v1/summary").json()
    assert body["total"] == len(items) - 1
    assert sum(row[-1] for row in body["by_stage"]) == len(items) - 1
    assert sum(row[-1] for row in body["by_category"]) == len(items) - 1
    assert admin_client.get(f"/api/v1/assets/{items[-1].id}").status_code == 404


def test_custom_role_cannot_read_owner_through_the_api(app, db, make_asset):
    from tests.test_custom_roles_pages import _person, _role, _signed_in

    role = _role(db, "Read devices", {"areas": {"assets": "view"}})
    reader = _person(db, role)
    owner = db.query(User).filter_by(email="admin@example.test").one()
    asset = make_asset(owner_id=owner.id)
    client = _signed_in(app, reader)
    for path in ("/api/v1/assets", f"/api/v1/assets/{asset.id}"):
        response = client.get(path)
        assert response.status_code == 200
        assert owner.email not in response.text
        data = response.json()
        assert (data["items"][0] if "items" in data else data)["owner"] is None


def test_bulk_preview_and_export_use_the_same_named_scope(db, estate, admin_client):
    from sqlalchemy import event

    from app.collaboration.routes.service_desk import _export_rows
    from app.collaboration.services import service_desk
    from app.models import Comment, ListView

    assets, (infra, prod, euc, retired) = estate
    user = db.query(User).filter_by(email="admin@example.test").one()
    raw = query(term("tags", "has_any", infra, euc), term("name", "matches", "LON-*"),
                term("tags", "has_none", retired))
    payload = dict(key="assets", name="London", query=raw + "&columns=name,tags,asset_tag",
                   csrf_token=admin_client.csrf_token)
    assert admin_client.post("/list-views?action=/assets", data=payload).status_code == 303
    link = "saved_view=" + str(db.query(ListView.id).filter_by(name="London").scalar())
    assert selection.selected_assets(db, user, [], link, True, lock=False) == assets[:2]
    assert [a.id for a in assets[:2]] == selection.matching_ids(db, user, "asset", link)
    for item in assets:
        db.add(Comment(asset_id=item.id, author_id=user.id, body=item.name))
    db.commit()
    ids = [item.id for item in assets]
    scope = scope_for(user)
    statements = []

    def count(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        picked = service_desk.reload(db, user, "asset", ids)
        header, rows = _export_rows(db, "asset", picked.records, scope)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(rows) == 4 and picked.dropped == 1
    assert all(item.name in row[header.index("Discussion")] for item, row in zip(assets, rows))
    assert sum("FROM comments" in sql for sql in statements) == 1
