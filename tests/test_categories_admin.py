"""Task C2 (phase 2 step C): the admin Categories page.

The assertions go through the real routes, because the page is what the admin touches:
who may reach it, what the table shows, and what each button leaves behind (a new
custom category with its own prefix and hidden fields, a relabelled and re-prefixed
built-in, hidden categories, audit rows). app/register/services/categories.py itself is covered by
tests/test_categories_foundation.py; here it is only used to read state back.
"""
from __future__ import annotations

import re

import pytest
from lxml.html import HtmlElement, document_fromstring

from app import constants
from app.models import Asset, AuditEvent, User
from app.register.services import categories as cats
from tests.html_query import legends, one, text

PAGE = "/admin/categories"
BUILTINS = list(constants.CATEGORIES)  # the eleven seed keys, in rank order
ACTOR = "admin@example.test"

ADD = {"label": "Lab equipment", "tag_prefix": "LAB", "key": "",
       "subtypes": "Oscilloscope\nAnalyser", "hidden_fields": ["serial_number", "warranty_end"]}


def _post(client, path: str, data: dict | None = None, token: str | None = None):
    """POST with a CSRF token (the signed-in client's by default)."""
    payload = dict(data or {})
    payload["csrf_token"] = token if token is not None else client.csrf_token
    return client.post(path, data=payload)


def _other_role(db, client, role: str) -> str:
    """A user in `role`, signed in on `client`; returns their CSRF token."""
    user = User(email=f"{role}@example.test", display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return client.post(f"/test/sign-in/{user.id}").json()["csrf"]


def _rows(html: str) -> list[tuple[str, dict[str, HtmlElement]]]:
    doc = document_fromstring(html)
    table = one([t for t in doc.iter("table") if "Category" in [text(h) for h in t.xpath("./thead/tr/th")]],
                "category table")
    headings = [text(h) for h in table.xpath("./thead/tr/th")]
    assert len(headings) == len(set(headings)), headings
    rows = []
    body = one(table.xpath("./tbody"), "table body")
    for row in body.findall("tr"):
        cells = dict(zip(headings, row.findall("td"), strict=True))
        link = one(cells["Category"].xpath(".//a"), "category edit link")
        assert [a for a in row.iter("a") if a.get("href", "").endswith("/edit")] == [link]
        match = re.fullmatch(r"/admin/categories/([a-z0-9_]+)/edit", link.get("href", ""))
        assert match, link.get("href")
        rows.append((match[1], cells))
    return rows


def _table_keys(html: str) -> list[str]:
    return [key for key, _ in _rows(html)]


def _category_options(html: str) -> list[str]:
    select = one(document_fromstring(html).xpath("//select[@id='category']"), "category")
    return select.xpath(".//option/@value")


def _create_asset(admin_client, name: str, category: str, **extra) -> Asset:
    """Create an asset through POST /assets/new and read it back."""
    response = _post(admin_client, "/assets/new", {
        "name": name, "category": category, "lifecycle_stage": "in_use", "currency": "GBP",
        "classification": "Internal", **extra,
    })
    assert response.status_code == 303, response.text
    return response


def _asset_at(app_client, db, location: str) -> Asset:
    asset_id = int(location.rstrip("/").split("/")[-1])
    db.expire_all()
    return db.get(Asset, asset_id)


def _fresh_registry(db):
    """The registry re-read from the database, bypassing this session's cache."""
    cats.invalidate(db)
    return cats.registry(db)


# ---------------------------------------------------------------------------
# who may reach the page
# ---------------------------------------------------------------------------

def test_anonymous_is_sent_to_the_sign_in_page(client):
    response = client.get(PAGE)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_viewer_and_editor_are_refused_every_route(app, db, client, role):
    token = _other_role(db, client, role)
    assert client.get(PAGE).status_code == 403
    assert client.get(f"{PAGE}/hardware/edit").status_code == 403
    refused = [
        client.post(PAGE, data={"csrf_token": token, "label": "Sneaky", "tag_prefix": "SNK",
                                "subtypes": "", "key": ""}),
        client.post(f"{PAGE}/hardware/edit", data={"csrf_token": token, "label": "Squatted",
                                                   "tag_prefix": "HW", "subtypes": ""}),
        client.post(f"{PAGE}/hardware/move", data={"csrf_token": token, "direction": "up"}),
        client.post(f"{PAGE}/hardware/active", data={"csrf_token": token, "active": "0"}),
        client.post(f"{PAGE}/hardware/delete", data={"csrf_token": token}),
    ]
    assert [response.status_code for response in refused] == [403] * 5
    assert _fresh_registry(db).is_known("sneaky") is False
    assert list(_fresh_registry(db).entries) == BUILTINS


def test_admin_posts_without_the_csrf_token_are_refused(admin_client, db):
    paths = [
        (PAGE, {"label": "No token", "tag_prefix": "NTK", "subtypes": "", "key": ""}),
        (f"{PAGE}/hardware/edit", {"label": "Squatted", "tag_prefix": "HW", "subtypes": ""}),
        (f"{PAGE}/hardware/move", {"direction": "up"}),
        (f"{PAGE}/hardware/active", {"active": "0"}),
        (f"{PAGE}/hardware/delete", {}),
    ]
    for path, data in paths:
        assert admin_client.post(path, data=data).status_code == 403, path
    assert list(_fresh_registry(db).entries) == BUILTINS


# ---------------------------------------------------------------------------
# navigation
# ---------------------------------------------------------------------------

def test_the_nav_entry_is_for_admins_only(app, db, client, admin_client):
    assert document_fromstring(admin_client.get("/").text).xpath("//a[@href=$url]", url=PAGE)
    _other_role(db, client, "editor")
    assert not document_fromstring(client.get("/").text).xpath("//*[@href=$url]", url=PAGE)


def test_the_nav_entry_marks_the_categories_page_current(admin_client):
    html = admin_client.get(PAGE).text
    links = document_fromstring(html).xpath("//a[@href=$url][@aria-current='page']", url=PAGE)
    assert any("active" in link.classes and text(link) == "Categories" for link in links)


# ---------------------------------------------------------------------------
# the list page
# ---------------------------------------------------------------------------

def test_the_list_page_shows_the_built_ins_in_order_with_prefixes_and_counts(admin_client, db, make_asset):
    for n in range(2):
        make_asset(name=f"Laptop {n}", category="hardware")
    html = admin_client.get(PAGE).text
    doc = document_fromstring(html)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Categories"
    rows = _rows(html)
    assert [key for key, _ in rows] == BUILTINS
    for key, cells in rows:
        assert text(cells["Tag prefix"]) == constants.CATEGORIES[key][1]
        assert cells["Category"].xpath(".//span[contains(@class, 'cat-cell__ico')]//svg")
        assert text(cells["Type"]) == "Built-in"
    count = one(dict(rows)["hardware"]["Assets"].xpath(".//a[@href='/assets?category=hardware']"), "hardware count")
    assert text(count) == "2"
    labels = [" ".join(value.split()) for value in doc.xpath("//text()")]
    assert labels.count("Built-in") == len(BUILTINS)
    assert not any(text(node) in {"Custom", "Hidden"} for node in doc.iter("*"))
    forms = doc.xpath("//form[not(@method='get')]")
    assert forms and all(form.xpath(".//input[@name='csrf_token']") for form in forms)
    form = one(doc.xpath("//form[@method='post'][@action=$url]", url=PAGE), "add form")
    assert form.xpath(".//input[@name='label'][@maxlength='100'][@required]")
    assert form.xpath(".//input[@name='tag_prefix'][@maxlength='6']")
    assert form.xpath(".//input[@name='key']")
    assert "2 to 6 characters: a capital letter, then capitals or digits" in html
    assert "leave blank to derive it from the label" in html
    group = one([label.getparent() for label in legends(html) if text(label) == "Fields that do not apply"],
                "hidden fields group")
    values = group.xpath(".//label/input[@type='checkbox'][@name='hidden_fields']/@value")
    for field in constants.OPTIONAL_ASSET_FIELDS:
        assert field in values


# ---------------------------------------------------------------------------
# add a custom category
# ---------------------------------------------------------------------------

def test_add_a_custom_category_through_the_route(admin_client, db):
    response = _post(admin_client, PAGE, ADD)
    assert response.status_code == 303
    assert response.headers["location"] == PAGE
    page = admin_client.get(PAGE).text
    assert "Added category Lab equipment." in page
    assert _table_keys(page) == BUILTINS + ["lab_equipment"]
    cells = dict(_rows(page))["lab_equipment"]
    assert text(cells["Tag prefix"]) == "LAB"
    assert any("badge" in b.classes and text(b) == "Custom" for b in cells["Type"].iterdescendants("*"))
    assert [text(p) for p in cells["Subtypes"].xpath(".//span[contains(@class, 'subtype-pill')]")] == ["Oscilloscope", "Analyser"]

    location = _create_asset(admin_client, "Bench analyser", "lab_equipment",
                             serial_number="SECRET123", warranty_end="2030-01-01")
    asset = _asset_at(admin_client, db, location.headers["location"])
    assert asset.asset_tag == "LAB-000001"
    assert not asset.serial_number
    assert asset.warranty_end is None

    form = admin_client.get("/assets/new?category=lab_equipment").text
    suggestions = one(document_fromstring(form).xpath("//datalist[@id='subtype-options']"), "subtypes")
    assert {"Oscilloscope", "Analyser"} <= set(suggestions.xpath(".//option/@value"))


@pytest.mark.parametrize("override, message", [
    ({"label": "HARDWARE"}, "already exists"),
    ({"tag_prefix": "H"}, "Tag prefix must be 2 to 6 characters"),
    ({"tag_prefix": "SW"}, "already used by another category"),
    ({"hidden_fields": ["serial_number", "not_a_field"]}, "Unknown field: not_a_field."),
])
def test_add_refusals_re_render_the_list_with_the_message_values_and_boxes(admin_client, db,
                                                                           override, message):
    response = _post(admin_client, PAGE, {**ADD, **override})
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    assert any(message in text(alert) for alert in doc.xpath("//*[@role='alert']"))
    form = one(doc.xpath("//form[@method='post'][@action=$url]", url=PAGE), "add category")
    expected = {**ADD, **override}
    for key in ("label", "tag_prefix"):
        assert form.xpath(".//input[@name=$key]/@value", key=key) == [expected[key]]
    assert "Oscilloscope" in text(one(form.xpath(".//textarea[@name='subtypes']"), "subtypes"))
    for field in expected.get("hidden_fields", []):
        if field in constants.OPTIONAL_ASSET_FIELDS:
            assert field in form.xpath(".//label/input[@name='hidden_fields'][@type='checkbox'][@checked]/@value")
    assert _fresh_registry(db).is_known("lab_equipment") is False


# ---------------------------------------------------------------------------
# edit a built-in category
# ---------------------------------------------------------------------------

def test_edit_a_built_in_through_the_route(admin_client, db, make_asset):
    old = make_asset(name="Old laptop", category="hardware")
    assert old.asset_tag == "HW-000001"

    response = _post(admin_client, f"{PAGE}/hardware/edit", {
        "label": "End-user devices", "tag_prefix": "DEV", "subtypes": "Laptop\nTablet",
        "hidden_fields": ["serial_number"],
    })
    assert response.status_code == 303
    page = admin_client.get(PAGE).text
    assert "Saved End-user devices." in page
    assert text(dict(_rows(page))["hardware"]["Tag prefix"]) == "DEV"

    assert "End-user devices" in admin_client.get("/assets").text

    location = _create_asset(admin_client, "New laptop", "hardware")
    new = _asset_at(admin_client, db, location.headers["location"])
    assert new.asset_tag == "DEV-000001"

    db.expire_all()
    assert old.asset_tag == "HW-000001"
    # The route passes None for built-ins: its field rules are untouched.
    assert _fresh_registry(db).hidden("hardware") == ()


def test_the_edit_page_of_a_built_in_shows_its_rules_read_only(admin_client, db, make_asset):
    make_asset(name="Doc", category="software")
    page = admin_client.get(f"{PAGE}/software/edit").text
    assert text(one(document_fromstring(page).xpath("//h1"), "page heading")) == "Edit Software"
    assert "1 asset is in this category" in page
    assert "A prefix change applies to new tags only" in page
    assert "Built-in categories keep their field rules, so connectors and the register keep working." in page
    doc = document_fromstring(page)
    assert not doc.xpath("//*[@name='hidden_fields' or @value='Vendor end of life']")
    assert "Vendor end of life" in page


# ---------------------------------------------------------------------------
# edit a custom category
# ---------------------------------------------------------------------------

def test_edit_a_custom_categorys_hidden_fields_through_the_route(admin_client, db):
    cats.add(db, "Lab equipment", "LAB", "Oscilloscope", ["serial_number"], ACTOR)
    db.commit()

    page = admin_client.get(f"{PAGE}/lab_equipment/edit").text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Edit Lab equipment"
    assert doc.xpath("//label/input[@type='checkbox'][@name='hidden_fields'][@value='serial_number'][@checked]")

    response = _post(admin_client, f"{PAGE}/lab_equipment/edit", {
        "label": "Lab equipment", "tag_prefix": "LAB", "subtypes": "Oscilloscope",
        "hidden_fields": ["warranty_end", "serial_number"],
    })
    assert response.status_code == 303
    assert "Saved Lab equipment." in admin_client.get(PAGE).text
    assert _fresh_registry(db).hidden("lab_equipment") == ("warranty_end", "serial_number")


def test_edit_refusals_re_render_the_edit_form(admin_client, db):
    cats.add(db, "Lab equipment", "LAB", "", [], ACTOR)
    db.commit()
    response = _post(admin_client, f"{PAGE}/lab_equipment/edit",
                     {"label": "Hardware", "tag_prefix": "LAB", "subtypes": ""})
    assert response.status_code == 200
    assert "already exists" in response.text
    form = one(document_fromstring(response.text).xpath(
        "//form[@method='post'][@action='/admin/categories/lab_equipment/edit']"), "edit category")
    assert form.xpath(".//input[@name='label']/@value") == ["Hardware"]
    assert _fresh_registry(db).label("lab_equipment") == "Lab equipment"


def test_unknown_category_keys_are_not_found(admin_client):
    response = admin_client.get(f"{PAGE}/nosuchkey/edit")
    assert response.status_code == 404 and "Category not found" in response.text
    response = _post(admin_client, f"{PAGE}/nosuchkey/edit",
                     {"label": "Ghost", "tag_prefix": "GHT", "subtypes": ""})
    assert response.status_code == 404 and "Category not found" in response.text


# ---------------------------------------------------------------------------
# move, hide, restore
# ---------------------------------------------------------------------------

def test_move_hide_and_restore_through_the_routes(admin_client, db, make_asset):
    asset = make_asset(name="Server room", category="facility")

    assert _post(admin_client, f"{PAGE}/information/move", {"direction": "down"}).status_code == 303
    html = admin_client.get(PAGE).text
    assert _table_keys(html)[:2] == ["hardware", "information"]
    assert _post(admin_client, f"{PAGE}/information/move", {"direction": "up"}).status_code == 303
    assert _table_keys(admin_client.get(PAGE).text) == BUILTINS

    assert _post(admin_client, f"{PAGE}/facility/active", {"active": "0"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert ("Facility hidden. Assets in it keep it; "
            "it is no longer offered for new assets.") in page
    assert text(dict(_rows(page))["facility"]["Type"]) == "Hidden"

    assert "facility" not in _category_options(admin_client.get("/assets/new").text)
    edit_form = admin_client.get(f"/assets/{asset.id}/edit").text
    option = one(document_fromstring(edit_form).xpath("//select[@id='category']//option[@value='facility']"),
                 "hidden category")
    assert text(option) == "Facility (hidden)"

    assert _post(admin_client, f"{PAGE}/facility/active", {"active": "1"}).status_code == 303
    assert "Facility restored." in admin_client.get(PAGE).text
    assert "facility" in _category_options(admin_client.get("/assets/new").text)


def test_the_last_available_category_must_stay_available(admin_client, db):
    keys = [k for k, entry in _fresh_registry(db).entries.items() if entry.is_active]
    for key in keys[1:]:
        cats.set_active(db, key, False, ACTOR)
    db.commit()
    assert _post(admin_client, f"{PAGE}/{keys[0]}/active", {"active": "0"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert "At least one category must stay available." in page
    assert _fresh_registry(db).is_active(keys[0]) is True


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def test_built_in_categories_show_no_delete_button_and_refuse_the_post(admin_client, db):
    page = admin_client.get(PAGE).text
    for key in BUILTINS:
        assert f'/admin/categories/{key}/delete' not in page
    assert _post(admin_client, f"{PAGE}/hardware/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Built-in categories cannot be deleted. Hide it instead." in page
    assert "hardware" in _table_keys(page)


def test_delete_is_refused_while_an_asset_uses_the_category(admin_client, db, make_asset):
    cats.add(db, "Lab equipment", "LAB", "", [], ACTOR)
    db.commit()
    make_asset(name="Bench analyser", category="lab_equipment")
    assert _post(admin_client, f"{PAGE}/lab_equipment/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Lab equipment is used by 1 asset" in page
    assert not document_fromstring(page).xpath("//*[@action='/admin/categories/lab_equipment/delete']")
    assert "lab_equipment" in _table_keys(page)


def test_delete_removes_an_unused_custom_category_and_audits_it(admin_client, db):
    cats.add(db, "Lab equipment", "LAB", "", [], ACTOR)
    db.commit()
    assert _post(admin_client, f"{PAGE}/lab_equipment/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Deleted Lab equipment." in page
    assert "lab_equipment" not in _table_keys(page)
    entry = (db.query(AuditEvent)
             .filter(AuditEvent.entity_type == "category", AuditEvent.action == "delete")
             .order_by(AuditEvent.id.desc()).first())
    assert entry is not None and "Deleted category Lab equipment" in entry.summary
