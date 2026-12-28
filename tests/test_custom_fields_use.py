"""Custom fields in use (1.5.0): the asset form, the detail page, CSV, the API and the filters."""

from __future__ import annotations

from tests.asset_edit import edit_asset
import csv
import io
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import Asset, User
from app.reporting.routes.exports import ASSET_COLUMNS
from app.register.services import custom_fields as cf
from tests.html_query import asset_tags, filter_group, one, text
from tests.test_record_pages import _source_span

ACTOR = "admin@example.test"
ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- helpers
def _field(db, label, field_type, **kw) -> cf.FieldInfo:
    """A field definition, committed; the same idiom as the foundation suite."""
    row = cf.add(db, label, field_type, kw.pop("categories", []), kw.pop("required", False),
                 kw.pop("help_text", ""), kw.pop("choices", None), ACTOR, key=kw.pop("key", None))
    db.commit()
    return cf.get(db, row.key)


def _person(db, name="Pat Payer", email="pat@example.test", active=True) -> User:
    user = User(email=email, display_name=name, role="viewer", is_active=active)
    db.add(user)
    db.commit()
    return user


def _form(client: TestClient, **overrides) -> dict[str, str]:
    """A valid asset form body with the custom overrides merged in."""
    form = {"name": "Widget", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    form.update({key: str(value) for key, value in overrides.items()})
    form["csrf_token"] = client.csrf_token
    return form


def _create(client: TestClient, **overrides) -> int:
    """POST a new asset; its id (from the redirect)."""
    response = client.post("/assets/new", data=_form(client, **overrides))
    assert response.status_code == 303, response.text
    return int(response.headers["location"].rstrip("/").split("/")[-1])


def _stored(db, asset_id: int) -> dict:
    db.expire_all()
    return cf.values_of(db.get(Asset, asset_id))


def _control(html: str, key: str) -> HtmlElement:
    control = one(document_fromstring(html).xpath("//*[@id=$id]", id=f"custom-{key}"), key)
    assert control.tag in {"input", "textarea", "select"} and control.get("name") == f"custom_{key}"
    return control


def _block(html: str, key: str) -> HtmlElement:
    return one(_control(html, key).xpath("ancestor::*[@data-custom-categories]"), key)


def _selected(html: str, key: str, value: str) -> str:
    control = _control(html, key)
    assert control.tag == "select"
    option = one(control.xpath(".//option[@selected]"), key)
    assert option.get("value") == value
    return text(option)


def _fact(group: HtmlElement, label: str) -> HtmlElement:
    term = one([dt for dt in group.findall("dt") if text(dt) == label], label)
    return one(term.xpath("following-sibling::*[1][self::dd]"), label)


def _group(html: str, *, excluded: str | None = None) -> HtmlElement:
    heading = one([h for h in document_fromstring(html).iter("h3") if text(h) == "Additional fields"],
                  "additional fields heading")
    group = one(heading.xpath("following-sibling::*[1][self::dl]"), "additional fields")  # #628: a group in the Details sheet
    if excluded is not None:
        # Include the gap after the heading and stop before any later facts.
        start = _source_span(html, heading).start
        end = _source_span(html, group).stop
        assert start < end
        source = html[start:end]
        assert excluded not in source
        region = document_fromstring(source)
        assert excluded not in text(group) and excluded not in text(region)
        assert all(excluded not in " ".join(value.split()) for value in region.xpath("//@*"))
    return group


def _csv_rows(response) -> list[list[str]]:
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


def _dry_run(client: TestClient, csv_text: str):
    response = client.post(
        "/import/assets",
        data={"csrf_token": client.csrf_token},
        files={"file": ("assets.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    return response


def _token_from(response) -> str:
    doc = document_fromstring(response.text)
    token = one(doc.xpath("//form[@method='post'][@action='/import/assets']//input[@name='token']"), "import token")
    assert token.get("value")
    return token.get("value")


def _apply(client: TestClient, token: str):
    return client.post("/import/assets", data={"csrf_token": client.csrf_token, "token": token, "confirm": "1"})


# --------------------------------------------------------------------- the asset form
def test_no_fieldset_without_fields_and_a_fieldset_with_one(admin_client: TestClient, db):
    page = admin_client.get("/assets/new").text
    assert "Additional fields" not in page
    assert "data-custom-fieldset" not in page
    _field(db, "Cost centre", "text")
    page = admin_client.get("/assets/new").text
    assert "Additional fields" in page
    assert document_fromstring(page).xpath("//fieldset[@data-custom-fieldset]")


@pytest.mark.parametrize(
    "field_type,extra,tag,expected",
    [
        ("text", {}, "input", {"type": "text", "maxlength": "500"}),
        ("long_text", {}, "textarea", {"maxlength": "5000"}),
        ("number", {}, "input", {"type": "number", "step": "any"}),
        ("date", {}, "input", {"type": "date"}),
        ("yes_no_unknown", {}, "select", {}),
        ("checkbox", {}, "input", {"type": "checkbox", "value": "on"}),
        ("choice", {"choices": "A1\nA2"}, "select", {}),
        ("person", {}, "select", {}),
        ("url", {}, "input", {"type": "url", "maxlength": "500"}),
    ],
)
def test_form_renders_the_right_control_per_type(admin_client: TestClient, db, field_type, extra, tag, expected):
    field = _field(db, "Field " + field_type, field_type, key="cf_type", **extra)
    html = admin_client.get("/assets/new?category=hardware").text
    control = _control(html, field.key)
    assert control.tag == tag and control.get("name") == field.form_key
    for key, value in expected.items():
        assert control.get(key) == value, (field_type, key)
    block = _block(html, field.key)
    label = one(block.xpath(".//label[@for=$id]", id=control.get("id")), field.key)
    assert text(label) == field.label
    if tag == "select":
        assert text(one(control.xpath(".//option[@value='']"), "empty option")) == "Not set"
        labels = [text(option) for option in control.iter("option")]
        if field_type == "yes_no_unknown":
            assert "Yes" in labels and "Unknown" in labels
        if field_type == "choice":
            assert "A1" in labels and "A2" in labels
        if field_type == "person":
            assert "Pat Payer" not in labels and "Pat Payer" not in text(block)


def test_form_shows_help_text_required_and_no_html_required_attribute(admin_client: TestClient, db):
    _field(db, "Cost centre", "text", required=True, help_text="From the finance system")
    html = admin_client.get("/assets/new?category=hardware").text
    block = _block(html, "cost_centre")
    assert text(one(block.xpath(".//label[@for='custom-cost_centre']"), "cost centre")) == "Cost centre (required)"
    help_line = one([n for n in block.iterdescendants("*") if "help" in n.classes], "cost centre help")
    assert text(help_line) == "From the finance system"
    assert "required" not in _control(html, "cost_centre").attrib
    _field(db, "Rack", "choice", choices="A1", categories=["hardware"])
    html = admin_client.get("/assets/new?category=hardware").text
    rack = _block(html, "rack")
    assert "(required)" not in text(rack)
    assert not any("help" in node.classes for node in rack.iter("*"))


def test_form_hides_the_wrappers_that_do_not_apply_to_the_category(admin_client: TestClient, db):
    _field(db, "Rack", "choice", choices="A1", categories=["hardware"])
    _field(db, "Service URL", "url", categories=["software"])
    _field(db, "Cost centre", "text")
    html = admin_client.get("/assets/new?category=hardware").text
    for key, hidden, categories in (("service_url", True, '["software"]'), ("rack", False, '["hardware"]'),
                                    ("cost_centre", False, "[]")):
        wrapper = _block(html, key)
        assert ("field-hidden" in wrapper.classes) == hidden, key
        assert wrapper.get("data-custom-categories") == categories, key


def test_the_script_toggles_the_wrappers_without_touching_html():
    script = (ROOT / "app" / "static" / "js" / "asset-form.js").read_text(encoding="utf-8")
    assert "data-custom-categories" in script
    assert "data-custom-fieldset" in script
    assert "syncCustomFields" in script
    assert "innerHTML" not in script


# ---------------------------------------------------------------- form values kept
def test_create_asset_stores_the_custom_values(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    _field(db, "Rack", "choice", choices="A1\nA2")
    _field(db, "Seats", "number")
    _field(db, "Renewal", "date")
    _field(db, "Managed", "yes_no_unknown")
    _field(db, "Encrypted", "checkbox")
    asset_id = _create(
        admin_client,
        custom_cost_centre="CC-100",
        custom_rack="A2",
        custom_seats="12.5",
        custom_renewal="2027-02-08",
        custom_managed="yes",
        custom_encrypted="on",
        custom_undefined="ignored",
    )
    stored = _stored(db, asset_id)
    assert stored["cost_centre"] == "CC-100"
    assert stored["rack"] == "A2"
    assert stored["seats"] == 12.5
    assert stored["renewal"] == "2027-02-08"
    assert stored["managed"] == "yes"
    assert stored["encrypted"] is True
    assert "undefined" not in stored
    # the edit form is built from the stored values, not from the POST body
    edit = admin_client.get(f"/assets/{asset_id}/edit").text
    assert _control(edit, "cost_centre").get("value") == "CC-100"
    assert _selected(edit, "rack", "A2") == "A2"
    assert _control(edit, "seats").get("value") == "12.5"


def test_edit_form_shows_the_stored_values(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    _field(db, "Managed", "yes_no_unknown")
    _field(db, "Encrypted", "checkbox")
    _field(db, "Notes", "long_text")
    asset_id = _create(
        admin_client,
        custom_cost_centre="CC-100",
        custom_managed="no",
        custom_encrypted="on",
        custom_notes="Two lines",
    )
    html = admin_client.get(f"/assets/{asset_id}/edit").text
    assert _control(html, "cost_centre").get("value") == "CC-100"
    assert _selected(html, "managed", "no") == "No"
    assert "checked" in _control(html, "encrypted").attrib
    notes = _control(html, "notes")
    assert notes.tag == "textarea" and notes.text_content() == "Two lines"


def test_validation_error_keeps_the_submitted_values(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    _field(db, "Seats", "number")
    response = admin_client.post(
        "/assets/new", data=_form(admin_client, name="", custom_cost_centre="CC-7", custom_seats="42")
    )
    assert response.status_code == 200
    assert "required" in response.text.lower()
    assert _control(response.text, "cost_centre").get("value") == "CC-7"
    assert _control(response.text, "seats").get("value") == "42"


def test_detail_page_shows_the_values(admin_client: TestClient, db):
    person = _person(db)
    _field(db, "Renewal", "date")
    _field(db, "Approver", "person")
    _field(db, "Runbook", "url")
    _field(db, "Encrypted", "checkbox")
    _field(db, "Notes", "long_text")
    asset_id = _create(
        admin_client,
        custom_renewal="2027-02-08",
        custom_approver=str(person.id),
        custom_runbook="https://kb.example.test/runbook",
        custom_encrypted="on",
        custom_notes="Two lines",
    )
    html = admin_client.get(f"/assets/{asset_id}").text
    group = _group(html)
    for label, value in (("Renewal", "8 Feb 2027"), ("Approver", "Pat Payer"), ("Encrypted", "Yes")):
        fact = _fact(group, label)
        assert text(fact) == value and "multiline" not in fact.classes
    notes = _fact(group, "Notes")
    assert "multiline" in notes.classes and text(notes) == "Two lines"
    link = one(_fact(group, "Runbook").xpath(".//a"), "runbook link")
    assert link.get("href") == text(link) == "https://kb.example.test/runbook"
    assert link.get("rel") == "noopener noreferrer"


def test_detail_page_omits_the_group_when_nothing_applies(admin_client: TestClient, db):
    _field(db, "Service URL", "url", categories=["software"])
    _field(db, "Cost centre", "text", categories=["hardware"])
    asset_id = _create(admin_client)
    group = _group(admin_client.get(f"/assets/{asset_id}").text, excluded="Service URL")
    assert text(_fact(group, "Cost centre")) == "Not set"
    software_id = _create(admin_client, category="software", name="App")
    group = _group(admin_client.get(f"/assets/{software_id}").text, excluded="Cost centre")
    assert "Service URL" in text(group)


def test_detail_page_leaves_out_inactive_fields(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    retired = _field(db, "Old label", "text")
    asset_id = _create(admin_client, custom_cost_centre="CC-1", custom_old_label="gone")
    cf.set_active(db, retired.key, False, ACTOR)
    db.commit()
    assert _stored(db, asset_id)["old_label"] == "gone"  # the value is kept, not shown
    group = _group(admin_client.get(f"/assets/{asset_id}").text, excluded="Old label")
    assert text(_fact(group, "Cost centre")) == "CC-1"


def test_history_tab_shows_the_custom_change(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    asset_id = _create(admin_client)
    _control(admin_client.get(f"/assets/{asset_id}/edit").text, "cost_centre")
    response = edit_asset(admin_client, f"/assets/{asset_id}/edit", data=_form(admin_client, custom_cost_centre="CC-9"))
    assert response.status_code == 303
    html = admin_client.get(f"/assets/{asset_id}?tab=history").text
    assert "custom.cost_centre" in html
    assert "CC-9" in html
    edit = admin_client.get(f"/assets/{asset_id}/edit").text
    assert _control(edit, "cost_centre").get("value") == "CC-9"


# -------------------------------------------------------- retired and deactivated
def test_a_retired_choice_option_stays_and_survives_an_unchanged_save(admin_client: TestClient, db):
    _field(db, "Rack", "choice", choices="A1\nA2")
    asset_id = _create(admin_client, custom_rack="A1")
    cf.update(db, "rack", "Rack", [], False, "", "A2", ACTOR)
    db.commit()
    html = admin_client.get(f"/assets/{asset_id}/edit").text
    assert _selected(html, "rack", "A1") == "A1 (no longer offered)"
    response = edit_asset(admin_client, f"/assets/{asset_id}/edit", data=_form(admin_client, custom_rack="A1"))
    assert response.status_code == 303
    assert _stored(db, asset_id)["rack"] == "A1"


def test_a_deactivated_person_stays_and_survives_an_unchanged_save(admin_client: TestClient, db):
    _field(db, "Approver", "person")
    person = _person(db)
    asset_id = _create(admin_client, custom_approver=str(person.id))
    person.is_active = False
    db.commit()
    html = admin_client.get(f"/assets/{asset_id}/edit").text
    assert _selected(html, "approver", str(person.id)) == "Pat Payer (deactivated)"
    response = edit_asset(admin_client, f"/assets/{asset_id}/edit", data=_form(admin_client, custom_approver=str(person.id)))
    assert response.status_code == 303
    assert _stored(db, asset_id)["approver"] == person.id


# ------------------------------------------------------------------------- CSV
def test_export_adds_one_column_per_active_field(admin_client: TestClient, db, make_asset):
    person = _person(db)
    _field(db, "Cost centre", "text")
    _field(db, "Encrypted", "checkbox")
    _field(db, "Approver", "person")
    retired = _field(db, "Old label", "text")
    make_asset(name="Tagged", attributes={"custom": {"cost_centre": "CC-1", "approver": person.id,
                                                     "old_label": "kept"}})
    cf.set_active(db, retired.key, False, ACTOR)
    db.commit()
    rows = _csv_rows(admin_client.get("/export/assets.csv"))
    assert rows[0] == [key for key, _ in ASSET_COLUMNS] + ["custom.cost_centre", "custom.encrypted",
                                                            "custom.approver", "company"]
    assert "custom.old_label" not in rows[0]
    row = next(row for row in rows[1:] if row[0] == "HW-000001")
    assert row[-4:-1] == ["CC-1", "", "pat@example.test"]
    make_asset(name="Ticked", attributes={"custom": {"encrypted": True}})
    rows = _csv_rows(admin_client.get("/export/assets.csv"))
    ticked = next(row for row in rows[1:] if row[1] == "Ticked")
    assert ticked[-3] == "yes"


def test_import_sets_custom_values(admin_client: TestClient, db, make_asset):
    person = _person(db)
    _field(db, "Cost centre", "text")
    _field(db, "Encrypted", "checkbox")
    _field(db, "Approver", "person")
    existing = make_asset(name="Existing", attributes={"custom": {"cost_centre": "CC-old", "encrypted": True}})
    csv_text = (
        f"asset_tag,name,category,custom.cost_centre,custom.encrypted,custom.approver\n"
        f"{existing.asset_tag},Existing,hardware,CC-new,no,\n"
        ",Fresh laptop,hardware,CC-new,yes,pat@example.test\n"
    )
    token = _token_from(_dry_run(admin_client, csv_text))
    assert _apply(admin_client, token).status_code == 303
    db.expire_all()
    updated = db.query(Asset).filter_by(name="Existing").one()
    created = db.query(Asset).filter_by(name="Fresh laptop").one()
    assert cf.values_of(updated) == {"cost_centre": "CC-new"}
    assert cf.values_of(created) == {"cost_centre": "CC-new", "encrypted": True, "approver": person.id}


def test_import_reports_an_unknown_person_email(admin_client: TestClient, db):
    _field(db, "Approver", "person")
    page = _dry_run(admin_client, "asset_tag,name,category,custom.approver\n,New laptop,hardware,ghost@example.test\n")
    # the message comes from app/register/services/custom_fields.py and the page escapes the apostrophes
    assert "Row 2: Approver: &#39;ghost@example.test&#39; is not a known user." in page.text
    assert not document_fromstring(page.text).xpath("//*[@name='token']")


def test_import_without_custom_columns_keeps_the_values(admin_client: TestClient, db, make_asset):
    _field(db, "Cost centre", "text")
    asset = make_asset(name="Keep me", attributes={"custom": {"cost_centre": "CC-keep"}})
    token = _token_from(_dry_run(admin_client, f"asset_tag,name,category\n{asset.asset_tag},Renamed,hardware\n"))
    assert _apply(admin_client, token).status_code == 303
    assert _stored(db, asset.id)["cost_centre"] == "CC-keep"


def test_import_accepts_a_column_of_an_inactive_field(admin_client: TestClient, db, make_asset):
    retired = _field(db, "Old label", "text")
    asset = make_asset(name="Unchanged", attributes={"custom": {"old_label": "kept"}})
    cf.set_active(db, retired.key, False, ACTOR)
    db.commit()
    page = _dry_run(
        admin_client, f"asset_tag,name,category,custom.old_label\n{asset.asset_tag},Unchanged,hardware,new\n"
    )
    assert "Unknown column" not in page.text
    assert "0 rows with errors" in page.text
    assert _token_from(page)
    assert _stored(db, asset.id)["old_label"] == "kept"


def test_import_a_missing_required_field_is_a_row_error(admin_client: TestClient, db):
    _field(db, "Cost centre", "text", required=True)
    csv_text = (
        "asset_tag,name,category,custom.cost_centre\n"
        ",New laptop,hardware,\n"
        ",Filled in laptop,hardware,CC-1\n"
    )
    page = _dry_run(admin_client, csv_text)
    assert "Row 2: Cost centre is required." in page.text
    assert "Row 3" not in page.text
    doc = document_fromstring(page.text)
    heading = one([h for h in doc.iter("h2") if text(h) == "Dry run summary"], "import summary")
    summary = one(heading.xpath("following-sibling::*[1][self::p]"), "row totals")
    assert text(summary) == "2 rows read: 1 to create, 0 to update, 1 rows with errors."
    assert not doc.xpath("//*[@name='token']")


def test_import_page_lists_the_custom_columns(admin_client: TestClient, db):
    _field(db, "Cost centre", "text")
    html = admin_client.get("/import/assets").text
    assert "custom.cost_centre" in html


# ------------------------------------------------------------------------- API
def test_api_items_carry_the_active_custom_values_only(admin_client: TestClient, db):
    person = _person(db)
    _field(db, "Renewal", "date")
    _field(db, "Approver", "person")
    _field(db, "Encrypted", "checkbox")
    retired = _field(db, "Old label", "text")
    asset_id = _create(
        admin_client,
        custom_renewal="2027-02-08",
        custom_approver=str(person.id),
        custom_encrypted="on",
        custom_old_label="kept",
    )
    cf.set_active(db, retired.key, False, ACTOR)
    db.commit()
    expected = {"renewal": "2027-02-08", "approver": person.id, "encrypted": True}
    listed = admin_client.get("/api/v1/assets").json()
    item = next(entry for entry in listed["items"] if entry["id"] == asset_id)
    assert item["custom"] == expected
    assert admin_client.get(f"/api/v1/assets/{asset_id}").json()["custom"] == expected
    other_id = _create(admin_client, name="Nothing custom")
    assert admin_client.get(f"/api/v1/assets/{other_id}").json()["custom"] == {}


# ------------------------------------------------------------------- list filters
@pytest.fixture()
def filter_data(admin_client: TestClient, db, make_asset):
    _field(db, "Rack", "choice", choices="A1\nA2")
    _field(db, "Managed", "yes_no_unknown")
    _field(db, "Encrypted", "checkbox")
    a1 = make_asset(name="Rack A1", attributes={"custom": {"rack": "A1", "managed": "yes", "encrypted": True}})
    a2 = make_asset(name="Rack A2", attributes={"custom": {"rack": "A2", "managed": "no"}})
    plain = make_asset(name="No values")
    return a1, a2, plain


def _tags(html: str) -> set[str]:
    return set(asset_tags(html, r"[A-Z]{2,4}-\d{6}"))


def test_list_filter_on_a_choice_field(admin_client: TestClient, filter_data):
    a1, a2, plain = filter_data
    assert _tags(admin_client.get("/assets", params={"cf_rack": "A1"}).text) == {a1.asset_tag}
    assert _tags(admin_client.get("/assets", params={"cf_rack": "A2"}).text) == {a2.asset_tag}
    assert _tags(admin_client.get("/assets", params={"cf_rack": ""}).text) == {
        a1.asset_tag, a2.asset_tag, plain.asset_tag}


def test_list_filter_on_a_yes_no_unknown_field(admin_client: TestClient, filter_data):
    a1, a2, plain = filter_data
    assert _tags(admin_client.get("/assets", params={"cf_managed": "yes"}).text) == {a1.asset_tag}
    assert _tags(admin_client.get("/assets", params={"cf_managed": "unknown"}).text) == set()
    assert _tags(admin_client.get("/assets", params={"cf_managed": "no"}).text) == {a2.asset_tag}


def test_list_filter_on_a_tick_box(admin_client: TestClient, filter_data):
    a1, a2, plain = filter_data
    assert _tags(admin_client.get("/assets", params={"cf_encrypted": "yes"}).text) == {a1.asset_tag}
    assert _tags(admin_client.get("/assets", params={"cf_encrypted": "no"}).text) == {a2.asset_tag, plain.asset_tag}


def test_filter_bar_offers_the_options_and_keeps_the_choice(admin_client: TestClient, filter_data):
    step = admin_client.get("/assets", params={"cf_rack": "A2", "cf_encrypted": "no",
                                               "fb": "cf_rack", "fbop": "is"}).text
    rack = filter_group(step, "Rack is")
    assert "visually-hidden" in rack.find("legend").classes
    boxes = rack.xpath(".//label/input[@type='checkbox'][@name='cf_rack']")
    assert [(box.get("value"), "checked" in box.attrib, text(box.getparent())) for box in boxes] == [
        ("A2", True, "A2"), ("A1", False, "A1")]
    step = admin_client.get("/assets", params={"cf_rack": "A2", "cf_encrypted": "no",
                                               "fb": "cf_encrypted", "fbop": "is"}).text
    group = filter_group(step, "Encrypted is")
    boxes = group.xpath(".//label/input[@type='checkbox'][@name='cf_encrypted']")
    assert [(box.get("value"), "checked" in box.attrib, text(box.getparent())) for box in boxes] == [
        ("no", True, "Not ticked"), ("yes", False, "Ticked")]
    assert document_fromstring(admin_client.get("/assets").text).xpath("//*[@id='fb-f-cf_managed']")


def test_an_unknown_field_or_value_pauses_the_list(admin_client: TestClient, filter_data):
    assert _tags(admin_client.get("/assets", params={"cf_rack": "A1"}).text) == {filter_data[0].asset_tag}
    for key, value in (("rack", "A9"), ("rack", "bogus"), ("managed", "sometimes"),
                       ("encrypted", "maybe"), ("nofield", "A1")):
        response = admin_client.get("/assets", params={"cf_" + key: value})
        assert response.status_code == 200 and "View paused" in response.text
        assert not _tags(response.text)


def test_pager_and_export_links_keep_the_custom_filters(admin_client: TestClient, db, filter_data, make_asset):
    a1, _a2, _plain = filter_data
    for index in range(50):  # more than one page of Rack A1 assets
        make_asset(name=f"Extra {index}", attributes={"custom": {"rack": "A1"}})
    page = admin_client.get("/assets", params={"cf_rack": "A1", "sort": "name"}).text
    doc = document_fromstring(page)
    links = doc.xpath("//a[starts-with(@href, '/assets?')]/@href")
    hrefs = [url for url in links if "page=2" in url]
    assert any(parse_qs(urlsplit(url).query).get("page") == ["2"] for url in hrefs)
    export = doc.xpath("//a[starts-with(@href, '/export/assets.csv?')]/@href")
    assert export
    for url in hrefs + export:
        assert "cf_rack=A1" in url and parse_qs(urlsplit(url).query).get("cf_rack") == ["A1"]
    second = admin_client.get("/assets", params={"cf_rack": "A1", "sort": "name", "page": "2"}).text
    assert _tags(second) == {a1.asset_tag}  # page 2 keeps the filter: only Rack A1 remains


def test_export_honours_the_custom_filter(admin_client: TestClient, filter_data):
    a1, a2, plain = filter_data
    rows = _csv_rows(admin_client.get("/export/assets.csv", params={"cf_rack": "A1"}))
    assert {row[0] for row in rows[1:]} == {a1.asset_tag}
    rows = _csv_rows(admin_client.get("/export/assets.csv", params={"cf_encrypted": "no"}))
    assert {row[0] for row in rows[1:]} == {a2.asset_tag, plain.asset_tag}
    refused = admin_client.get("/export/assets.csv", params={"cf_rack": "nope"})
    assert refused.status_code == 400 and not _tags(refused.text)
