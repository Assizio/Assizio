"""Forms (2.27.0): errors that name their field stay sentences for every existing caller, and the asset form shows
each one next to its field as well as in the summary, with aria-invalid on the field.

Core's tests. Those that need ee/ are in ee/tests/test_form_errors.py.
"""

from __future__ import annotations

import json

from lxml.html import HtmlElement, document_fromstring

from app.models import Asset
from app.platform.services.form_errors import FieldError, field_of, fields, for_field, mark
from tests.html_query import one, text  # noqa: F401


def _summary(doc: HtmlElement) -> HtmlElement:
    summary = one(doc.xpath("//*[@id='form-errors']"), "error summary")
    assert "errors" in summary.classes and summary.get("role") == "alert" and summary.get("tabindex") == "-1"
    return summary


def _assert_error(doc: HtmlElement, field: str, sentence: str, *, name=None, error_key=None):
    control = one(doc.xpath("//*[@id=$field]", field=field), field)
    assert control.get("name") == (name or field)
    error_id = f"err-{error_key or field}"
    assert control.get("aria-invalid") == "true" and control.get("aria-describedby") == error_id
    error = one(doc.xpath("//*[@id=$key]", key=error_id), error_id)
    assert error.tag == "p" and "field-error" in error.classes and text(error) == sentence
    link = one(_summary(doc).xpath(".//a[@href=$target]", target=f"#{field}"), field)
    assert text(link) == sentence


def test_a_field_error_is_its_sentence():
    e = FieldError("Name is required.", "name")
    assert e == "Name is required." and str(e) == "Name is required." and e.field == "name"
    assert "Name is required." in [e]
    assert json.dumps([e]) == '["Name is required."]'
    assert f"{e}" == "Name is required."


def test_plain_sentences_have_no_field():
    errors = ["Something went wrong.", FieldError("Name is required.", "name"), FieldError("Too long.", "name"),
              FieldError("Pick one.", "category"), FieldError("Whole form.")]
    assert field_of(errors[0]) is None and field_of(errors[4]) is None
    assert for_field(errors, "name") == ["Name is required.", "Too long."]
    assert for_field(errors, "missing") == []
    assert fields(errors) == {"name", "category"}


def test_mark_names_only_what_a_helper_added():
    errors = ["Earlier.", FieldError("Keep me.", "name")]
    start = len(errors)
    errors += ["Owner must be an active person.", FieldError("Already named.", "other")]
    mark(errors, start, "owner_id")
    assert [field_of(e) for e in errors] == [None, "name", "owner_id", "other"]
    assert errors[2] == "Owner must be an active person."


def test_the_asset_form_puts_each_error_next_to_its_field(admin_client, db):
    before = db.query(Asset).count()
    response = admin_client.post("/assets/new", data={
        "csrf_token": admin_client.csrf_token, "name": "   ", "category": "hardware", "lifecycle_stage": "in_use",
        "purchase_cost": "-5", "currency": "GBP", "warranty_start": "2026-05-01", "warranty_end": "2026-01-01",
    })
    assert response.status_code == 200 and db.query(Asset).count() == before
    doc = document_fromstring(response.text)
    _assert_error(doc, "name", "Name is required.")
    assert doc.xpath("//input[@id='name'][@type='text']")
    _assert_error(doc, "warranty_end", "Warranty end must be on or after the warranty start.")
    cost = one(doc.xpath("//input[@id='purchase_cost'][@name='purchase_cost']"), "purchase cost")
    assert cost.get("aria-invalid") == "true" and cost.get("aria-describedby") == "err-purchase_cost"
    # Fields without an error carry neither mark.
    serial = one(doc.xpath("//input[@id='serial_number'][@name='serial_number']"), "serial number")
    assert "aria-invalid" not in serial.attrib and not doc.xpath("//*[@id='err-serial_number']")


def test_a_clean_asset_form_has_no_error_marks(admin_client):
    doc = document_fromstring(admin_client.get("/assets/new").text)
    assert not doc.xpath("//*[@aria-invalid='true' or @id='form-errors']")
    assert not any("field-error" in node.classes for node in doc.iter("*"))


def test_the_contract_form_puts_each_error_next_to_its_field(admin_client, db):
    from tests.test_contracts import valid_contract_form

    form = {**valid_contract_form(), "name": "", "notice_days": "-1", "annual_cost": "-2.5",
            "csrf_token": admin_client.csrf_token}
    doc = document_fromstring(admin_client.post("/contracts/new", data=form).text)
    for field, sentence in (("name", "Name is required."), ("notice_days", "Notice days must be zero or more."),
                            ("annual_cost", "Annual cost must be zero or more.")):
        _assert_error(doc, field, sentence)
    reference = one(doc.xpath("//input[@id='reference'][@name='reference']"), "reference")
    assert "aria-invalid" not in reference.attrib


def test_the_request_form_marks_its_fields_and_review_stages(admin_client):
    page = admin_client.post("/requests/new", data={
        "csrf_token": admin_client.csrf_token, "application_name": "Visio Plan 2", "decision": "approved",
        "fs_ticket": "not a ticket", "review_secops_date": "someday", "currency": "GBP",
    }).text
    doc = document_fromstring(page)
    _assert_error(doc, "fs_ticket", "Service desk ticket must look like SR-12345 or INC0012345.")
    review = one(doc.xpath("//*[@id='err-review_secops_date']"), "SecOps date error")
    assert text(review).startswith("SecOps threat and security review: date must be a date in YYYY-MM-DD format")
    _assert_error(doc, "review_secops_date", text(review))


def test_a_required_custom_field_is_marked_on_the_asset_form(admin_client, db):
    from app.models import CustomField

    db.add(CustomField(key="cost_centre", label="Cost centre", type="text", categories=["hardware"], required=True))
    db.commit()
    page = admin_client.post("/assets/new", data={
        "csrf_token": admin_client.csrf_token, "name": "Laptop", "category": "hardware", "lifecycle_stage": "in_use",
        "currency": "GBP", "classification": "",
    }).text
    _assert_error(document_fromstring(page), "custom-cost_centre", "Cost centre is required.",
                  name="custom_cost_centre")


# ---- 2.27.0, second part: the admin forms, the email wording, the integration form and the layout ----

def test_keyed_names_a_field_by_the_opening_words():
    from app.platform.services.form_errors import keyed

    openings = (("Label", "label"), ("A category called", "label"), ("Tag prefix", "tag_prefix"))
    assert keyed("Label is required.", openings).field == "label"
    assert keyed("A category called 'X' already exists.", openings) == "A category called 'X' already exists."
    assert field_of(keyed("At least one category must stay available.", openings)) is None


def test_the_category_form_marks_the_label(admin_client):
    page = admin_client.post("/admin/categories/hardware/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "", "tag_prefix": "HW", "subtypes": "",
        "confirm_every_months": "",
    }).text
    _assert_error(document_fromstring(page), "label", "Label is required.")


def test_the_category_form_marks_the_review_months(admin_client):
    page = admin_client.post("/admin/categories/hardware/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "Hardware", "tag_prefix": "HW", "subtypes": "",
        "confirm_every_months": "0",
    }).text
    _assert_error(document_fromstring(page), "confirm_every_months",
                  "Confirm every (months) must be a whole number of months from 1 to 60.")


def test_the_classification_form_marks_the_name(admin_client, db):
    from app.models import ClassificationLevel

    level = db.query(ClassificationLevel).order_by(ClassificationLevel.id).first()
    page = admin_client.post(f"/admin/classification/{level.id}/edit", data={
        "csrf_token": admin_client.csrf_token, "name": "", "description": ""}).text
    _assert_error(document_fromstring(page), "name", "Name is required.")


def test_the_custom_field_form_marks_the_label(admin_client, db):
    from app.models import CustomField

    db.add(CustomField(key="rack", label="Rack position", type="text", categories=["hardware"]))
    db.commit()
    page = admin_client.post("/admin/fields/rack/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "", "help_text": ""}).text
    _assert_error(document_fromstring(page), "label", "Label is required.")


def test_the_email_wording_form_marks_the_subject_and_keeps_form_wide_errors_in_the_summary(admin_client):
    page = admin_client.post("/admin/email/templates/invitation", data={
        "csrf_token": admin_client.csrf_token, "subject": "", "body": "Hello {{ not_a_placeholder }}"}).text
    doc = document_fromstring(page)
    _assert_error(doc, "subject", "The subject cannot be empty.")
    assert any(text(item).startswith("Unknown placeholders: {{ not_a_placeholder }}.")
               for item in _summary(doc).xpath(".//li[not(.//a)]"))
    body = one(doc.xpath("//textarea[@id='body']"), "email body")
    assert body.get("aria-invalid") != "true"
