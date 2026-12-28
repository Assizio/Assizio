"""Seeded DDR-003 example. Run the separate c1/browser.py matrix explicitly."""
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from tests.html_query import assert_section_purposes, legend_texts, one, text

EXAMPLE = Path(__file__).parent / "fixtures/ui_components/c1/stock_count.html"
HTML = EXAMPLE.read_text(encoding="utf-8")


@pytest.fixture
def form():
    return one(document_fromstring(HTML).xpath("//form"), "stock count")


def test_native_example_is_inert_and_sections_have_purposes(form):
    assert_section_purposes(HTML)
    assert legend_texts(HTML) == ["Stock count", "Checks", "Counting method", "Follow-up", "Previous shift"]
    assert form.get("enctype") == "multipart/form-data" and form.get("method") == "post"
    assert "action" not in form.attrib
    for el in form.getroottree().iter():
        assert el.tag in {"html", "body", "form", "fieldset", "legend", "p", "div",
                          "label", "input", "select", "option", "textarea"}
        assert all(not attr.startswith("on") and attr not in {"style", "formaction", "tabindex"}
                   for attr in el.attrib)
        if el.tag == "input":
            assert el.get("type") not in {"submit", "button", "image", "reset", "hidden"}


def test_each_field_has_a_unique_label_and_name(form):
    ids = form.xpath(".//@id")
    assert len(ids) == len(set(ids))
    controls = form.xpath(".//input | .//select | .//textarea")
    assert len(controls) == len(form.xpath(".//label"))
    for field in controls:
        key = field.get("id")
        assert key and key.startswith("c1-") and field.get("name")
        assert text(one(form.xpath(".//label[@for=$key]", key=key), key))


def test_ordinary_and_small_fields_include_the_omitted_type(form):
    fields = {el.get("name"): el for el in form.xpath("./fieldset[1]//input")}
    assert {name: field.get("type") for name, field in fields.items()} == {
        "site": None, "room": "text", "day": "date", "total": "number", "url": "url",
        "email": "email", "search": "search", "bin": None, "sheet": "file",
        "previous": None, "archive": "file",
    }
    assert fields["site"].value == fields["room"].value == "North store"
    assert not fields["search"].value and fields["search"].get("placeholder")
    assert fields["day"].value == "2026-12-13"
    assert fields["sheet"].get("accept") == ".csv" and "disabled" not in fields["sheet"].attrib
    assert "disabled" in fields["archive"].attrib and "disabled" in fields["previous"].attrib
    assert form.xpath('.//*[@class="small"]/@name') == ["bin", "unit"]


def test_native_rows_and_selection(form):
    note = one(form.xpath(".//textarea[@name='note']"), "notes")
    assert note.get("rows") == "4" and text(note)
    shelves = one(form.xpath(".//select[@multiple]"), "shelves")
    assert shelves.get("size") == "4" and len(shelves) > 4
    assert shelves.xpath("./option[@selected]/text()") == ["A1", "B1"]
    aisle = one(form.xpath(".//select[@name='aisle']"), "aisle")
    assert "multiple" not in aisle.attrib and max(map(len, aisle.xpath("./option/text()"))) > 50


@pytest.mark.parametrize("kind", ["radio", "checkbox"])
def test_choices_cover_both_values_and_disabled_states(form, kind):
    choices = form.xpath(".//input[@type=$kind]", kind=kind)
    states = {(bool(el.xpath("self::*[@disabled] | ancestor::fieldset[@disabled]")), "checked" in el.attrib)
              for el in choices}
    assert states == {(False, True), (False, False), (True, True), (True, False)}
    if kind == "radio":
        for group, checked in (("method", ["manual"]), ("repeat", []), ("shift", ["am"])):
            options = form.xpath(".//input[@name=$group]", group=group)
            assert len({el.get("value") for el in options}) == len(options) >= 2
            assert [el.get("value") for el in options if "checked" in el.attrib] == checked


def test_invalid_fields_have_required_state_and_matching_recovery_text(form):
    errors = form.xpath('.//*[@aria-invalid="true"]')
    assert [el.get("name") for el in errors] == ["email", "signed", "repeat", "repeat"]
    for field in errors:
        name = field.get("name")
        assert "required" in field.attrib and "disabled" not in field.attrib
        refs = field.get("aria-describedby").split()
        assert refs == (["c1-help"] if name == "email" else []) + [f"c1-{name}-error"]
        for ref in refs:
            message = one(form.xpath(".//*[@id=$ref]", ref=ref), ref)
            assert text(message) and ("help" if ref == "c1-help" else "field-error") in message.classes
            assert message.xpath("ancestor::fieldset") == field.xpath("ancestor::fieldset")
