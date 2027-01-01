"""2.41.0 fixes: the Suppliers and People lists' search keeps to what each level may see (#250), search and the
palette link people and suppliers to their record pages (#251), and the Microsoft connectors show no Microsoft logo
(#171). Design calls in docs/FIXES-2.41.0-SPEC.md."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring, tostring

from app import constants, models
from app.register.services import search, search_scope
from app.register.services.search_scope import LEVEL_NOTHING, LEVEL_OWN, LEVEL_REGISTER, SearchScope
from tests.html_query import one, text

ROOT = Path(__file__).resolve().parents[1]
APP_JS = (ROOT / "app/static/js/app.js").read_text(encoding="utf-8")
ROLES = ("staff", "viewer", "editor", "admin")


def _client(app, db, role, email=None):
    user = models.User(email=email or f"{role}.fixes241@example.test", display_name=f"{role.title()} Fixes",
                       role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.user = user
    return client


@pytest.fixture()
def records(db):
    supplier = models.Supplier(name="Quillfeather Ltd", country="Wales", contact_name="Zebedee Hiddenname",
                               contact_email="zeb.secret@quill.test")
    person = models.User(email="ottoline.vane@example.test", display_name="Ottoline Vane", role="viewer",
                         is_active=True, department="Finance")
    db.add_all([supplier, person])
    db.commit()
    return {"supplier": supplier, "person": person}


def _rows(page: str) -> list[str]:
    links = document_fromstring(page).xpath("//td//a/@href")
    return [href for href in links if re.fullmatch(r"/(?:suppliers|people)/\d+", href)]


# ------------------------------------------------------------------ #250 the lists' own search
def test_list_search_fields_per_level():
    viewer = SearchScope(LEVEL_REGISTER, 1, "viewer")
    editor = SearchScope(LEVEL_REGISTER, 1, "editor")
    admin = SearchScope(LEVEL_REGISTER, 1, "admin")
    assert viewer.list_search_fields("supplier") == ("name",)
    assert editor.list_search_fields("supplier") == ("name", "contact_name", "contact_email")
    assert admin.list_search_fields("supplier") == ("name", "contact_name", "contact_email")
    for scope in (viewer, editor, admin):
        assert scope.list_search_fields("person") == ("display_name", "email")
    for scope in (SearchScope(LEVEL_OWN, 1, "staff"), search_scope.NOTHING, SearchScope(LEVEL_NOTHING)):
        assert scope.list_search_fields("supplier") == () and scope.list_search_fields("person") == ()


def test_every_list_search_field_is_one_the_level_may_see():
    for role in ("viewer", "editor", "admin"):
        scope = SearchScope(LEVEL_REGISTER, 1, role)
        for kind in search_scope.LIST_SEARCH_FIELDS:
            assert set(scope.list_search_fields(kind)) <= set(scope.fields(kind)), (role, kind)


@pytest.mark.parametrize("needle", ["zebedee", "hiddenname", "zeb.secret", "quill.test"])
def test_a_viewer_cannot_find_a_supplier_by_its_hidden_contact_details(app, db, records, needle):
    viewer = _client(app, db, "viewer")
    page = viewer.get("/suppliers", params={"q": needle})
    assert page.status_code == 200
    assert _rows(page.text) == []


@pytest.mark.parametrize("role", ["editor", "admin"])
@pytest.mark.parametrize("needle", ["zebedee", "zeb.secret"])
def test_editors_and_admins_still_find_a_supplier_by_its_contact_details(app, db, records, role, needle):
    client = _client(app, db, role)
    page = client.get("/suppliers", params={"q": needle}).text
    assert _rows(page) == [f"/suppliers/{records['supplier'].id}"]


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
def test_every_level_finds_a_supplier_by_its_name(app, db, records, role):
    client = _client(app, db, role)
    assert _rows(client.get("/suppliers", params={"q": "quillfeather"}).text) == [
        f"/suppliers/{records['supplier'].id}"]


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
@pytest.mark.parametrize("needle", ["ottoline", "ottoline.vane@example"])
def test_the_people_list_search_matches_name_and_email_for_every_level(app, db, records, role, needle):
    client = _client(app, db, role)
    assert f"/people/{records['person'].id}" in _rows(client.get("/people", params={"q": needle}).text)


def test_the_people_list_search_never_matches_the_department(app, db, records):
    # The department is a People list column, but the list's search box never matched it; it gains no field.
    client = _client(app, db, "admin")
    assert _rows(client.get("/people", params={"q": "finance"}).text) == []


def test_staff_cannot_open_either_list(app, db, records):
    staff = _client(app, db, "staff")
    assert staff.get("/suppliers", params={"q": "zebedee"}).status_code == 403
    assert staff.get("/people", params={"q": "ottoline"}).status_code == 403


def test_the_supplier_delete_refusal_page_keeps_the_scope(app, db, records, make_asset):
    admin = _client(app, db, "admin")
    asset = make_asset(name="Quill printer")
    asset.supplier_id = records["supplier"].id
    db.commit()
    page = admin.get("/suppliers")  # sets the csrf cookie
    action = f"/suppliers/{records['supplier'].id}/delete"
    form = one(document_fromstring(page.text).xpath("//form[@action=$url][@method='post'][not(ancestor::*[contains(@class, 'more-menu')])]", url=action), action)
    token = one(form.xpath(".//input[@type='hidden'][@name='csrf_token']"), "delete token")
    assert token.get("value")
    response = admin.post(action, data={"csrf_token": token.get("value")})
    assert response.status_code == 200 and "still referenced" in response.text


def test_a_scope_with_no_list_fields_finds_nothing_never_everything(db, records):
    from app.register.routes import lookups

    for scope in (search_scope.NOTHING, SearchScope(LEVEL_OWN, 1, "staff")):
        for model, kind, needle in ((models.Supplier, "supplier", "quill"), (models.User, "person", "ottoline")):
            assert db.query(model).filter(lookups._list_search(model, scope, kind, needle)).all() == [], kind
    viewer = SearchScope(LEVEL_REGISTER, 1, "viewer")
    found = db.query(models.Supplier).filter(lookups._list_search(models.Supplier, viewer, "supplier", "quill")).all()
    assert [s.id for s in found] == [records["supplier"].id]


# ------------------------------------------------------------------ #251 record links from search and the palette
def test_record_href_per_level():
    viewer = SearchScope(LEVEL_REGISTER, 1, "viewer")
    assert viewer.record_href("person", 7) == "/people/7"
    assert viewer.record_href("supplier", 3) == "/suppliers/3"
    assert viewer.record_href("location", 3) is None  # locations have no record page
    assert viewer.record_href("licence", 3) is None  # Editors and Admins only
    assert SearchScope(LEVEL_REGISTER, 1, "editor").record_href("licence", 3) == "/licences/3"
    staff = SearchScope(LEVEL_OWN, 1, "staff")
    for kind in search_scope.KINDS:
        assert staff.record_href(kind, 1) is None, kind
        assert search_scope.NOTHING.record_href(kind, 1) is None, kind
    with pytest.raises(search_scope.UnknownKind):
        viewer.record_href("widget", 1)


def test_a_row_with_no_page_its_reader_may_open_is_left_out():
    staff = SearchScope(LEVEL_OWN, 1, "staff")
    assert search._hit("person", staff, (7, "Ottoline Vane", "ottoline.vane@example.test")) is None
    assert search._hit("supplier", search_scope.NOTHING, (3, "Quillfeather Ltd", "Wales")) is None
    viewer = SearchScope(LEVEL_REGISTER, 1, "viewer")
    assert search._hit("person", viewer, (7, "Ottoline Vane", "ottoline.vane@example.test")).href == "/people/7"


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
def test_search_links_people_and_suppliers_to_pages_the_role_can_open(app, db, records, role):
    client = _client(app, db, role)
    payload = client.get("/search/all", params={"q": "ottoline"}).json()
    people = next(g for g in payload["groups"] if g["kind"] == "person")["results"]
    assert people[0]["href"] == f"/people/{records['person'].id}"
    payload = client.get("/search/all", params={"q": "quillfeather"}).json()
    suppliers = next(g for g in payload["groups"] if g["kind"] == "supplier")["results"]
    assert suppliers[0]["href"] == f"/suppliers/{records['supplier'].id}"
    for href in (people[0]["href"], suppliers[0]["href"]):
        assert client.get(href).status_code == 200, (role, href)
    page = client.get("/search", params={"q": "ottoline"}).text
    links = document_fromstring(page).xpath("//a[@href=$url]", url=people[0]["href"])
    assert any(text(link) == "Ottoline Vane" for link in links)


def test_staff_search_offers_no_person_or_supplier(app, db, records):
    staff = _client(app, db, "staff")
    payload = staff.get("/search/all", params={"q": "ottoline"}).json()
    assert all(g["kind"] not in ("person", "supplier") for g in payload.get("groups", []))
    assert staff.get(f"/people/{records['person'].id}").status_code == 403
    assert staff.get(f"/suppliers/{records['supplier'].id}").status_code == 403


@pytest.mark.parametrize("role", ROLES)
def test_every_record_link_search_hands_out_opens_for_its_reader(app, db, records, make_asset, make_contract, role):
    client = _client(app, db, role)
    laptop = make_asset(name="Ottoline laptop")
    laptop.assigned_user_id = client.user.id  # so Staff find it on My items
    make_contract(name="Ottoline support")
    db.add_all([models.Team(name="Ottoline team", name_key="ottoline team"),
                models.Location(name="Ottoline house", kind="office")])
    db.commit()
    results = search.run(db, search_scope.scope_for(client.user), "ottoline")
    hrefs = [hit.href for group in results.groups for hit in group.hits]
    assert hrefs, role
    for href in hrefs:
        assert client.get(href).status_code == 200, (role, href)


def test_the_palette_follows_only_record_links_search_hands_out():
    # Both branches of the palette guard must accept only destinations supplied by Search.
    guard = re.search(r"function allowedLink\(href\) \{(.*?)\n    \}", APP_JS, re.S)
    assert guard
    body = re.sub(r"^\s*//[^\n]*", "", guard.group(1), flags=re.M)
    match = re.fullmatch(
        r'\s*if \(typeof href === "string" && /(.+?)/\.test\(href\)\) \{ return true; \}'
        r'\s*return typeof href === "string" && /(.+?)/\.test\(href\);\s*', body)
    assert match
    software, pattern = (re.compile(expr.replace("\\/", "/")) for expr in match.groups())
    product = "/software/" + "a1" * 32
    for destination in (product + "?company_id=1", product + "?company_id=23&delivery=saas"):
        assert software.match(destination), destination
    for invalid in (product, product + "?company_id=0", product + "?company_id=1&delivery=other",
                    product + "/edit?company_id=1", "/software/short?company_id=1"):
        assert not software.match(invalid) and not pattern.match(invalid), invalid
    for good in ("/people/12", "/suppliers/3", "/assets/9", "/locations?q=x", "/search?q=x&type=person"):
        assert pattern.match(good), good
    for bad in ("/people?q=x", "/suppliers?q=Acme", "/people/12/edit", "/suppliers/3?x=1", "/people/",
                "//evil.test/people/1", "/people/1#x", "javascript:alert(1)"):
        assert not pattern.match(bad) and not software.match(bad), bad


# ------------------------------------------------------------------ #171 no Microsoft logos
def test_no_microsoft_logo_ships_or_shows(admin_client):
    from app.connectors.routes import integrations

    assert set(integrations.MICROSOFT_KINDS) == {"defender", "intune", "configmgr", "azure"}
    for kind in integrations.MICROSOFT_KINDS:
        assert not [p for part in ("app", "ee") for p in (ROOT / part).rglob(f"static/**/{kind}.svg")], kind
        assert kind not in integrations.CONNECTOR_LOGOS, kind
        assert integrations.CONNECTOR_ICONS[kind], kind
    sprite = (ROOT / "app/static/icons/sprite.svg").read_text(encoding="utf-8")
    for icon in integrations.CONNECTOR_ICONS.values():
        assert f'id="i-{icon}"' in sprite, icon
    from app.connectors.registry import available_kinds

    installed = {k for k, ok in available_kinds().items() if ok}
    page = admin_client.get("/integrations").text
    rows = [node for node in document_fromstring(page).xpath("//tr | //li")
            if ("connection" if node.tag == "tr" else "conn-offer__item") in node.classes]
    assert len(rows) == len(installed)
    ms_names = {"defender": "Defender", "intune": "Intune", "configmgr": "Configuration Manager", "azure": "Azure"}
    for kind, name in ms_names.items():
        if kind not in installed:
            continue
        row = one([r for r in rows if any(name in text(h) for h in r.xpath(".//h3 | .//a[contains(@class, 'connection__name')]"))], name)
        assert not row.xpath(".//img") and "/brands/" not in tostring(row, encoding="unicode", with_tail=False), name
    assert "/brands/" not in page  # #1001: no vendor logo ships without written permission


def test_no_vendor_artwork_ships():
    # #1001 and DDR-001: none of the three owners has given permission.
    for kind in ("tenable", "vcenter", "snow"):
        assert not [p for part in ("app", "ee") for p in (ROOT / part).rglob(f"{kind}.svg")], kind


def test_microsoft_kinds_never_get_a_logo_even_if_a_file_comes_back(tmp_path):
    from app.connectors import display
    from app.connectors.routes import integrations

    for name in ("CONNECTOR_TILES", "MICROSOFT_KINDS", "CONNECTOR_ICONS", "CONNECTOR_LOGOS"):
        assert getattr(integrations, name) is getattr(display, name), name
    # Run the same discovery code against real directory entries.
    microsoft = {"defender", "intune", "configmgr", "azure"}
    (tmp_path / "brands").mkdir()
    other = "tenable"
    for kind in microsoft | {other}:
        (tmp_path / "brands" / f"{kind}.svg").touch()
    assert set(display.MICROSOFT_KINDS) == microsoft
    assert microsoft <= set(display.CONNECTOR_TILES) == set(constants.SYNC_CONNECTOR_KINDS)
    # Tenable is present. Snow and vCenter are absent. All four Microsoft files must be ignored.
    assert display._marks((("paid", tmp_path),)) == {other: f"/static/paid/brands/{other}.svg"}
