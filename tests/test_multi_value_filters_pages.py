"""The asset list's filter builder (docs/FILTER-BUILDER-SPEC.md, reading of the 2.33.0 panel tests): the
value steps, the chips, the export link, the help pages, and the list, export and API agreeing on a query
with several values.

Each filter is built with Add filter: a field, how to compare, then the values as tick boxes. Nothing chosen
means any; several values of one filter match any of them and different filters must all match. The data
below is the same six-asset shape as the foundation tests.
"""
from __future__ import annotations

import csv
import html
import io
import re
from pathlib import Path
from urllib.parse import quote
from datetime import date

import pytest
from lxml.html import document_fromstring

from app.models import SourceRecord, User, utcnow
from app.platform.services import entitlements
from app.register.services import custom_fields
from tests.html_query import asset_tags, one, text
from tests.test_filter_builder_pages import _choices, _chips as _builder_chips, _current_view, _values_form

_n = [0]


def _sign_in(app, user):
    from fastapi.testclient import TestClient

    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _viewer(app, db):
    _n[0] += 1
    user = User(email=f"panelviewer{_n[0]}@example.test", display_name="Panel viewer", role="viewer",
                is_active=True)
    db.add(user)
    db.commit()
    return _sign_in(app, user)


def _tier_field(db):
    field = custom_fields.add(db, "Tier", "choice", [], False, "", ["Gold", "Silver", "Bronze"],
                              "admin@example.test", key="tier")
    db.commit()
    return field


@pytest.fixture()
def estate(db, make_asset):
    """Six assets that differ on every filter, two owners, a tier field and tool sightings."""
    _tier_field(db)
    ann = User(email="ann@example.test", display_name="Ann", role="viewer", is_active=True)
    bob = User(email="bob@example.test", display_name="Bob", role="viewer", is_active=True)
    db.add_all([ann, bob])
    db.commit()
    a = make_asset(name="laptop-a", category="hardware", subtype="Laptop", lifecycle_stage="in_use", owner_id=ann.id,
                   classification="Internal", source="intune", department="Sales",
                   attributes={"custom": {"tier": "Gold"}})
    b = make_asset(name="server-b", category="hardware", subtype="Server", lifecycle_stage="in_use", owner_id=bob.id,
                   classification="Confidential", source="manual", department="IT", next_review=date(2020, 1, 1),
                   attributes={"custom": {"tier": "Silver"}})
    c = make_asset(name="vm-c", category="hardware", subtype="Virtual machine", lifecycle_stage="in_stock",
                   owner_group="Infra", classification="Internal", source="vcenter", department="IT",
                   attributes={"custom": {"tier": "Bronze"}})
    d = make_asset(name="app-d", category="software", subtype="SaaS", lifecycle_stage="retired",
                   classification="Public", source="manual", department="Sales")
    e = make_asset(name="switch-e", category="hardware", subtype="Network device", lifecycle_stage="in_use",
                   classification="", source="manual", department="")
    f = make_asset(name="phone-f", category="hardware", subtype="Phone", lifecycle_stage="planned",
                   owner_id=ann.id, classification="Internal", source="intune", department="Ops")
    now = utcnow()
    for asset, kind in ((a, "intune"), (a, "defender"), (b, "tenable"), (c, "vcenter"), (c, "tenable"), (f, "intune")):
        db.add(SourceRecord(source=kind, external_id=f"{kind}-{asset.id}", asset_id=asset.id, synced_at=now))
    db.commit()
    return {"ann": str(ann.id), "bob": str(bob.id),
            **{k: v.asset_tag for k, v in dict(a=a, b=b, c=c, d=d, e=e, f=f).items()}}


@pytest.fixture()
def viewer(app, db):
    return _viewer(app, db)


# the nine filter fields whose values are tick boxes, by query parameter
_FIELDS = ("category", "subtype", "stage", "owner", "classification", "source", "department", "filter", "cf_tier")


def _step(client, field: str, op: str = "is", extra: str = "") -> str:
    """Open a field's values step over a query: the plain-HTML way the builder asks for values."""
    return client.get(f"/assets?{extra}{'&' if extra else ''}fb={field}&fbop={op}").text


def _boxes(page: str, name: str) -> list[tuple[str, bool, str]]:
    """(value, ticked, label) for every tick box of one filter, in page order."""
    return [(box.get("value"), "checked" in box.attrib, text(box.getparent()))
            for box in _choices(_values_form(page)) if box.get("name") == name]


def _values(page: str, name: str) -> dict[str, bool]:
    return {value: ticked for value, ticked, _ in _boxes(page, name)}


def _tags(page: str) -> set[str]:
    return set(asset_tags(page))


def _chips(page):
    chips = _builder_chips(page)
    assert all(chip["edit"] for chip in chips), "Expected editable filter chips"
    return chips


# ------------------------------------------------------------------ the values steps open for everyone
def test_each_field_offers_a_step_of_tick_boxes(viewer, estate):
    for name in _FIELDS:
        assert _boxes(_step(viewer, name), name), f"no tick boxes in the {name} step"


def test_the_step_foot_sits_under_the_values_with_apply(estate, admin_client):
    page = _step(admin_client, "subtype", extra="subtype=Laptop&")
    foot = one(_values_form(page).find_class("add-filter__foot"), "values footer")
    assert any(text(button) == "Apply" for button in foot.xpath(".//button[@type='submit']"))
    assert "Clear every value and apply to remove this filter." in page


def test_the_field_list_scrolls_when_it_is_long():
    """Subtype, Owner and Department used to scroll inside long groups; now the whole field list does."""
    css = (Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    block = re.search(r"\.fb-fields\s*\{[^}]*\}", css)
    assert block is not None, "no .fb-fields rule in the stylesheet"
    assert "max-height" in block.group(0) and "overflow-y: auto" in block.group(0)


def test_there_is_no_any_choice(estate, admin_client):
    for name in _FIELDS:
        assert "" not in _values(_step(admin_client, name), name), f"{name} offers an empty (any) box"
    options = document_fromstring(admin_client.get("/assets").text).xpath("//option[@value='']")
    assert "Any" not in map(text, options)


def test_sorting_stays_on_the_table_headers(estate, admin_client):
    page = admin_client.get("/assets").text
    doc = document_fromstring(page)
    table = one(doc.find_class("list--assets"), "assets table")
    assert sum("sort" in a.classes for a in table.xpath("./thead//th//a[@href]")) >= 4
    # The grouped controls also have result actions. Only the original builder carries the Sort menu.
    menu = one(doc.find_class("sort-view"), "Sort menu")
    assert any("result__actions" in area.classes for area in menu.iterancestors())
    assert menu.xpath(".//select[@id='f-sort'][@name='sort']")
    assert menu.xpath(".//select[@id='f-dir'][@name='dir']")
    panel = one(doc.find_class("add-filter__panel"), "Add filter panel")
    assert "menu__list" in panel.classes and panel.xpath("ancestor::details[@data-builder-menu]")
    assert menu in panel.xpath("following::*")


# ------------------------------------------------------------------ ticked state follows the query
def test_two_values_of_one_filter_are_ticked(estate, admin_client):
    values = _values(_step(admin_client, "stage", extra="stage=in_use&stage=planned&"), "stage")
    assert values["in_use"] and values["planned"]
    assert not values["retired"] and not values["in_stock"]


def test_a_second_filter_adds_one_ticked_box(estate, admin_client):
    extra = "stage=in_use&stage=planned&classification=Internal&"
    assert _values(_step(admin_client, "classification", extra=extra), "classification")["Internal"]
    assert not _values(_step(admin_client, "classification", extra=extra), "classification")["Confidential"]
    stage = _values(_step(admin_client, "stage", extra=extra), "stage")
    assert stage["in_use"] and stage["planned"]


def test_no_owner_is_the_first_box_of_the_owner_step(estate, admin_client):
    owner = _boxes(_step(admin_client, "owner"), "owner")
    assert owner[0][0] == "none" and owner[0][2] == "No owner"


def test_the_no_owner_box_is_ticked_when_chosen(estate, admin_client):
    assert _values(_step(admin_client, "owner", extra="owner=none&"), "owner")["none"]


def test_owner_boxes_are_ticked_for_the_chosen_people(estate, admin_client):
    extra = f"owner={estate['ann']}&owner={estate['bob']}&"
    values = _values(_step(admin_client, "owner", extra=extra), "owner")
    assert values[estate["ann"]] and values[estate["bob"]]
    assert not values["none"]


def test_custom_field_boxes_follow_two_chosen_values(estate, admin_client):
    values = _values(_step(admin_client, "cf_tier", extra="cf_tier=Gold&cf_tier=Silver&"), "cf_tier")
    assert values["Gold"] and values["Silver"] and not values["Bronze"]


def test_the_quick_filter_step_is_ticked_by_its_query(estate, admin_client):
    values = _values(_step(admin_client, "filter", extra="filter=no_owner&"), "filter")
    assert values.get("no_owner"), "the chosen quick filter must come ticked"


def test_classification_and_source_steps(estate, admin_client):
    extra = "classification=Internal&classification=Public&source=manual&"
    cls = _values(_step(admin_client, "classification", extra=extra), "classification")
    assert cls["Internal"] and cls["Public"]
    src = _values(_step(admin_client, "source", extra=extra), "source")
    assert src["manual"] and not src["intune"]


# ------------------------------------------------------------------ subtype and department steps
def test_subtype_step_lists_the_subtypes_in_use(estate, admin_client):
    values = _values(_step(admin_client, "subtype"), "subtype")
    assert {"Laptop", "Server", "Phone", "SaaS"} <= set(values)
    assert not any(values.values())


def test_subtype_step_keeps_a_chosen_value_that_is_not_in_use(estate, admin_client):
    values = _values(_step(admin_client, "subtype", extra="subtype=Tablet&"), "subtype")
    assert values.get("Tablet"), "a chosen subtype must stay listed, ticked"


def test_department_step_lists_the_departments_in_use(estate, admin_client):
    values = _values(_step(admin_client, "department"), "department")
    assert {"Sales", "IT", "Ops"} <= set(values)


def test_department_step_keeps_a_chosen_value_that_is_not_in_use(estate, admin_client):
    values = _values(_step(admin_client, "department", extra="department=Facilities&"), "department")
    assert values.get("Facilities"), "a chosen department must stay listed, ticked"


def test_an_empty_department_step_says_so(admin_client):
    page = _step(admin_client, "department")
    assert _boxes(page, "department") == []
    assert "Nothing to choose from yet." in page


# ------------------------------------------------------------------ chips
def test_one_chip_per_filter_names_every_value(estate, admin_client):
    page = admin_client.get("/assets?subtype=Laptop&subtype=Server").text
    subtypes = [c for c in _chips(page) if c["span"] == "Subtype is"]
    assert len(subtypes) == 1, "one filter must be one chip"
    assert sorted(subtypes[0]["value"].split(" or ")) == ["Laptop", "Server"]


def test_each_chip_removes_its_whole_filter_and_keeps_the_others(estate, admin_client):
    page = admin_client.get("/assets?subtype=Laptop&subtype=Server&stage=in_use").text
    sub = next(c for c in _chips(page) if c["span"] == "Subtype is")
    assert "subtype=" not in sub["remove"]
    assert "stage=in_use" in sub["remove"]
    after = admin_client.get(sub["remove"]).text
    assert _tags(after) == {estate["a"], estate["b"], estate["e"]}  # stage=in_use remains
    assert not any(c["span"] == "Subtype is" for c in _chips(after))


def test_chip_sentences_read_as_filter_names(estate, admin_client):
    page = admin_client.get("/assets?subtype=Laptop&stage=in_use&department=IT").text
    sentences = sorted(c["sentence"] for c in _chips(page))
    assert sentences == ["Department is IT", "Lifecycle stage is In use", "Subtype is Laptop"]


# ------------------------------------------------------------------ links and saved views
def test_export_link_carries_every_repeated_pair(estate, admin_client):
    page = admin_client.get("/assets?stage=in_use&stage=planned").text
    assert 'href="/export/assets.csv?stage=in_use&amp;stage=planned"' in page


def test_a_saved_view_with_two_values_opens_and_is_marked_current(estate, admin_client):
    saved = admin_client.post("/assets/saved-filters",
                              data={"csrf_token": admin_client.csrf_token, "name": "Two stages",
                                    "query": "stage=in_use&stage=planned"})
    assert saved.status_code == 303
    page = admin_client.get("/assets?stage=in_use&stage=planned").text
    marked = _current_view(page, "stage=planned&stage=in_use", "Two stages")
    assert marked.xpath("./*[1][self::svg]/use") and not (marked.text or "").strip()
    assert _tags(page) == {estate["a"], estate["b"], estate["e"], estate["f"]}


# ------------------------------------------------------------------ escaping
def _assert_escaped_choice(step, name, escaped):
    # Mark only exact source matches. A differently encoded label can have the same parsed text.
    marked = step.replace(escaped, "escaped choice")
    for page, expected in ((step, html.unescape(escaped)), (marked, "escaped choice")):
        boxes = _choices(_values_form(page))
        box = one([b for b in boxes if b.get("id") == "fb-v-1-1"], name)
        assert box.get("name") == name and "checked" in box.attrib
        assert box.get("value") == text(box.getparent()) == expected


def test_a_department_value_holding_script_tags_is_escaped(estate, admin_client):
    page = admin_client.get("/assets?department=%3Cscript%3Ealert%3C%2Fscript%3E").text
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert&lt;/script&gt;" in page
    step = admin_client.get("/assets?department=%3Cscript%3Ealert%3C%2Fscript%3E&fb=department&fbop=is").text
    _assert_escaped_choice(step, "department", "&lt;script&gt;alert&lt;/script&gt;")


def test_a_subtype_value_holding_script_tags_is_escaped(estate, admin_client):
    page = admin_client.get("/assets?subtype=%3Cscript%3Eboom%3C%2Fscript%3E").text
    assert "<script>boom" not in page
    assert "&lt;script&gt;boom&lt;/script&gt;" in page
    step = admin_client.get("/assets?subtype=%3Cscript%3Eboom%3C%2Fscript%3E&fb=subtype&fbop=is").text
    _assert_escaped_choice(step, "subtype", "&lt;script&gt;boom&lt;/script&gt;")


def test_labels_come_from_the_escaped_context(estate, admin_client):
    odd = "Sales & <b>Ops</b>"
    page = admin_client.get(f"/assets?department={quote(odd)}").text
    assert "<b>Ops</b>" not in page
    assert "&lt;b&gt;Ops&lt;/b&gt;" in page


# ------------------------------------------------------------------ ids and labels
def test_every_tick_box_has_its_own_id_and_label(estate, admin_client):
    total = 0
    for name in _FIELDS:
        found = _choices(_values_form(_step(admin_client, name)))
        total += len(found)
        ids = [box.get("id") for box in found]
        assert len(ids) == len(set(ids)), f"tick box ids must be unique within the {name} step"
    assert total > 20


def test_labels_wrap_their_own_input(estate, admin_client):
    for name in _FIELDS:
        page = _step(admin_client, name)
        # Only the builder's tick boxes: the list's own row selection boxes (#266) carry no fb-v- id.
        ids = document_fromstring(page).xpath("//input[@type='checkbox'][starts-with(@id, 'fb-v-')]/@id")
        assert [box.get("id") for box in _choices(_values_form(page))] == ids


# ------------------------------------------------------------------ seen by through the builder
def test_the_seen_by_step_offers_every_tool(estate, admin_client):
    page = _step(admin_client, "seen_by")
    choices = _boxes(page, "seen_by_any")
    assert ("intune", False, "Intune") in choices
    assert ("snow", False, "Snow License Manager") in choices
    assert not document_fromstring(page).xpath("//*[@name='not_seen_by']")


def test_the_seen_by_is_not_step_offers_every_tool_too(estate, admin_client):
    page = _step(admin_client, "seen_by", op="is_not")
    choices = _boxes(page, "not_seen_by")
    assert ("intune", False, "Intune") in choices
    assert ("snow", False, "Snow License Manager") in choices
    assert not document_fromstring(page).xpath("//*[@name='seen_by_any']")


def test_the_seen_by_step_ticks_the_tools_in_the_query(estate, admin_client):
    values = _values(_step(admin_client, "seen_by", extra="seen_by_any=vcenter&seen_by_any=tenable&"), "seen_by_any")
    assert values["vcenter"] and values["tenable"]
    assert not values["intune"]


def test_seen_by_still_filters_the_list(estate, admin_client):
    assert _tags(admin_client.get("/assets?seen_by=intune").text) == {estate["a"], estate["f"]}
    assert _tags(admin_client.get("/assets?not_seen_by=intune").text) == {estate["b"], estate["c"], estate["d"],
                                                                          estate["e"]}


# ------------------------------------------------------------------ the list itself
def test_two_values_widen_and_a_second_filter_narrows(estate, admin_client):
    assert _tags(admin_client.get("/assets?stage=in_use&stage=planned").text) == {estate["a"], estate["b"],
                                                                                   estate["e"], estate["f"]}
    assert _tags(admin_client.get("/assets?stage=in_use&stage=planned&subtype=Server").text) == {estate["b"]}


def test_list_export_and_api_agree_on_a_two_value_query(estate, admin_client):
    query = "?subtype=Laptop&subtype=Server&stage=in_use"
    expected = {estate["a"], estate["b"]}
    assert _tags(admin_client.get(f"/assets{query}").text) == expected
    export = admin_client.get(f"/export/assets.csv{query}")
    assert export.status_code == 200
    rows = list(csv.DictReader(io.StringIO(export.text.lstrip("\ufeff"))))
    assert {row["asset_tag"] for row in rows} == expected
    api = admin_client.get(f"/api/v1/assets{query}")
    assert api.status_code == 200
    assert {item["asset_tag"] for item in api.json()["items"]} == expected


# ------------------------------------------------------------------ help pages
def _help_section(page, title):
    heading = one([h for h in document_fromstring(page).iter("h2") if text(h) == title], title)
    section = heading.getparent()
    assert section.tag == "section" and "hsec" in section.classes
    assert section.xpath("./*[1]") == [heading] and section.xpath(".//h2") == [heading]
    return text(section)


def test_help_getting_started_has_the_filtering_section(admin_client):
    page = admin_client.get("/help/getting-started").text
    title = "Lists, filters and saved views"
    section = _help_section(page, title)
    saved = "Filters made before the grouped filter keep the rules they were made with"
    assert saved in section and section.index("Add a filter") < section.index(saved)
    assert text(document_fromstring(page)).count(saved) == 1


def test_help_filtering_section_explains_any_of_them_and_all_of_them(admin_client):
    page = admin_client.get("/help/getting-started").text
    section = _help_section(page, "Lists, filters and saved views")
    assert "set to All (every condition must match" in section
    assert "or Any (one or more must match" in section
    assert "is any of" in section
    api = _help_section(page, "Filtering, exporting and the API")
    assert "stage=in_use&stage=in_stock" in api
    # Require the escaped spelling in this section even if another section repeats the example.
    without_example = page.replace("stage=in_use&amp;stage=in_stock", "")
    assert "stage=in_use&stage=in_stock" not in _help_section(without_example, "Filtering, exporting and the API")
    assert "CSV export" in api
    assert ("alert" in api) is entitlements.current(admin_client.app).can_read("intelligence")  # #1006


def test_help_filtering_section_explains_seen_by(admin_client):
    section = _help_section(admin_client.get("/help/getting-started").text, "Filtering, exporting and the API")
    assert "Seen by is lists the assets any of the chosen tools sees" in section
    assert "Seen by is not lists the assets none of them sees" in section
    assert "Seen by is all of" in section  # the older all-of link still reads as it was


def test_help_filtering_section_is_plain_wording(admin_client):
    page = admin_client.get("/help/getting-started").text
    section = _help_section(page, "Lists, filters and saved views") + _help_section(page, "Filtering, exporting and the API")
    for banned in ("\u2014", "\u2013", "!", ";"):
        assert banned not in section, f"banned character in the help section: {banned}"


def test_help_connectors_says_what_several_tools_mean(admin_client):
    page = admin_client.get("/help/connectors").text
    section = _help_section(page, "Which tools see each asset")
    assert "Seen by is lists the assets any of the chosen tools sees" in section
    assert "Seen by is not the assets none of them sees" in section
    for banned in ("\u2014", "\u2013", "!"):
        assert banned not in section


def test_chosen_values_are_tickd_and_come_first_where_the_list_is_open_ended(estate, admin_client):
    """Owner, Subtype and Department can list many values; chosen ones are ticked, and on an open-ended
    list they are listed first, so they are never hidden. The Subtype step is grouped by category, and
    its ticked values stay inside their group, in the register's own subtype order."""
    extra = f"subtype=Server&subtype=Phone&department=Sales&owner={estate['bob']}&"
    subtypes = _boxes(_step(admin_client, "subtype", extra=extra), "subtype")
    assert ("Server", True, "Server") in subtypes and ("Phone", True, "Phone") in subtypes
    assert any(value == "Dataset" and not ticked for value, ticked, _l in subtypes)  # unused registry subtypes too
    departments = [value for value, _t, _l in _boxes(_step(admin_client, "department", extra=extra), "department")]
    assert departments[0] == "Sales"
    owners = [(value, ticked) for value, ticked, _l in _boxes(_step(admin_client, "owner", extra=extra), "owner")]
    assert owners[0] == (estate["bob"], True)
    assert "none" in [value for value, _t in owners]  # No owner stays offered
