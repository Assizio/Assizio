"""The admin /admin/fields page: who may reach it, and add/edit/move/activate/delete
of custom fields through the routes (app/register/services/custom_fields.py does the work)."""
from __future__ import annotations

import re

import pytest
from lxml.html import HtmlElement, document_fromstring

from app import constants
from app.models import AuditEvent, User
from app.register.services import custom_fields as cf
from tests.html_query import one, text
from tests.test_record_pages import _raw_element

PAGE = "/admin/fields"
ACTOR = "admin@example.test"

# What the add form below the table posts.
ADD = {"label": "Rack position", "type": "choice", "key": "", "help_text": "Row and slot",
       "choices": "A1\nA2", "categories": ["hardware"], "required": "on"}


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


def _add_field(db, label: str, field_type: str = "text", categories=None, required: bool = False,
               help_text: str = "", choices=None, key: str | None = None):
    """A field written straight through the service, as the route would have written it."""
    return cf.add(db, label, field_type, categories, required, help_text, choices, ACTOR, key=key)


def _fields(db) -> list[cf.FieldInfo]:
    """Every definition, re-read from the database, bypassing this session's cache."""
    db.expire_all()
    cf.invalidate(db)
    return cf.definitions(db)


def _field(db, key: str) -> cf.FieldInfo | None:
    """One definition, re-read from the database, bypassing this session's cache."""
    db.expire_all()
    cf.invalidate(db)
    return cf.get(db, key)


def _rows(html: str) -> list[tuple[str, dict[str, HtmlElement]]]:
    doc = document_fromstring(html)
    table = one([t for t in doc.iter("table") if "Field" in [text(h) for h in t.xpath("./thead/tr/th")]],
                "custom field table")
    headings = [text(h) for h in table.xpath("./thead/tr/th")]
    assert len(headings) == len(set(headings)), headings
    rows = []
    body = one(table.xpath("./tbody"), "fields body")
    if text(body) == "No custom fields yet." and not body.xpath(".//a"):
        return rows
    for row in body.findall("tr"):
        cells = dict(zip(headings, row.findall("td"), strict=True))
        link = one(cells["Field"].xpath(".//a"), "custom field edit link")
        assert [a for a in row.iter("a") if a.get("href", "").endswith("/edit")] == [link]
        match = re.fullmatch(r"/admin/fields/([a-z0-9_]+)/edit", link.get("href", ""))
        assert match, link.get("href")
        rows.append((match[1], cells))
    return rows


def _table_keys(html: str) -> list[str]:
    return [key for key, _ in _rows(html)]


def _field_form(doc: HtmlElement, action: str) -> HtmlElement:
    return one(doc.xpath("//form[@method='post'][@action=$url]", url=action), action)


def _checked_categories(form: HtmlElement) -> list[str]:
    return form.xpath(".//label/input[@type='checkbox'][@name='categories'][@checked]/@value")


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
    _add_field(db, "Rack", "text")
    db.commit()
    assert client.get(PAGE).status_code == 403
    assert client.get(f"{PAGE}/rack/edit").status_code == 403
    refused = [
        client.post(PAGE, data={"csrf_token": token, "label": "Sneaky", "type": "text",
                                "key": "", "help_text": "", "choices": ""}),
        client.post(f"{PAGE}/rack/edit", data={"csrf_token": token, "label": "Squatted"}),
        client.post(f"{PAGE}/rack/move", data={"csrf_token": token, "direction": "up"}),
        client.post(f"{PAGE}/rack/active", data={"csrf_token": token, "active": "0"}),
        client.post(f"{PAGE}/rack/delete", data={"csrf_token": token}),
    ]
    assert [response.status_code for response in refused] == [403] * 5
    assert [field.key for field in _fields(db)] == ["rack"]


def test_admin_posts_without_the_csrf_token_are_refused(admin_client, db):
    _add_field(db, "Rack", "text")
    db.commit()
    paths = [
        (PAGE, {"label": "No token", "type": "text", "key": "", "help_text": "", "choices": ""}),
        (f"{PAGE}/rack/edit", {"label": "Squatted"}),
        (f"{PAGE}/rack/move", {"direction": "up"}),
        (f"{PAGE}/rack/active", {"active": "0"}),
        (f"{PAGE}/rack/delete", {}),
    ]
    for path, data in paths:
        assert admin_client.post(path, data=data).status_code == 403, path
    assert [field.key for field in _fields(db)] == ["rack"]


# ---------------------------------------------------------------------------
# navigation and forms
# ---------------------------------------------------------------------------

def test_the_nav_entry_is_for_admins_only(app, db, client, admin_client):
    # 2.24.0: Settings, "Categories and fields"; the custom fields page is its second tab.
    settings = document_fromstring(admin_client.get("/admin/users").text)
    link = one(settings.xpath("//a[@href='/admin/categories'][@data-settings-item]"), "category settings")
    assert text(link).startswith("Categories and fields")
    links = document_fromstring(admin_client.get("/admin/categories").text).xpath("//a[@href=$url]", url=PAGE)
    assert any(text(link) == "Custom fields" for link in links)
    _other_role(db, client, "editor")
    page = client.get("/").text
    assert not document_fromstring(page).xpath("//*[@href=$url]", url=PAGE) and "Categories and fields" not in page


def test_the_nav_entry_marks_the_fields_page_current(admin_client):
    html = admin_client.get(PAGE).text
    links = document_fromstring(html).xpath("//a[@href=$url][@aria-current='page']", url=PAGE)
    assert any("active" in link.classes and text(link) == "Custom fields" for link in links)


def test_every_form_on_both_pages_carries_a_csrf_token(admin_client, db):
    _add_field(db, "Rack", "text")
    db.commit()
    for html in (admin_client.get(PAGE).text, admin_client.get(f"{PAGE}/rack/edit").text):
        forms = document_fromstring(html).xpath("//form[not(@method='get')]")
        assert len(forms) >= 2, html
        for form in forms:
            assert form.xpath(".//input[@name='csrf_token']")


def test_the_list_page_starts_empty_and_explains_itself(admin_client):
    page = admin_client.get(PAGE).text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Custom fields"
    assert "No custom fields yet." in page
    assert "custom.&lt;key&gt;" in page
    assert "Add a custom field" in page
    assert "Tick none to use it on every category." in page
    form = _field_form(doc, PAGE)
    assert form.xpath(".//label/input[@name='categories'][@type='checkbox']")
    assert form.xpath(".//input[@name='label'][@maxlength='100']")
    assert form.xpath(".//input[@name='help_text'][@maxlength='300']")
    assert "For a choice list: one option per line." in page


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------

def test_add_two_fields_through_the_route(admin_client, db):
    response = _post(admin_client, PAGE, {"label": "Warranty note", "type": "text", "key": "",
                                         "help_text": "", "choices": "", "categories": []})
    assert response.status_code == 303
    assert response.headers["location"] == PAGE
    assert "Added custom field Warranty note." in admin_client.get(PAGE).text
    response = _post(admin_client, PAGE, {"label": "Rack", "type": "choice", "key": "",
                                         "help_text": "", "choices": "A1\nA2",
                                         "categories": ["hardware"], "required": "on"})
    assert response.status_code == 303
    assert response.headers["location"] == PAGE

    page = admin_client.get(PAGE).text
    assert "Added custom field Rack." in page
    rows = _rows(page)
    assert [key for key, _ in rows] == ["warranty_note", "rack"]
    note, rack = [cells for _, cells in rows]
    assert text(note["Type"]) == "Text" and text(rack["Type"]) == "Choice list"
    assert text(note["Applies to"]) == "All categories" and text(rack["Applies to"]) == "Hardware"
    assert all("Software" not in text(cell) for _, cells in rows for cell in cells.values())
    body = one(rack["Field"].xpath("ancestor::tbody[1]"), "fields body")
    assert "Software" not in _raw_element(page, body)
    assert "Software" not in text(body)
    assert all("Software" not in value for value in body.xpath(".//@*"))
    for key, cells in rows:
        assert text(one(cells["Field"].xpath(".//code"), "field key")) == key
    for column, label, tone in (("Required", "Required", "ok"), ("Status", "Active", "quiet")):
        assert any({"badge", tone} <= set(b.classes) and text(b) == label for b in rack[column].iterdescendants("*"))

    note = _field(db, "warranty_note")
    assert note.type == "text" and note.categories == () and note.required is False
    assert note.help_text == "" and note.choices == ()
    rack = _field(db, "rack")
    assert rack.type == "choice" and rack.categories == ("hardware",) and rack.required is True
    assert rack.choices == ("A1", "A2") and rack.help_text == ""


@pytest.mark.parametrize("override, message", [
    ({"label": ""}, "Label is required."),
    ({"label": "COST CENTRE"}, "already exists"),
    ({"choices": ""}, "A choice list needs at least one choice."),
    ({"key": "Bad Key"}, "Key must be 2 to 40 characters"),
    ({"type": "colour"}, "Choose a field type from the list."),
    ({"categories": ["spaceship"]}, "Unknown category: spaceship."),
])
def test_add_refusals_re_render_the_list_with_the_message_values_type_and_boxes(admin_client, db,
                                                                                override, message):
    _add_field(db, "Cost centre", "number")
    db.commit()
    response = _post(admin_client, PAGE, {**ADD, **override})
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    assert any(message in text(alert) for alert in doc.xpath("//*[@role='alert']"))
    form = _field_form(doc, PAGE)
    expected = {**ADD, **override}
    for key in ("label", "help_text"):
        assert form.xpath(".//input[@name=$key]/@value", key=key) == [expected[key]]
    assert one(form.xpath(".//textarea[@name='choices']"), "choices").text_content() == expected["choices"]
    if expected["type"] in cf.TYPES:
        assert form.xpath(".//select[@name='type']//option[@selected]/@value") == [expected["type"]]
    for category in expected.get("categories", []):
        if category in constants.CATEGORIES:
            assert category in _checked_categories(form)
    assert form.xpath(".//input[@type='checkbox'][@name='required'][@value='on'][@checked]")
    assert _field(db, "rack_position") is None
    assert [field.key for field in _fields(db)] == ["cost_centre"]


# ---------------------------------------------------------------------------
# edit
# ---------------------------------------------------------------------------

def test_the_edit_page_shows_the_key_and_type_read_only(admin_client, db, make_asset):
    _add_field(db, "Rack", "choice", categories=["hardware"], required=True,
               help_text="Row and slot", choices="A1\nA2")
    db.commit()
    make_asset(name="Server", attributes={"custom": {"rack": "A1"}})

    page = admin_client.get(f"{PAGE}/rack/edit").text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Edit Rack"
    form = _field_form(doc, f"{PAGE}/rack/edit")
    assert "rack" in [text(code) for code in form.iter("code")]
    assert "Type: Choice list" in page
    assert "The key and type cannot change, because stored values depend on them." in page
    assert not doc.xpath("//*[@name='type']")
    assert "1 asset holds a value for it." in page
    assert "hardware" in _checked_categories(form)
    assert not doc.xpath("//*[@value='software'][@checked]")
    assert "A1" in one(form.xpath(".//textarea[@name='choices']"), "choices").text_content().splitlines()
    assert "Making a field required means assets in its categories cannot be saved until it is filled." in page
    assert "Removing a category means its assets lose their value the next time they are saved." in page
    assert "Removing a choice keeps it on the assets that have it" in page


def test_a_text_fields_edit_page_shows_no_choices_and_no_values(admin_client, db):
    _add_field(db, "Cost centre", "number")
    db.commit()
    page = admin_client.get(f"{PAGE}/cost_centre/edit").text
    doc = document_fromstring(page)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Edit Cost centre"
    assert not doc.xpath("//*[@name='choices']")
    assert "No asset holds a value for it yet." in page


def test_edit_a_choice_field_through_the_route(admin_client, db):
    _add_field(db, "Rack", "choice", categories=["hardware"], choices="A1\nA2")
    db.commit()

    response = _post(admin_client, f"{PAGE}/rack/edit", {
        "label": "Rack position", "categories": ["hardware", "virtual"], "required": "on",
        "help_text": "Row and slot", "choices": "A1\nA2\nB1", "type": "text"})
    assert response.status_code == 303
    assert response.headers["location"] == PAGE

    page = admin_client.get(PAGE).text
    assert "Saved Rack position." in page
    assert text(one(dict(_rows(page))["rack"]["Field"].xpath(".//code"), "field key")) == "rack"

    rack = _field(db, "rack")
    assert rack.label == "Rack position"
    assert rack.type == "choice"                      # the route never posts a type
    assert rack.categories == ("hardware", "virtual")
    assert rack.required is True
    assert rack.help_text == "Row and slot"
    assert rack.choices == ("A1", "A2", "B1")


def test_edit_refusals_re_render_the_edit_form_with_the_message_and_values(admin_client, db):
    _add_field(db, "Rack", "text")
    _add_field(db, "Cabinet", "text")
    db.commit()
    response = _post(admin_client, f"{PAGE}/rack/edit",
                     {"label": "Cabinet", "categories": ["hardware"], "help_text": "Row and slot"})
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    assert any("already exists" in text(alert) for alert in doc.xpath("//*[@role='alert']"))
    form = _field_form(doc, f"{PAGE}/rack/edit")
    assert form.xpath(".//input[@name='label']/@value") == ["Cabinet"]
    assert form.xpath(".//input[@name='help_text']/@value") == ["Row and slot"]
    assert "hardware" in _checked_categories(form)
    assert _field(db, "rack").label == "Rack"


def test_edit_a_choice_field_to_no_choices_is_refused(admin_client, db):
    _add_field(db, "Rack", "choice", choices="A1\nA2")
    db.commit()
    response = _post(admin_client, f"{PAGE}/rack/edit", {"label": "Rack", "choices": ""})
    assert response.status_code == 200
    assert "A choice list needs at least one choice." in response.text
    assert _field(db, "rack").choices == ("A1", "A2")


def test_unknown_field_keys_are_not_found(admin_client):
    response = admin_client.get(f"{PAGE}/nosuchfield/edit")
    assert response.status_code == 404 and "Custom field not found" in response.text
    response = _post(admin_client, f"{PAGE}/nosuchfield/edit", {"label": "Ghost"})
    assert response.status_code == 404 and "Custom field not found" in response.text


# ---------------------------------------------------------------------------
# move, deactivate, activate
# ---------------------------------------------------------------------------

def test_move_deactivate_and_activate_through_the_routes(admin_client, db):
    _add_field(db, "First field", "text")
    _add_field(db, "Second field", "text")
    db.commit()

    page = admin_client.get(PAGE).text
    assert _table_keys(page) == ["first_field", "second_field"]
    # The Move buttons are omitted at the ends of the list.
    directions = document_fromstring(page).xpath("//input[@name='direction']")
    assert [(one(d.xpath("ancestor::form"), "move form").get("action"), d.get("value")) for d in directions] == [
        (f"{PAGE}/first_field/move", "down"), (f"{PAGE}/second_field/move", "up")]

    assert _post(admin_client, f"{PAGE}/second_field/move", {"direction": "up"}).status_code == 303
    assert _table_keys(admin_client.get(PAGE).text) == ["second_field", "first_field"]

    assert _post(admin_client, f"{PAGE}/first_field/active", {"active": "0"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert ("First field deactivated. Values already on assets are kept but no longer "
            "shown or edited.") in page
    assert text(dict(_rows(page))["first_field"]["Status"]) == "Inactive"
    assert _field(db, "first_field").is_active is False

    assert _post(admin_client, f"{PAGE}/first_field/active", {"active": "1"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert "First field activated." in page
    assert text(dict(_rows(page))["first_field"]["Status"]) == "Active"
    assert _field(db, "first_field").is_active is True


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def test_delete_is_refused_while_an_asset_holds_a_value(admin_client, db, make_asset):
    _add_field(db, "Rack", "choice", choices="A1\nA2")
    db.commit()
    make_asset(name="Server", attributes={"custom": {"rack": "A1"}})

    page = admin_client.get(PAGE).text
    assert not document_fromstring(page).xpath("//*[@action='/admin/fields/rack/delete']")

    assert _post(admin_client, f"{PAGE}/rack/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Rack has a value on 1 asset. Deactivate it instead." in page
    assert "rack" in _table_keys(page)
    assert _field(db, "rack") is not None


def test_delete_removes_an_unused_field_and_audits_it(admin_client, db):
    _add_field(db, "Rack", "choice", choices="A1\nA2")
    db.commit()
    _field_form(document_fromstring(admin_client.get(PAGE).text), f"{PAGE}/rack/delete")

    assert _post(admin_client, f"{PAGE}/rack/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Deleted Rack." in page
    assert "rack" not in _table_keys(page)
    assert _field(db, "rack") is None
    entry = (db.query(AuditEvent)
             .filter(AuditEvent.entity_type == "custom_field", AuditEvent.action == "delete")
             .order_by(AuditEvent.id.desc()).first())
    assert entry is not None and "Deleted custom field Rack" in entry.summary
