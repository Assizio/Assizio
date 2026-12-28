"""The asset type pages (2.40.0, docs/SIDE-PANELS-SPEC.md, design calls 16 to 22): the row tile on the asset list, the
type strip above it, the icon choice on the two category forms, and the help text that describes them."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Category, User
from app.register.services import categories, category_icons
from tests.html_query import one, text

_n = [0]


def _user(db, role):
    _n[0] += 1
    user = User(email=f"types-{role}-{_n[0]}@example.test", display_name=f"Types {role} {_n[0]}", role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def _icon(container) -> str:
    use = one(container.xpath(".//svg/use"), "icon sprite")
    match = re.fullmatch(r"/static/icons/sprite\.svg#(i-[a-z-]+)", use.get("href", ""))
    assert match, use.get("href")
    return match.group(1)


def _row_icon(page, name):
    table = one(document_fromstring(page).find_class("list--assets"), "assets table")
    link = one([a for a in table.xpath("./tbody/tr/td/a[@href]")
                if "c-name" in a.getparent().classes and text(a) == name], name)
    assert re.fullmatch(r"/assets/\d+", link.get("href"))
    return _icon(one(link.getparent().find_class("type-tile"), "asset tile"))


def _strip(page: str) -> list[tuple[str, bool, str]]:
    doc = document_fromstring(page)
    strip = one(doc.find_class("type-strip"), "asset types")
    links = doc.xpath("//*[@data-strip-key]")
    assert links == strip.xpath(".//a[@data-strip-key and @href]")
    return [(a.get("data-strip-key"), a.get("aria-current") == "true", a.get("href")) for a in links]


def _icon_group(doc):
    group = one(doc.xpath("//fieldset[@id='icon']"), "icon fieldset")
    assert "icon-choice" in group.classes
    return group


def _choices(page: str) -> list[tuple[str, bool, str]]:
    doc = document_fromstring(page)
    group = _icon_group(doc)
    choices = []
    for radio in doc.xpath("//input[@name='icon']"):
        assert radio.get("type") == "radio" and radio.get("value")
        label = one(radio.xpath("ancestor::label"), "radio label")
        assert group in label.iterancestors() and text(label)
        assert label.xpath(".//input") == [radio]
        choices.append((radio.get("value"), "checked" in radio.attrib, _icon(label)))
    return choices


def _assert_icon_error(page):
    doc = document_fromstring(page)
    group = _icon_group(doc)
    assert group.get("aria-invalid") == "true" and group.get("aria-describedby") == "err-icon"
    error = one(group.xpath(".//p[@id='err-icon']"), "inline icon error")
    assert "field-error" in error.classes and text(error) == "Choose an icon from the list."
    assert doc.xpath("//*[@role='alert']//a[@href='#icon']")


def test_each_row_shows_the_icon_of_its_subtype_or_its_category(admin_client, db, make_asset):
    make_asset(name="Laptop A", category="hardware", subtype="Laptop")
    make_asset(name="Mouse B", category="hardware", subtype="Peripheral")
    make_asset(name="Policy C", category="record")
    lab = categories.add(db, "Lab kit", "LAB", "", [], "admin@example.test")
    db.commit()
    make_asset(name="Kit D", category=lab.key)
    page = admin_client.get("/assets").text
    assert _row_icon(page, "Laptop A") == "i-laptop"
    assert _row_icon(page, "Mouse B") == "i-chip"
    assert _row_icon(page, "Policy C") == "i-file"
    assert _row_icon(page, "Kit D") == "i-tag"
    response = admin_client.post(f"/admin/categories/{lab.key}/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "Lab kit", "tag_prefix": "LAB", "subtypes": "",
        "icon": "server"})
    assert response.status_code == 303
    assert _row_icon(admin_client.get("/assets").text, "Kit D") == "i-server"


def test_the_tile_is_hidden_from_assistive_tech_and_follows_the_name_and_the_host(admin_client, make_asset):
    asset = make_asset(name="Laptop Host", category="hardware", subtype="Laptop", hostname="lap-host-01")
    # The exact child order, classes, sprite and hidden tile are the contract in this test.
    page = admin_client.get("/assets").text
    assert _row_icon(page, "Laptop Host") == "i-laptop"
    assert re.search(rf'<td class="c-name c-title"><a href="/assets/{asset.id}">Laptop Host</a>'
                     r'<small class="cell-sub">Hardware · Laptop · <span class="mono">lap-host-01</span></small>'
                     r'<span class="type-tile" aria-hidden="true"><svg class="i"><use '
                     r'href="/static/icons/sprite\.svg#i-laptop"></use></svg></span></td>', page)


def test_the_type_strip_shows_for_admin_editor_and_viewer_and_each_pick_is_marked(app, db, make_asset, admin_client):
    make_asset(name="Laptop A", category="hardware", subtype="Laptop")
    make_asset(name="Policy", category="record")
    clients = {"admin": admin_client, "editor": _client(app, _user(db, "editor")),
               "viewer": _client(app, _user(db, "viewer"))}
    for role, client in clients.items():
        strip = _strip(client.get("/assets").text)
        assert strip and strip[0][0] == "" and strip[0][1], role
        assert [key for key, current, _ in strip if current] == [""], role
        keys = [key for key, _, _ in strip]
        assert "hardware" in keys and "record" in keys, (role, keys)
        href = next(h for key, _, h in strip if key == "hardware")
        picked = _strip(client.get(href).text)
        assert [key for key, current, _ in picked if current] == ["hardware"], role


def test_the_type_strip_is_left_out_when_the_register_is_empty(admin_client):
    page = admin_client.get("/assets").text
    assert "No assets yet" in page
    assert not document_fromstring(page).find_class("type-strip")


def test_the_edit_form_offers_every_icon_and_checks_the_current_one(admin_client):
    page = admin_client.get("/admin/categories/hardware/edit").text
    choices = _choices(page)
    assert len(choices) == len(category_icons.ICONS)
    assert {(key, symbol) for key, _, symbol in choices} == {(k, v[1]) for k, v in category_icons.ICONS.items()}
    assert [key for key, checked, _ in choices if checked] == ["chip"]


def test_the_add_form_offers_every_icon_with_the_tag_checked(admin_client):
    page = admin_client.get("/admin/categories").text
    choices = _choices(page)
    assert len(choices) == len(category_icons.ICONS)
    assert {(key, symbol) for key, _, symbol in choices} == {(k, v[1]) for k, v in category_icons.ICONS.items()}
    assert [key for key, checked, _ in choices if checked] == ["tag"]


def test_an_icon_outside_the_list_is_refused_next_to_its_field_on_the_edit_form(admin_client, db):
    response = admin_client.post("/admin/categories/hardware/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "Hardware", "tag_prefix": "HW", "subtypes": "Laptop",
        "icon": "https://example.test/x.svg"})
    assert response.status_code == 200
    page = response.text
    assert "Choose an icon from the list." in page
    _assert_icon_error(page)


def test_an_icon_outside_the_list_is_refused_next_to_its_field_on_the_add_form(admin_client, db):
    response = admin_client.post("/admin/categories", data={
        "csrf_token": admin_client.csrf_token, "label": "Robots", "tag_prefix": "ROB", "icon": "../robot"})
    assert response.status_code == 200
    page = response.text
    _assert_icon_error(page)
    db.expire_all()
    assert db.get(Category, "robots") is None


def test_the_help_pages_describe_the_icons_and_the_type_strip(admin_client):
    categories_help = admin_client.get("/help/categories").text
    assert "shown beside each asset's name on the asset list" in categories_help
    assert "Hardware's Laptop, Desktop, Server, Network device, Mobile device and Tablet subtypes" in categories_help
    started = admin_client.get("/help/getting-started").text
    assert "Above the asset list, a type strip shows All and each category with a count" in started
