"""The supplier directory projects only visible observations onto shared organisations.

Core's tests. Those that need ee/ are in ee/tests/test_supplier_directory.py.
"""

import pytest
from fastapi import HTTPException
from lxml.html import document_fromstring

from app.connectors.reconcile import execute_sync
from app.connectors.services import software_catalogue as catalogue
from app.models import AccessLimit, AssetTag, Supplier, Tag
from app.platform.services import access
from app.register.services import supplier_directory
from tests.helpers_collector_foundation import _company, _connection, _device  # noqa: F401
from tests.html_query import one, text  # noqa: F401
from tests.replay import PushConnector  # noqa: F401
from tests.test_custom_role_routes import _person  # noqa: F401
from tests.test_side_panels_pages import _client, _main, _user  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401


def _profile(client, name):
    page = client.get("/suppliers", params={"tab": "discovered", "q": name})
    assert page.status_code == 200
    table = one([t for t in document_fromstring(page.text).xpath("//main//table")
                 if "supplier-portfolio" in t.classes], name)
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert headings.count("Name") == 1
    first = one(table.xpath("./tbody/tr[1]"), name)
    cells = dict(zip(headings, first.xpath("./td[not(contains(@class, 'card-chip') or contains(@class, 'card-summary'))]"), strict=True))
    url = one(cells["Name"].xpath(".//a[@href]"), name).get("href")
    assert url.startswith("/suppliers/"), name
    response = client.get(url)
    assert response.status_code == 200
    return url, _main(response.text)


def test_company_selection_and_invalid_requests(app, db, admin_client, make_asset):
    first = _connection(db, "defender")
    second = _connection(db, "defender", company=_company(db, "Another company"))
    feed(db, first, [product(publisher="Home publisher")])
    feed(db, second, [product(publisher="Other publisher", device="other")], device="other", serial="S2")
    shared = Supplier(name="Shared supplier")
    db.add(shared)
    db.commit()
    make_asset(supplier_id=shared.id, company_id=second.company_id)
    viewer = _client(app, _user(db, "viewer"))
    assert viewer.get(f"/suppliers?company_id={second.company_id}").status_code == 403
    assert viewer.get(f"/suppliers/{shared.id}?company_id={second.company_id}").status_code == 403
    assert "Other publisher" not in _main(viewer.get("/suppliers").text)
    profile = document_fromstring(viewer.get(f"/suppliers/{shared.id}").text)
    term = one([dt for dt in profile.xpath("//main//dl//dt") if text(dt) == "Assets"], "assets term")
    assert text(one(term.xpath("following-sibling::*[1][self::dd]"), "asset count")) == "0"
    switched = _main(admin_client.get(f"/suppliers?company_id={second.company_id}").text)
    assert "Other publisher" in switched and "Home publisher" not in switched
    assert "Shared supplier" in switched
    for invalid in ("context=unlisted", "company_id=0", "delivery=unknown", "tab=unknown"):
        assert viewer.get(f"/suppliers?{invalid}").status_code == 400


def test_tagged_reader_sees_only_visible_devices_and_publishers(app, db, admin_client):
    connection = _connection(db, "defender")
    feed(db, connection, [product(publisher="Local publisher"), product(publisher="Unmatched name", device="absent")])
    feed(db, connection, [product(publisher="Hidden publisher", device="second"),
                          product(publisher="Local publisher", device="second")], device="second", serial="S2")
    editor = _user(db, "editor")
    tag = Tag(name="Visible", name_key="visible")
    db.add(tag)
    db.flush()
    asset = next(item.asset_id for item in catalogue.evidence(db, grant(connection)) if item.observation.device == "pc")
    db.add_all([AssetTag(asset_id=asset, tag_id=tag.id), AccessLimit(user_id=editor.id, tag_id=tag.id)])
    db.commit()
    client = _client(app, editor)
    _, local = _profile(client, "Local publisher")
    assert "Affected devices (1)" in local
    assert document_fromstring(local).xpath("//*[@id='devices']//td//a[@href=$url]", url=f"/assets/{asset}")
    assert "Manage publisher links" not in local
    assert "No suppliers match" in client.get("/suppliers?tab=discovered&q=Hidden").text
    hidden, _ = _profile(admin_client, "Hidden publisher")
    assert client.get(hidden).status_code == 404
    assert client.post("/suppliers/publishers/link", data={"csrf_token": client.csrf_token}).status_code == 403
    assert "Unmatched name" not in _main(admin_client.get("/suppliers?tab=discovered").text)


def test_supplier_only_role_keeps_shared_records_without_inventory(app, db):
    connection = _connection(db, "defender")
    feed(db, connection, [product(publisher="Inventory only")])
    supplier = Supplier(name="Standalone")
    db.add(supplier)
    db.commit()
    person = _person(db, {"areas": {"suppliers": "edit"}})
    client = _client(app, person)
    page = _main(client.get("/suppliers").text)
    assert "Standalone" in page and "Inventory only" not in page
    assert "View impact" not in _main(client.get(f"/suppliers/{supplier.id}").text)
    assert client.post("/suppliers/publishers/link", data={"csrf_token": client.csrf_token}).status_code == 403


def test_web_scope_requires_installed_access_and_preserves_an_empty_set(db):
    person = _user(db, "editor")
    with pytest.raises(HTTPException):
        supplier_directory.scope_for_user(db, person, person.company_id)
    access.install(db, person)
    db.info[access.INFO_KEY] = frozenset()
    scope = supplier_directory.scope_for_user(db, person, person.company_id)
    assert not scope.allowed() and not scope.review and not scope.unrestricted


def test_suppliers_list_is_cards_and_chip_only_when_review_needs_attention(db, admin_client):
    db.add_all([Supplier(name="Cards approved", review_outcome="approved", criticality=3),
                Supplier(name="Cards rejected", review_outcome="rejected")])
    db.commit()
    doc = document_fromstring(admin_client.get("/suppliers").text)
    table = one(doc.xpath("//table[contains(@class,'is-cards')]"), "suppliers table")
    rows = {text(tr.xpath("./td[@data-card='title']")[0]): tr for tr in table.xpath("./tbody/tr[td]")}
    assert len(table.xpath("./tbody/tr[td]")) == len(table.xpath("./tbody/tr/td[@data-card='title']"))
    approved, rejected = rows["Cards approved"], rows["Cards rejected"]
    assert "Criticality High" in text(approved.xpath("./td[contains(@class,'card-summary')]")[0])
    assert text(approved.xpath("./td[contains(@class,'card-chip')]")[0]) == ""
    assert text(rejected.xpath("./td[contains(@class,'card-chip')]")[0]) != ""


def test_affected_devices_show_a_page_at_a_time_and_count_them_all(db, admin_client, monkeypatch):
    connection = _connection(db, "defender")
    names = [f"pc{n}" for n in range(5)]
    push = PushConnector(connection.kind, [
        _device(n, source=connection.kind, external_id=name, serial_number=f"S-{name}", hostname=name, mac_addresses=[],
                is_virtual=False) for n, name in enumerate(names)],
        [product(publisher="Example Media", device=name) for name in names], True)
    push.inventory_complete = True
    assert execute_sync(db, connection, push, "fixture").status == "ok"
    monkeypatch.setattr(supplier_directory, "DEVICE_PAGE", 2)
    url, page = _profile(admin_client, "Example Media")

    def read(html):
        section = one(document_fromstring(html).xpath("//section[@id='devices']"), "devices")
        assert "Affected devices (5)" in text(section.find("h2"))
        links = {a.text: a.get("href") for a in section.xpath("./div[@class='pager']/a")}
        return [a.text for a in section.xpath(".//tbody//td[1]/a")], links

    seen, links = read(page)
    assert len(seen) == 2 and set(links) == {"Next"}
    while "Next" in links:
        assert links["Next"].endswith("#devices")
        tags, links = read(admin_client.get(links["Next"]).text)
        seen += tags
    assert len(seen) == 5 and seen == sorted(set(seen))
    assert read(admin_client.get(url + "&page=99").text)[0] == seen[4:]
