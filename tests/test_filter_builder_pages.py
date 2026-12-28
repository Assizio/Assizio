"""The filter builder's pages (2.39.0, issue 244): the field list, operator steps, values forms, chips and
walks on the asset, contract and software request lists, without script.

The routes and services already parse and apply every filter; these tests pin the markup app.js hooks onto,
and walk each step as a browser without script would: follow the field link, then an operator link, then submit
the values form as a GET.
"""
from __future__ import annotations

import html
import re
from datetime import date, timedelta
from urllib.parse import parse_qsl, quote, urlparse

from lxml.html import document_fromstring

from app.models import SoftwareRequest, SourceRecord, Supplier, User, utcnow
from app.connectors.services import sightings
from tests.html_query import filter_group, legend_texts, one, text

_n = [0]


def _sign_in(app, user):
    from fastapi.testclient import TestClient

    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _user(db, role="viewer", active=True):
    _n[0] += 1
    user = User(email=f"fb{role}{_n[0]}@example.test", display_name=f"Fb {role.title()} {_n[0]}", role=role,
                is_active=active)
    db.add(user)
    db.commit()
    return user


def _page(client, url):
    r = client.get(url)
    assert r.status_code == 200, f"{url} -> {r.status_code}"
    return r.text


def _builder(page):
    # The grouped list controls also have a search form and a result line.
    return one(document_fromstring(page).xpath("//*[@data-builder]"), "filter builder")


def _menu(page):
    menu = one(_builder(page).xpath(".//details[@data-builder-menu]"), "filter menu")
    assert {"menu", "add-filter"} <= set(menu.classes)
    return menu


def _open_step(page, title):
    menu = _menu(page)
    assert "open" in menu.attrib
    heading = one(menu.xpath(".//*[@id='fb-title']"), "step title")
    assert "add-filter__title" in heading.classes and text(heading) == title


def _field_links(page):
    links = _menu(page).xpath(".//a[@data-builder-field or starts-with(@id, 'fb-f-')]")
    for link in links:
        assert link.get("href") and re.fullmatch(r"fb-f-[a-z_0-9]+", link.get("id", ""))
    return links


def _field_href(page, key):
    return one([a for a in _field_links(page) if a.get("id") == f"fb-f-{key}"], key).get("href")


def _field_keys(page):
    return [a.get("id").removeprefix("fb-f-") for a in _field_links(page)]


def _group_labels(page):
    labels = _menu(page).find_class("fb-group__label")
    for label in labels:
        assert re.fullmatch(r"fb-g-\d+", label.get("id", ""))
        assert label.getparent().xpath("./ul[@aria-labelledby=$id]", id=label.get("id"))
    return list(map(text, labels))


def _ops(page):
    links = _menu(page).xpath(".//a[@data-builder-op]")
    assert all(a.get("href") and text(a) for a in links)
    return [(a.get("href"), text(a)) for a in links]


def _get_form(page, cls):
    form = one(_builder(page).find_class(cls), cls)
    assert form.tag == "form" and form.get("method") == "get" and "action" in form.attrib
    return form


def _values_form(page):
    form = _get_form(page, "fb-values")
    assert "data-builder-values" in form.attrib
    return form


def _choices(form):
    boxes = form.xpath(".//input[@type='checkbox']")
    for box in boxes:
        label = box.getparent()
        assert re.fullmatch(r"fb-v-\d+-\d+", box.get("id", ""))
        assert label.tag == "label" and label.get("for") == box.get("id") and text(label)
        assert label.xpath(".//input") == [box]
        assert re.fullmatch(r"[a-z0-9_]+", box.get("name", "")) and "value" in box.attrib
    return boxes


def _boxes(form):
    return [(box.get("name"), box.get("value"), "checked" in box.attrib) for box in _choices(form)]


def _hiddens(form):
    return [(field.attrib["name"], field.attrib["value"]) for field in form.xpath(".//input[@type='hidden']")]


def _search_form(page):
    return _get_form(page, "filterbar__form")


def _name_inputs(form):
    fields = form.xpath(".//input[@name='name_contains']")
    for i, field in enumerate(fields, 1):
        assert field.get("type") == "text" and field.get("maxlength") == "100"
        assert field.get("id") == ("fb-text" if i == len(fields) else f"fb-text-{i}")
    return [field.get("value") for field in fields]


def _chips(page):
    """Keep the field and value with their own edit and removal links, in display order."""
    chips = []
    for chip in _builder(page).find_class("fchip"):
        words = one(chip.find_class("fchip__text"), "filter sentence")
        parts = words.xpath("./*")
        assert len(parts) == 2, text(words)
        field, value = map(text, parts)
        sentence = f"{field} {value}"
        assert field and value and text(words) == sentence
        remove = one(chip.xpath(".//a[@data-chip-remove]"), "remove link")
        assert remove.get("href") and remove.get("aria-label") == f"Remove filter: {sentence}"
        assert words.xpath("following-sibling::*[1]") == [remove]
        if words.tag == "a":
            assert words.get("href") and words.get("aria-label") == f"Change filter: {sentence}"
        else:
            assert words.tag == "span" and not words.xpath(".//a | ancestor::a")
        chips.append({"span": field, "value": value, "sentence": sentence,
                      "edit": words.get("href"), "remove": remove.get("href")})
    return chips


def _chip(page, field):
    matches = [chip for chip in _chips(page) if chip["span"] == field]
    assert len(matches) == 1, (field, matches)
    return matches[0]


def _current_view(page, query, name):
    views = one([nav for nav in document_fromstring(page).iter("nav") if "views" in nav.classes], "saved views")
    link = one(views.xpath(".//a[@aria-current='page'][@href=$url]", url=f"/assets?{query}"), name)
    assert text(link) == name
    return link


def _record_ids(page, route, heading):
    """Read one detail link per row in the identity column, retaining duplicate records."""
    doc = document_fromstring(page)
    tables = doc.xpath("//*[@data-quick-views=$route]//table", route=route)
    pattern = re.compile(rf"/{route}/(\d+)")
    ids = []
    if tables:
        table = one(tables, route)
        headers = list(map(text, table.xpath("./thead/tr/th")))
        assert headers.count(heading) == 1, headers
        index = headers.index(heading)
        for row in table.xpath("./tbody/tr"):
            # DDR-018: card_cells adds phone-only cells after the columns; they have no heading.
            cells = [c for c in row.findall("td") if not {"card-chip", "card-summary"} & set(c.classes)]
            assert len(cells) == len(headers)
            link = one([a for a in cells[index].iter("a") if pattern.fullmatch(a.get("href", ""))], heading)
            ids.append(link.get("href").split("/")[-1])
    assert len(ids) == sum(bool(pattern.fullmatch(url)) for url in doc.xpath("//td//a/@href"))
    return ids


def _page_two_links(page, path):
    pager = one(document_fromstring(page).find_class("pager"), "list pager")
    links = [href for href in pager.xpath(".//a/@href")
             if href.startswith(path + "?") and ("page", "2") in _query(href)]
    assert links, f"no pager link to {path} page 2"
    return links


def _query(url):
    """The (name, value) pairs of a link's query, order kept."""
    return parse_qsl(urlparse(url).query, keep_blank_values=True)


def _walk(client, start, field, op_words_contains):
    """Follow field -> operator -> values without script; returns (values_page, values_form)."""
    page = _page(client, start)
    href = _field_href(page, field)
    page = _page(client, href)
    if not _builder(page).xpath(".//form[@data-builder-values]"):  # an operator step comes first
        ops = _ops(page)
        href = next(h for h, words in ops if op_words_contains in words)
        page = _page(client, href)
    return page, _values_form(page)


# --------------------------------------------------------------------------- the field list
def test_asset_field_groups_and_order(admin_client):
    page = _page(admin_client, "/assets?fb=list")
    assert _group_labels(page) == ["The asset", "Tools", "People and ownership", "Lifecycle and dates",
                                   "Names and numbers"]
    assert _field_keys(page) == ["category", "subtype", "classification", "seen_by", "source", "owner",
                                 "department", "stage", "filter", "warranty_end", "support_end", "end_of_life",
                                 "next_review", "purchase_date", "name", "hostname", "serial_number",
                                 "manufacturer", "model", "os_name"]


def test_seen_by_is_the_fourth_asset_field(admin_client):
    page = _page(admin_client, "/assets?fb=list")
    assert _field_keys(page)[3] == "seen_by"


def test_add_filter_closed_without_fb_and_open_on_the_field_list_with_fb_list(admin_client, make_asset):
    make_asset(name="One")  # DDR-019: a list with nothing in it yet has no toolbar
    page = _page(admin_client, "/assets")
    assert "open" not in _menu(page).attrib
    _open_step(_page(admin_client, "/assets?fb=list"), "Add a filter")


def test_a_step_opens_the_details_on_the_step(admin_client):
    page = _page(admin_client, "/assets?fb=category")
    _open_step(page, "Category")


def test_field_search_input_is_there_and_hidden(admin_client):
    page = _page(admin_client, "/assets?fb=list")
    search = one(_menu(page).xpath(".//input[@type='search'][@id='fb-search']"), "field search")
    assert "add-filter__search" in search.classes and search.get("placeholder") == "Search the fields"
    assert "hidden" in search.attrib and "data-builder-search" in search.attrib


def test_in_use_badge_only_on_a_field_already_filtered(admin_client):
    page = _page(admin_client, "/assets?stage=in_use&fb=list")
    badge = one(document_fromstring(page).find_class("fb-used"), "In use badge")
    assert text(badge) == "In use"
    assert badge.xpath("ancestor::a[@id='fb-f-stage'][@href]")


# --------------------------------------------------------------------------- the steps
def test_operator_step_links_back_to_the_fields_and_cancel(admin_client):
    page = _page(admin_client, "/assets?fb=category")
    assert sorted(words.strip() for _h, words in _ops(page)) == ["Category is", "Category is not"]
    menu = _menu(page)
    back = one(menu.xpath(".//a[@data-builder-back][@href!='']"), "back link").get("href")
    assert _query(back) == [("fb", "list")]
    cancel = one([a for a in menu.xpath(".//a[@href]") if text(a) == "Cancel"], "cancel link").get("href")
    assert urlparse(cancel).path == "/assets"
    assert _query(cancel) == []


def test_a_text_field_skips_the_operator_step(admin_client):
    page = _page(admin_client, "/assets?fb=name")
    assert _name_inputs(_values_form(page)) == [None]


def test_choice_values_step_ticks_the_current_values(admin_client):
    page = _page(admin_client, "/assets?stage=in_use&fb=stage&fbop=is")
    assert ("stage", "in_use", True) in _boxes(_values_form(page))
    assert "Clear every value and apply to remove this filter." in page


def test_date_step_uses_a_date_input(admin_client):
    page = _page(admin_client, "/assets?fb=warranty_end&fbop=before")
    assert _values_form(page).xpath(".//input[@type='date'][@id='fb-date'][@name='warranty_end_before']")


def test_days_step_uses_a_number_input(admin_client):
    page = _page(admin_client, "/assets?fb=warranty_end&fbop=within")
    days = one(_values_form(page).xpath(".//input[@type='number'][@id='fb-days']"), "days")
    assert days.get("name") == "warranty_end_within"
    assert (days.get("min"), days.get("max"), days.get("step")) == ("1", "3650", "1")
    assert "From 1 to 3650. Today counts." in page


def test_values_form_carries_other_filters_but_never_the_builder_params(admin_client):
    from app.platform import extensions

    page = _page(admin_client, "/assets?stage=in_use&department=Ops&fb=department&fbop=is&sort=name&dir=desc"
                             "&alert=new")
    form = _values_form(page)
    hidden = _hiddens(form)
    assert ("stage", "in_use") in hidden
    assert ("sort", "name") in hidden and ("dir", "desc") in hidden
    if extensions.load().has("ee.intelligence"):
        assert ("alert", "new") in hidden
    assert ("department", "Ops") not in hidden
    assert not {name for name, _v in hidden} & {"fb", "fbop", "fbq"}


# --------------------------------------------------------------------------- the walks, without script
def test_walk_category_is_not(admin_client, make_asset):
    make_asset(name="Alpha laptop", category="hardware")
    make_asset(name="Beta app", category="software")
    page, form = _walk(admin_client, "/assets?fb=list", "category", "is not")
    assert ("not_category", "software", False) in _boxes(form)
    page = _page(admin_client, "/assets?not_category=software")
    assert _chip(page, "Category is not")["value"] == "Software"
    assert "Alpha laptop" in page and "Beta app" not in page


def test_walk_seen_by_is(admin_client, make_asset, db):
    seen = make_asset(name="Seen server", lifecycle_stage="in_use")
    make_asset(name="Plain laptop", lifecycle_stage="in_use")
    db.add(SourceRecord(source="intune", external_id="intune-seen-1", asset_id=seen.id,
                        synced_at=utcnow() - timedelta(days=1)))
    db.commit()
    page, form = _walk(admin_client, "/assets?fb=list", "seen_by", "is")
    assert page  # the step opened
    names = {name for name, _v, _c in _boxes(form)}
    assert names == {sightings.SEEN_ANY_PARAM}
    page = _page(admin_client, f"/assets?{sightings.SEEN_ANY_PARAM}=intune")
    assert _chip(page, "Seen by is")["value"] == "Intune"
    assert "Seen server" in page and "Plain laptop" not in page


def test_walk_warranty_end_within(admin_client, make_asset):
    make_asset(name="Warranty soon", warranty_end=date.today() + timedelta(days=5))
    make_asset(name="No warranty end")
    page, form = _walk(admin_client, "/assets?fb=list", "warranty_end", "within")
    assert ("warranty_end_within", "", False) not in _boxes(form)
    assert form.xpath(".//input[@type='number']")
    page = _page(admin_client, "/assets?warranty_end_within=30")
    assert _chip(page, "Warranty end within the last")["value"] == "30 days"
    assert "No warranty end" not in page


def test_walk_name_contains(admin_client, make_asset):
    make_asset(name="Laptop alpha")
    make_asset(name="Server beta")
    page, form = _walk(admin_client, "/assets?fb=list", "name", "contains")
    assert _name_inputs(form) == [None]
    page = _page(admin_client, "/assets?name_contains=alpha")
    assert _chip(page, "Name contains")["value"] == "alpha"
    assert "Laptop alpha" in page and "Server beta" not in page


def test_walk_contract_supplier_is(admin_client, make_contract, db):
    supplier = Supplier(name="Acme Supplies")
    db.add(supplier)
    db.commit()
    make_contract(name="Support plan", supplier_id=supplier.id)
    make_contract(name="No supplier here")
    page, form = _walk(admin_client, "/contracts?fb=list", "supplier", "is")
    assert ("supplier", str(supplier.id), False) in _boxes(form)
    assert any(box.get("value") == str(supplier.id) and "Acme Supplies" in text(box.getparent())
               for box in _choices(form))
    page = _page(admin_client, f"/contracts?supplier={supplier.id}")
    assert _chip(page, "Supplier is")["value"] == "Acme Supplies"
    assert "Support plan" in page and "No supplier here" not in page


def test_walk_request_decision_is_not(admin_client, db):
    db.add_all([SoftwareRequest(application_name="Figma", decision="approved"),
                SoftwareRequest(application_name="Legacy tool", decision="denied")])
    db.commit()
    page, form = _walk(admin_client, "/requests?fb=list", "decision", "is not")
    assert ("not_decision", "approved", False) in _boxes(form)
    page = _page(admin_client, "/requests?not_decision=approved")
    assert _chip(page, "Decision is not")["value"] == "Approved"
    assert "Legacy tool" in page and "Figma" not in page


def test_text_step_lists_each_current_text_then_an_empty_one(admin_client):
    page = _page(admin_client, "/assets?name_contains=laptop-a&name_contains=dell&fb=name&fbop=contains")
    form = _values_form(page)
    assert _name_inputs(form) == ["dell", "laptop-a", None]
    assert "Each text matches anywhere in the field, ignoring capitals." in page


# --------------------------------------------------------------------------- the chips
def test_one_chip_per_filter_reading_as_a_sentence(admin_client, make_asset):
    make_asset(name="Kit one", department="Ops", lifecycle_stage="in_use", owner_id=None)
    page = _page(admin_client, "/assets?stage=in_use&department=Ops")
    assert len(document_fromstring(page).find_class("fchip")) == 2
    assert _chip(page, "Lifecycle stage is")["value"] == "In use"
    assert _chip(page, "Department is")["value"] == "Ops"


def test_chip_links_carry_both_aria_labels(admin_client):
    page = _page(admin_client, "/assets?stage=in_use")
    chip = _chip(page, "Lifecycle stage is")
    assert chip["sentence"] == "Lifecycle stage is In use" and chip["edit"]


def test_the_edit_link_opens_the_values_step_checked(admin_client):
    page = _page(admin_client, "/assets?stage=in_use&fb=stage&fbop=is")
    assert "open" in _menu(page).attrib
    assert ("stage", "in_use", True) in _boxes(_values_form(page))


def test_the_remove_link_drops_only_its_filter_and_keeps_sort_dir_alert(admin_client):
    from app.platform import extensions

    page = _page(admin_client, "/assets?stage=in_use&department=Ops&sort=name&dir=desc&alert=new")
    chip = _chip(page, "Lifecycle stage is")
    assert chip["value"] == "In use"
    href = chip["remove"]
    expected = [("department", "Ops"), ("sort", "name"), ("dir", "desc")]
    if extensions.load().has("ee.intelligence"):
        expected.append(("alert", "new"))
    assert _query(href) == expected


def test_the_old_seen_by_chip_has_no_edit_link(admin_client, make_asset, db):
    asset = make_asset(name="Seen both", lifecycle_stage="in_use")
    for source in ("vcenter", "tenable"):
        db.add(SourceRecord(source=source, external_id=f"fb-{source}-{asset.id}", asset_id=asset.id,
                            synced_at=utcnow() - timedelta(days=1)))
    db.commit()
    page = _page(admin_client, "/assets?seen_by=vcenter&seen_by=tenable")
    assert _chip(page, "Seen by is all of")["edit"] is None
    assert "Change filter: Seen by" not in html.unescape(page)


def test_two_values_of_one_filter_read_with_or(admin_client):
    page = _page(admin_client, "/assets?stage=in_use&stage=in_stock")
    value = _chip(page, "Lifecycle stage is")["value"]
    assert sorted(value.split(" or ")) == ["In stock", "In use"]


def test_two_is_not_values_read_none_of(admin_client):
    page = _page(admin_client, "/assets?not_category=hardware&not_category=software")
    assert _chip(page, "Category is none of")["value"] == "Hardware, Software"


def test_a_long_value_list_in_a_chip_is_capped(admin_client):
    page = _page(admin_client, "/assets?stage=in_use&stage=in_stock&stage=planned&stage=retired")
    # Canonical lifecycle order, three named and the fourth counted.
    assert _chip(page, "Lifecycle stage is")["value"] == "Planned, In stock, In use and 1 more"


# --------------------------------------------------------------------------- the search form
def test_the_search_form_carries_every_current_filter(admin_client):
    page = _page(admin_client, "/assets?department=Ops&sort=name&dir=desc&fb=list")
    form = _search_form(page)
    hidden = dict(_hiddens(form))
    assert hidden.get("department") == "Ops" and hidden.get("sort") == "name" and hidden.get("dir") == "desc"
    assert form.xpath(".//input[@type='search'][@id='f-q'][@name='q'][@value='']")


def test_the_search_box_keeps_its_text(admin_client):
    page = _page(admin_client, "/assets?q=dell")
    assert _search_form(page).xpath(".//input[@type='search'][@id='f-q'][@name='q'][@value='dell']")


# --------------------------------------------------------------------------- the value search
_DEPARTMENTS = ["People", "Finance", "Marcheting", "Facilities", "Design", "Legal", "Support", "Sales", "Ops"]


def _departments(admin_client, make_asset):
    for name in _DEPARTMENTS:
        make_asset(name=f"Asset in {name}", department=name)


def test_the_value_search_appears_for_long_lists_only(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?fb=department&fbop=is")
    _get_form(page, "fb-valsearch")
    # 3.13.0: ten lifecycle stages now pass the eight-value mark (#201), so the short list is the classification levels.
    page = _page(admin_client, "/assets?fb=classification&fbop=is")
    assert not document_fromstring(page).find_class("fb-valsearch")


def test_fbq_narrows_the_options(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?fb=department&fbop=is&fbq=Mar")
    names = {value for _n, value, _c in _boxes(_values_form(page))}
    assert "Marcheting" in names
    assert "Finance" not in names
    assert _get_form(page, "fb-valsearch").xpath(".//input[@type='search'][@name='fbq'][@value='Mar']")


def test_fbq_keeps_a_chosen_value_listed_and_ticked(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?department=Sales&fb=department&fbop=is&fbq=Mar")
    assert ("department", "Sales", True) in _boxes(_values_form(page))
    assert ("department", "Marcheting", False) in _boxes(_values_form(page))


def test_nothing_matches_that_search(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?fb=department&fbop=is&fbq=zzq")
    assert "Nothing matches that search." in page


def test_the_value_search_form_carries_the_builder_params(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?fb=department&fbop=is&fbq=Mar")
    hidden = _hiddens(_get_form(page, "fb-valsearch"))
    assert ("fb", "department") in hidden and ("fbop", "is") in hidden


# --------------------------------------------------------------------------- the subtype step
def test_the_subtype_step_groups_by_the_chosen_category(admin_client, make_asset):
    make_asset(name="H1", category="hardware", subtype="Laptop")
    make_asset(name="S1", category="software", subtype="SaaS")
    page = _page(admin_client, "/assets?category=hardware&fb=subtype&fbop=is")
    hardware = filter_group(page, "Hardware")
    assert hardware.xpath(".//input[@type='checkbox'][@name='subtype'][@value='Laptop']")
    assert not hardware.xpath("//*[@value='SaaS']")
    assert "Software" not in legend_texts(page)
    assert 'value="SaaS"' not in html.unescape(page)


def test_the_subtype_step_offers_every_category_with_none_chosen(admin_client, make_asset):
    make_asset(name="H1", category="hardware", subtype="Laptop")
    make_asset(name="S1", category="software", subtype="SaaS")
    page = _page(admin_client, "/assets?fb=subtype&fbop=is")
    for title, value in (("Hardware", "Laptop"), ("Software", "SaaS")):
        group = filter_group(page, title)
        assert group.xpath(".//input[@type='checkbox'][@name='subtype'][@value=$v]", v=value)


def test_a_chosen_subtype_outside_the_shown_groups_sits_under_chosen(admin_client, make_asset):
    make_asset(name="H1", category="hardware", subtype="Laptop")
    page = _page(admin_client, "/assets?category=software&subtype=Laptop&fb=subtype&fbop=is")
    chosen = filter_group(page, "Chosen")
    assert chosen.xpath(".//label/input[@type='checkbox'][@id!=''][@name='subtype'][@value='Laptop'][@checked]")


# --------------------------------------------------------------------------- dates
def test_the_date_chip_reads_in_words(admin_client, make_asset):
    make_asset(name="Warranty asset", warranty_end=date(2026, 11, 30))
    page = _page(admin_client, "/assets?warranty_end_before=2027-01-01")
    assert _chip(page, "Warranty end before")["value"] == "1 Jan 2027"


def test_the_days_chip_reads_within_the_last(admin_client):
    page = _page(admin_client, "/assets?warranty_end_within=30")
    assert _chip(page, "Warranty end within the last")["value"] == "30 days"


# --------------------------------------------------------------------------- access
def test_staff_are_refused_the_owner_and_decision_steps(app, db):
    staff = _user(db, role="staff")
    c = _sign_in(app, staff)
    for url in ("/assets?fb=owner&fbop=is", "/contracts?fb=owner&fbop=is", "/requests?fb=decision&fbop=is"):
        assert c.get(url).status_code == 403, url


def test_a_viewers_owner_step_lists_active_people_and_no_owner(app, db, make_asset):
    _user(db, role="editor")  # any active person is offered
    gone = _user(db, role="editor", active=False)
    make_asset(name="Gone owned", owner_id=gone.id)
    viewer = _user(db, role="viewer")
    c = _sign_in(app, viewer)
    form = _values_form(_page(c, "/assets?fb=owner&fbop=is"))
    values = {value for _n, value, _c in _boxes(form)}
    assert "none" in values
    assert any(box.get("value") == "none" and text(box.getparent()) == "No owner" for box in _choices(form))
    assert gone.display_name not in text(form)
    assert not any(gone.display_name in value for node in form.iter() for value in node.attrib.values())


def test_a_viewers_owner_step_names_a_chosen_deactivated_person(app, db, make_asset):
    gone = _user(db, role="editor", active=False)
    make_asset(name="Gone owned", owner_id=gone.id)
    viewer = _user(db, role="viewer")
    c = _sign_in(app, viewer)
    form = _values_form(_page(c, f"/assets?owner={gone.id}&fb=owner&fbop=is"))
    assert ("owner", str(gone.id), True) in _boxes(form)
    assert any(box.get("value") == str(gone.id) and gone.display_name in text(box.getparent())
               for box in _choices(form))


# --------------------------------------------------------------------------- escaping
_XSS = "<script>alert(1)</script>"
_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def test_a_department_holding_markup_is_escaped_in_the_step_and_the_chip(admin_client, make_asset):
    make_asset(name="Odd department", department=_XSS)
    step = _page(admin_client, "/assets?fb=department&fbop=is")
    assert _ESCAPED in step and _XSS not in step
    chip_page = _page(admin_client, "/assets?department=" + quote(_XSS))
    assert _ESCAPED in chip_page and _XSS not in chip_page
    assert _chip(chip_page, "Department is")["value"] == _XSS


def test_a_subtype_holding_markup_is_escaped(admin_client, make_asset):
    make_asset(name="Odd subtype", category="hardware", subtype=_XSS)
    page = _page(admin_client, "/assets?fb=subtype&fbop=is")
    assert _ESCAPED in page and _XSS not in page


# --------------------------------------------------------------------------- form shape
def test_every_checkbox_has_its_own_id_and_label_and_ids_are_unique(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?fb=department&fbop=is&sort=name")
    doc = document_fromstring(page)
    ids = [box.get("id") for box in _choices(_values_form(page))]
    assert ids and len(ids) == len(set(ids))
    # Bulk selection also has a checkbox with an implicit wrapping label.
    for box in doc.xpath("//input[@type='checkbox'][@id]"):
        box_id = box.get("id")
        assert box_id and len(doc.xpath("//*[@id=$id]", id=box_id)) == 1
        labels = doc.xpath("//label[@for=$id]", id=box_id)
        if box_id not in ids:
            labels += box.xpath("ancestor::label[not(@for)]")
        one(labels, box_id)


def test_every_form_inside_the_builder_row_is_a_get_form(admin_client, make_asset):
    _departments(admin_client, make_asset)
    page = _page(admin_client, "/assets?stage=in_use&fb=department&fbop=is&sort=name&dir=desc&alert=new")
    forms = _builder(page).xpath(".//form")
    assert len(forms) >= 2
    assert all(form.get("method") == "get" for form in forms)


def test_the_result_line_counts_and_says_match(admin_client, make_asset):
    make_asset(name="One", lifecycle_stage="in_use")
    make_asset(name="Two", lifecycle_stage="in_use")
    make_asset(name="Three", lifecycle_stage="planned")
    page = _page(admin_client, "/assets?stage=in_use")
    count = one(document_fromstring(page).xpath("//output[@data-count]"), "result count")
    assert text(count) == "2" and text(count.getparent()) == "2 assets match"
    page = _page(admin_client, "/assets")
    assert "assets match" not in html.unescape(page) and "assets match" not in text(document_fromstring(page))


# --------------------------------------------------------------------------- wording in the steps
def test_the_seen_by_step_names_the_tools_properly(admin_client):
    page = _page(admin_client, "/assets?fb=seen_by&fbop=is")
    assert "Snow License Manager" in page and "Configuration Manager" in page
    names = {name for name, _v, _c in _boxes(_values_form(page))}
    assert names == {sightings.SEEN_ANY_PARAM}
    page = _page(admin_client, "/assets?fb=seen_by&fbop=is_not")
    names = {name for name, _v, _c in _boxes(_values_form(page))}
    assert names == {sightings.NOT_SEEN_PARAM}


def test_the_source_step_reads_in_words(admin_client):
    page = _page(admin_client, "/assets?fb=source&fbop=is")
    assert "Added in the register" in page and "CSV import" in page


# --------------------------------------------------------------------------- contracts and requests
def test_contract_fields_are_in_the_specified_order(admin_client):
    page = _page(admin_client, "/contracts?fb=list")
    assert _field_keys(page) == ["kind", "status", "supplier", "due", "owner", "end_date", "start_date",
                                 "name", "reference"]


def test_request_fields_are_in_the_specified_order(admin_client):
    page = _page(admin_client, "/requests?fb=list")
    assert _field_keys(page) == ["decision", "application_type", "decision_date", "application_name",
                                 "requester_email"]


def test_the_contract_pager_keeps_a_supplier_filter(admin_client, make_contract, db):
    supplier = Supplier(name="Paged Supplies")
    db.add(supplier)
    db.commit()
    for i in range(51):
        make_contract(name=f"Paged contract {i:02d}", supplier_id=supplier.id)
    page = _page(admin_client, f"/contracts?supplier={supplier.id}")
    doc = document_fromstring(page)
    pager = one(doc.find_class("pager"), "list pager")
    next_link = one([a for a in pager.iter("a") if text(a) == "Next"], "Next link")
    assert ("page", "2") in _query(next_link.get("href", ""))
    # A correct Next must not hide a broken page 2 link elsewhere.
    for href in doc.xpath("//@href"):
        pairs = _query(href)
        if ("page", "2") in pairs:
            assert href.startswith("/contracts?"), href
            assert [value for key, value in pairs if key == "page"] == ["2"], href
            assert [value for key, value in pairs if key == "supplier"] == [str(supplier.id)], href


def test_the_contract_list_shows_a_supplier_step_with_suppliers_in_use(admin_client, make_contract, db):
    supplier = Supplier(name="Widgit Software")
    db.add(supplier)
    db.commit()
    make_contract(name="Widgit plan", supplier_id=supplier.id)
    page = _page(admin_client, "/contracts?fb=supplier&fbop=is")
    assert ("supplier", str(supplier.id), False) in _boxes(_values_form(page))
    assert "Widgit Software" in page


# --------------------------------------------------------------------------- saved views
def test_a_save_view_saves_a_new_operator_query_and_is_marked_current(admin_client):
    r = admin_client.post("/assets/saved-filters",
                          data={"csrf_token": admin_client.csrf_token, "name": "Not software",
                                "query": "not_category=software"})
    assert r.status_code == 303, r.text
    page = _page(admin_client, "/assets?not_category=software")
    assert _chip(page, "Category is not")["value"] == "Software"
    _current_view(page, "not_category=software", "Not software")


# --------------------------------------------------------------------------- review of 2.39.0
def _submit(client, form, choose):
    """Submit a values form as a browser without script would: its action, its hidden inputs, then the chosen
    inputs (name, value). Returns the list page."""
    action = form.attrib["action"]
    pairs = _hiddens(form) + list(choose)
    from urllib.parse import urlencode
    return _page(client, f"{action}?{urlencode(pairs)}")


def test_without_script_submitting_each_values_form_filters_the_list(admin_client, make_asset, make_contract, db):
    make_asset(name="Alpha laptop", category="hardware", warranty_end=date.today())
    make_asset(name="Beta app", category="software")
    page, form = _walk(admin_client, "/assets?sort=name&dir=desc&fb=list", "category", "is not")
    assert ("sort", "name") in _hiddens(form) and ("dir", "desc") in _hiddens(form)
    listed = _submit(admin_client, form, [("not_category", "software")])
    assert "Alpha laptop" in listed and "Beta app" not in listed
    assert _chip(listed, "Category is not")["value"] == "Software"
    assert document_fromstring(listed).xpath("//thead//th[@aria-sort='descending']")
    page, form = _walk(admin_client, "/assets?not_category=software", "warranty_end", "within")
    assert ("not_category", "software") in _hiddens(form)
    listed = _submit(admin_client, form, [("warranty_end_within", "30")])
    assert _chip(listed, "Warranty end within the last")["value"] == "30 days"
    assert _chip(listed, "Category is not")["value"] == "Software"
    page, form = _walk(admin_client, "/assets", "name", "contains")
    assert "Beta app" in _submit(admin_client, form, [("name_contains", "BETA")])
    acme = Supplier(name="Acme walk")
    db.add(acme)
    db.commit()
    make_contract(name="Walk contract", supplier_id=acme.id)
    make_contract(name="Other contract")
    page, form = _walk(admin_client, "/contracts", "supplier", "is")
    listed = _submit(admin_client, form, [("supplier", str(acme.id))])
    assert "Walk contract" in listed and "Other contract" not in listed
    db.add(SoftwareRequest(application_name="Walk app", requester_email="w@example.test", decision="denied"))
    db.add(SoftwareRequest(application_name="Kept app", requester_email="k@example.test", decision="approved"))
    db.commit()
    page, form = _walk(admin_client, "/requests", "decision", "is not")
    listed = _submit(admin_client, form, [("not_decision", "denied")])
    assert "Kept app" in listed and "Walk app" not in listed


def test_the_asset_list_keeps_a_sort_menu_with_every_sort_and_the_filters(admin_client, make_asset):
    make_asset(name="Sorted thing")
    page = admin_client.get("/assets?not_category=software&q=thing&sort=support_end&dir=desc").text
    menu = one(document_fromstring(page).find_class("sort-view"), "sort menu")
    assert menu.tag == "details" and {"menu", "save-view"} <= set(menu.classes)
    sort = one(menu.xpath(".//select[@name='sort']"), "sort field")
    for key in ("asset_tag", "warranty_end", "support_end", "end_of_life", "updated_at"):
        assert key in sort.xpath(".//option/@value")
    assert sort.xpath(".//option[@selected]/@value") == ["support_end"]
    assert menu.xpath(".//select[@name='dir']//option[@selected]/@value") == ["desc"]
    hidden = _hiddens(menu)
    assert ("not_category", "software") in hidden and ("q", "thing") in hidden
    assert not menu.xpath(".//*[@name='sort'][@value]")  # the old sort is not carried twice
