"""Register portfolio, access, counts, form destinations and wording for Wave 1A.

Core's tests. Those that need ee/ are in ee/tests/test_register_pass2.py.
"""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from lxml.html import document_fromstring

from app.models import Asset, BusinessApplication, Contract, ContractAsset, PublisherLink, Supplier, User, today_utc
from app.register.services import software_query, supplier_policy
from app.register.services.search_scope import SearchScope
from tests.html_query import one, text  # noqa: F401
from tests.test_custom_role_routes import _person  # noqa: F401
from tests.test_list_filters import params, term  # noqa: F401
from tests.test_saas_database import seed_saas  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401
from tests.test_supplier_policy import mapped  # noqa: F401
from tests.test_supplier_roles import _csv_rows, _names, _rows_by_name, _seed_multi_role  # noqa: F401


@pytest.fixture
def admin(db):
    return db.query(User).filter_by(email="admin@example.test").one()


def test_roles_follow_only_the_selected_publishers(db, admin_client):
    seed = _seed_multi_role(db)
    # Two publishers share one supplier. Only the second supplies the other roles.
    db.query(PublisherLink).filter_by(supplier_id=seed["quayside"].id, role="publisher").one().supplier_id = seed["omni"].id
    db.commit()
    profile = supplier_policy.directory(db, seed["scope"])[f"s-{seed['omni'].id}"]
    assert len(profile.publishers) == 2
    device, = next(p.devices for p in profile.products if "Omni Desk" in p.title)
    expr = params(term("asset_tag", "eq", db.get(Asset, device).asset_tag))["expr"]
    base = {"columns": "name,role", "role": ["publisher", "operator"]}
    for mode in ("any", "all"):
        filters = dict(base, role_match=mode)
        before = _rows_by_name(admin_client.get("/suppliers", params=filters).text)
        assert "Service operator" in before["Omni Corp"]["Role"]
        filtered = dict(filters, expr=expr)
        html = admin_client.get("/suppliers", params=filtered)
        assert html.status_code == 200
        names = _names(html.text)
        assert ("Omni Corp" in names) == (mode == "any")
        if mode == "any":
            assert "Service operator" not in _rows_by_name(html.text)["Omni Corp"]["Role"]
        for projection in ({}, {"projection": "visible", "columns": "name,role"}):
            query = {"expr": expr, "role": base["role"], "role_match": mode, **projection}
            _, rows = _csv_rows(admin_client.get("/suppliers.csv", params=query))
            assert [row["Name"] for row in rows] == names
            assert all("Service operator" not in row["Role"] for row in rows)
    assert not _names(admin_client.get("/suppliers", params={"expr": expr, "role": "reseller"}).text)


def test_person_preview_all_pages_and_csv(db, admin_client, admin, make_asset):
    assets = [Asset(name=f"Related {i}", category="hardware", asset_tag=f"REG-{i:03d}",
                    owner_id=admin.id if i % 3 else None, assigned_user_id=admin.id if i % 3 != 1 else None)
              for i in range(52)]
    db.add_all(assets)
    db.commit()
    make_asset(assigned_user_id=admin.id, merged_into_asset_id=assets[0].id)
    make_asset()
    page = document_fromstring(admin_client.get(f"/people/{admin.id}").text)
    assert "52" in text(one(page.xpath("//*[@id='person-assets-heading']"), "related count"))
    section = page.xpath("//section[@aria-labelledby='person-assets-heading']")[0]
    assert len(section.xpath(".//tbody/tr")) == 25
    href, = section.xpath(".//a[contains(.,'See all')]/@href")
    owner = f"/assets?owner={admin.id}"
    owned = one(page.xpath("//a[@href=$href]", href=owner), "ownership statistic")
    assert int(text(owned)) == sum(a.owner_id == admin.id for a in assets)
    def listed(url):
        doc = document_fromstring(admin_client.get(url).text)
        return doc.xpath("//td[contains(@class,'c-name')]/a/@href")
    ids = listed(href) + listed(href + "&page=2")
    assert sorted(ids) == sorted(f"/assets/{a.id}" for a in assets)
    assert set(listed(owner)) == {f"/assets/{a.id}" for a in assets if a.owner_id}
    csv = admin_client.get("/export/assets.csv?" + urlsplit(href).query)
    assert csv.status_code == 200 and all(a.asset_tag in csv.text for a in assets)
    assert len(csv.text.splitlines()) == 53


def test_asset_links_follow_area_grant(app, db, make_asset):
    for user, permitted in [(_user(db, "staff"), False),
                            (_person(db, {"areas": {"people": "view"}}), False),
                            (_person(db, {"areas": {"people": "view", "assets": "view"}}, "both@example.test"), True)]:
        asset = make_asset(owner_id=user.id)
        client = _client(app, user)
        page = client.get("/my-assets")
        assert asset.asset_tag in page.text
        assert (f'href="/assets/{asset.id}"' in page.text) == permitted
        assert client.get(f"/assets/{asset.id}").status_code == (200 if permitted else 403)
        if user.role != "staff":
            for path in ("/people", f"/people/{user.id}"):
                page = client.get(path)
                assert page.status_code == 200
                if path == "/people":
                    assert ("Assets owned" in page.text) == permitted
                else:
                    assert "Assets owned" in page.text
                assert (f'href="/assets?owner={user.id}"' in page.text) == permitted


def test_supplier_read_links(app, db, make_asset):
    supplier = Supplier(name="Record supplier")
    db.add(supplier)
    db.flush()
    business = BusinessApplication(name="Record app", supplier_id=supplier.id)
    db.add(business)
    asset = make_asset(supplier_id=supplier.id)
    for user in (_user(db, "viewer"), _user(db, "editor"), _person(db, {"areas": {"assets": "view"}})):
        client = _client(app, user)
        for path in (f"/assets/{asset.id}", f"/business-apps/{business.id}"):
            page = client.get(path)
            assert page.status_code == 200 and supplier.name in page.text
            assert (f'href="/suppliers/{supplier.id}"' in page.text) == (user.role != "custom")
            assert f"/suppliers/{supplier.id}/edit" not in page.text


def test_my_items_message_scope(db, admin_client, admin, make_asset):
    later = today_utc() + timedelta(days=180)
    make_asset(name="Quiet laptop", owner_id=admin.id, next_review=later)
    clear = "Nothing needs you now"
    assert clear in admin_client.get("/my-assets").text
    make_asset(name="Due laptop", owner_id=admin.id)
    db.add_all([Asset(name="Spare", category="hardware", asset_tag=f"QUIET-{n}", owner_id=admin.id,
                      next_review=later) for n in range(50)])
    db.commit()
    for suffix in ("?q=Quiet", "?page=2"):
        page = admin_client.get("/my-assets" + suffix)
        assert clear not in page.text and "No items on this page" in page.text
    miss = admin_client.get("/my-assets?q=missing")
    assert clear not in miss.text and "No items on this page" not in miss.text


def test_software_decision_and_app_returns(db, admin_client, admin):
    _, scope, _ = mapped(db, names=("Writer",))
    item, = software_query.products(db, scope)
    path = f"/software/{item.key}"
    csrf = {"csrf_token": admin_client.csrf_token}
    for context in ("partner", "internal"):
        values = dict(company_id=str(scope.company), context=context, delivery="installed")
        page = document_fromstring(admin_client.get(path, params=values if context == "partner" else {}).text)
        action, = page.xpath("//section[@id='decision']//form/@action")
        invalid = admin_client.post(action, data=csrf)
        assert invalid.status_code == 422 and f"context={context}" in invalid.text
        success = admin_client.post(action, data=dict(csrf, decision="approved"))
        assert success.status_code == 303
        target = urlsplit(success.headers["location"])
        assert target.path == path and target.fragment == "decision"
        assert parse_qs(target.query) == {k: [v] for k, v in values.items()}
        assert admin_client.get(success.headers["location"]).status_code == 200
    assert admin_client.post(path + "/decision?context=unknown", data=dict(csrf, decision="denied")).status_code == 400
    values["context"] = "partner"
    business = BusinessApplication(name="Existing", owner_id=admin.id)
    db.add(business)
    db.commit()
    for operation in ("link", "unlink", "create"):
        page = document_fromstring(admin_client.get(path, params=values).text)
        form = one(page.xpath("//form[.//input[@name='action' and @value=$v]]", v=operation), "app form")
        payload = {el.get("name"): el.get("value") for el in form.xpath(".//input[@type='hidden']")}
        assert all(payload[k] == v for k, v in values.items())
        payload.update(owner_id=admin.id, name="Created", application_id=business.id)
        failure = admin_client.post(form.get("action"), data=payload)
        assert failure.status_code == 400 and "Confirm the relationship" in failure.text
        assert 'name="context" value="partner"' in failure.text
        result = admin_client.post(form.get("action"), data=dict(payload, confirm="yes"))
        assert result.status_code == 303
        target = urlsplit(result.headers["location"])
        assert target.fragment == "applications" and target.path == path
        assert parse_qs(target.query) == {k: [v] for k, v in values.items()}


def test_contract_delete_and_expiry(db, admin_client, make_asset, make_contract):
    asset = make_asset()
    contract = make_contract(end_date=today_utc())
    open_contract = make_contract(name="Ongoing", end_date=None)
    for row in (contract, open_contract):
        db.add(ContractAsset(contract_id=row.id, asset_id=asset.id))
    db.commit()
    doc = document_fromstring(admin_client.get(f"/assets/{asset.id}?tab=contracts").text)
    table = one(doc.xpath("//table[.//th[.='Expiry status']]"), "contracts")
    assert [text(cell) for cell in table.xpath(".//th")][-2:] == ["End date", "Expiry status"]
    assert [text(cell) for cell in table.xpath(".//tbody/tr/td[last()]")] == ["Expires today", "Not set"]
    path = f"/contracts/{contract.id}"
    page = admin_client.get(path)
    assert page.text.count("The assets stay in the register.") == 2
    assert admin_client.post(path + "/delete", data={"csrf_token": admin_client.csrf_token}).status_code == 303
    assert db.query(Contract).filter_by(id=contract.id).count() == 0
    assert db.query(ContractAsset).filter_by(asset_id=asset.id).one().contract_id == open_contract.id
    db.refresh(asset)


def test_saas_application_keeps_delivery_and_use(db, admin_client, admin, make_asset):
    seed = seed_saas(db, make_asset)
    path = f"/software/{seed.east.product}"
    data = dict(company_id=seed.scope.company, context="customer", delivery="saas",
                action="create", name="Studio", owner_id=admin.id, csrf_token=admin_client.csrf_token)
    failed = admin_client.post(path + "/applications", data=data)
    assert failed.status_code == 400 and 'name="context" value="customer"' in failed.text
    result = admin_client.post(path + "/applications", data=dict(data, confirm="yes"))
    assert result.status_code == 303
    target = result.headers["location"]
    assert parse_qs(urlsplit(target).query) == {"company_id": [str(seed.scope.company)],
                                              "context": ["customer"], "delivery": ["saas"]}
    assert "Unlink" in admin_client.get(target).text


@pytest.mark.parametrize("area", ["people", "suppliers"])
def test_edit_destinations(app, db, admin_client, area, monkeypatch):
    if area == "people":
        entity = _user(db, "viewer")
        data = {"display_name": "Changed", "email": entity.email}
        new = {"display_name": "Created", "email": "created@example.test"}
    else:
        entity = Supplier(name="Original")
        db.add(entity)
        db.commit()
        data, new = {"name": "Changed"}, {"name": "Created"}
    root = "/" + area
    record = f"{root}/{entity.id}"
    edit = record + "/edit"
    csrf = {"csrf_token": admin_client.csrf_token}

    def form(response, expected):
        assert response.status_code == 200
        doc = document_fromstring(response.text)
        sheet = one(doc.xpath("//form[contains(@class,'form-sheet')]"), "edit form")
        assert sheet.xpath(".//a[normalize-space(.)='Cancel']/@href") == [expected]
        return sheet.get("action")

    detail = document_fromstring(admin_client.get(record).text)
    entry, = set(detail.xpath("//a[starts-with(@href,$url)]/@href", url=edit))
    assert entry != edit
    assert f'href="{edit}"' in admin_client.get(root).text
    for path, destination in ((entry, record), (edit, root), (edit + "?return_to=https://example.test", root),
                              (edit + "?return_to=record&return_to=record", root)):
        action = form(admin_client.get(path), destination)
        retry = form(admin_client.post(action, data=csrf), destination)
        assert retry == action
        success = admin_client.post(retry, data={**csrf, **data})
        assert success.status_code == 303 and success.headers["location"] == destination
    create = form(admin_client.get(root + "/new?return_to=record"), root)
    result = admin_client.post(create, data={**csrf, **new})
    assert result.status_code == 303 and result.headers["location"] == root
    # Model loss of the record destination while the list stays permitted.
    monkeypatch.setattr(SearchScope, "record_href", lambda *args: None)
    assert form(admin_client.get(entry), root) == edit
    assert admin_client.post(entry, data={**csrf, **data}).headers["location"] == root
