"""Side panels, the pages (2.40.0, docs/SIDE-PANELS-SPEC.md, calls 3, 13 and 15): the quick-view marks on the five lists,
the summary marks on the asset, contract and request pages, the person and supplier pages, the quick-add forms as
panels, the panel styles and the help section. The route and refusal rules are in test_side_panels_foundation.py."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import SoftwareRequest, Supplier, User
from tests.html_query import one, text
from tests.template_files import template_path

ROOT = Path(__file__).resolve().parents[1]
KINDS = ("assets", "people", "contracts", "suppliers", "requests")
_n = [0]

QUICK_ADD_FIELDS = {
    "supplier": [("qs-name", "name"), ("qs-website", "website"), ("qs-privacy_url", "privacy_url"),
                 ("qs-trust_url", "trust_url"), ("qs-country", "country"), ("qs-contact_name", "contact_name"),
                 ("qs-contact_email", "contact_email"), ("qs-criticality", "criticality"),
                 ("qs-processes_personal_data", "processes_personal_data"), ("qs-catalogue_key", "catalogue_key"),
                 ("qs-certifications", "certifications")],
    "location": [("ql-name", "name"), ("ql-kind", "kind"), ("ql-address", "address")],
    "person": [("qp-display_name", "display_name"), ("qp-email", "email"), ("qp-department", "department")],
}


def _user(db, role, **kw):
    _n[0] += 1
    user = User(email=f"pages-{role}-{_n[0]}@example.test", display_name=f"Pages {role} {_n[0]}", role=role,
                is_active=True, **kw)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


# The supplier directory also consumes this raw fragment for source and escaping checks.
def _main(page: str) -> str:
    return page.split('<main id="main"', 1)[1].split("</main>", 1)[0]


def _main_element(page):
    return one(document_fromstring(page).xpath("//main[@id='main']"), "main content")


def _table(page, kind):
    wrapper = one(document_fromstring(page).xpath("//*[@data-quick-views=$kind]", kind=kind), kind)
    assert "table-wrap" in wrapper.classes
    return one(wrapper.findall("table"), f"{kind} table")


def _assert_name_link(page, kind, record_id, name, sub_line=False):
    table = _table(page, kind)
    href = f"/{kind}/{record_id}"
    link = one(table.xpath("./tbody/tr/td/a[@href=$url]", url=href), name)
    cell = link.getparent()
    assert text(link) == name
    if sub_line:
        # DDR-020: the link stays first; hidden columns may show as a small line under it.
        assert cell.getchildren()[0] is link
        assert all(extra.tag == "small" for extra in cell.getchildren()[1:])
    else:
        assert text(cell) == name
        assert cell.getchildren() == [link]
    assert link.xpath("ancestor::tr[1]//a[@href=$url]", url=href + "/edit")


def _assert_cards(main, titles):
    cards = main.xpath(".//*[@data-panel-summary]")
    assert len(cards) == len(titles)
    for card, title in zip(cards, titles, strict=True):
        assert "card" in card.classes
        assert text(one(card.xpath(".//h2"), "summary heading")) == title
        assert not card.xpath(".//form"), title


def _record_header(main):
    return one([h for h in main.iter("header") if "record" in h.classes], "record header")


def _records(db, make_asset, make_contract):
    person = _user(db, "viewer", department="Finance")
    supplier = Supplier(name="Acme Hosting", country="United Kingdom", criticality=3, contact_name="Pat Contact",
                        contact_email="pat@acme.example", website="https://acme.example", company_number="0123",
                        grc_reference="GRC-9", review_outcome="approved")
    request = SoftwareRequest(application_name="Diagram tool", decision="approved")
    db.add_all([supplier, request])
    db.commit()
    asset = make_asset(name="Dell Latitude", owner_id=person.id, supplier_id=supplier.id)
    contract = make_contract(name="Hosting contract")
    return {"assets": asset.id, "people": person.id, "contracts": contract.id, "suppliers": supplier.id,
            "requests": request.id, "_person": person, "_supplier": supplier}


# --------------------------------------------------------------------------- the five lists
def test_each_list_marks_its_table_and_every_name_link_opens_for_a_viewer(app, db, make_asset, make_contract,
                                                                         admin_client):
    rec = _records(db, make_asset, make_contract)
    viewer = _client(app, _user(db, "viewer"))
    for kind in KINDS:
        table = _table(admin_client.get(f"/{kind}").text, kind)
        links = [match[1] for href in table.xpath(".//a/@href")
                 if (match := re.fullmatch(rf"/{kind}/(\d+)", href))]
        assert str(rec[kind]) in links, kind
        for record_id in set(links):
            assert viewer.get(f"/{kind}/{record_id}").status_code == 200, (kind, record_id)


def test_the_asset_list_name_cell_keeps_its_markup(db, make_asset, admin_client):
    asset = make_asset(name="Name cell check")
    page = admin_client.get("/assets").text
    assert 'data-quick-views="assets"' in page
    assert f'<td class="c-name c-title"><a href="/assets/{asset.id}">Name cell check</a>' in page


def test_the_people_list_links_each_name_to_the_person_page(db, make_asset, make_contract, admin_client):
    person = _records(db, make_asset, make_contract)["_person"]
    page = admin_client.get("/people").text
    _assert_name_link(page, "people", person.id, person.display_name, sub_line=True)


def test_the_suppliers_list_links_each_name_to_the_supplier_page_and_keeps_the_edit_icon_for_editors(
        app, db, make_asset, make_contract, admin_client):
    supplier = _records(db, make_asset, make_contract)["_supplier"]
    page = admin_client.get("/suppliers").text
    _assert_name_link(page, "suppliers", supplier.id, supplier.name)
    assert not document_fromstring(page).xpath("//td/a[@href=$url]", url=f"/suppliers/{supplier.id}/edit")
    editor = _client(app, _user(db, "editor"))
    editor_page = document_fromstring(editor.get("/suppliers").text)
    assert editor_page.xpath("//a[@href=$url]", url=f"/suppliers/{supplier.id}/edit")
    viewer = _client(app, _user(db, "viewer"))
    assert f"/suppliers/{supplier.id}/edit" not in viewer.get("/suppliers").text


# --------------------------------------------------------------------------- the summary marks
def test_the_marked_cards_are_exactly_the_summary_cards_and_hold_no_form(db, make_asset, make_contract,
                                                                         admin_client):
    rec = _records(db, make_asset, make_contract)
    expected = {"assets": ["Needs attention", "Details"], "contracts": ["Contract details"], "requests": ["Request", "Decision"]}
    for kind, titles in expected.items():
        main = _main_element(admin_client.get(f"/{kind}/{rec[kind]}").text)
        _assert_cards(main, titles)


def test_the_person_page_is_a_summary_with_the_header_and_the_edit_link_for_editors_and_admins(
        app, db, make_asset, make_contract, admin_client):
    rec = _records(db, make_asset, make_contract)
    pid = rec["people"]
    cases = ((admin_client, True), (_client(app, _user(db, "editor")), True), (_client(app, _user(db, "viewer")), False))
    for client, can_edit in cases:
        response = client.get(f"/people/{pid}")
        assert response.status_code == 200
        main = _main_element(response.text)
        header = _record_header(main)
        _assert_cards(main, ["Profile"])
        assert main.xpath(".//a[@href=$url]", url=f"/assets?owner={pid}")
        has_edit = bool(header.xpath(".//a[starts-with(@href, $url)]", url=f"/people/{pid}/edit"))
        assert has_edit == can_edit


def test_the_person_page_lists_assets_owned_or_assigned_first_in_the_work_column(db, make_asset, admin_client):
    person = _user(db, "viewer", department="Finance")
    owned = make_asset(name="Owned laptop", owner_id=person.id)
    assigned = make_asset(name="Assigned phone", assigned_user_id=person.id)
    other = make_asset(name="Somebody else's")
    main = _main_element(admin_client.get(f"/people/{person.id}").text)
    heading = one(main.xpath(".//h2[@id='person-assets-heading']"), "assets heading")
    assert text(heading) == "Assets (2)"
    card = heading.xpath("ancestor::section[1]")[0]
    for asset in (owned, assigned):
        assert card.xpath(".//a[@href=$u]", u=f"/assets/{asset.id}")
    assert not card.xpath(".//a[@href=$u]", u=f"/assets/{other.id}")
    # See all opens the same assets, owned or assigned (#766).
    see_all = one([a for a in card.xpath(".//a") if text(a).startswith("See all")], "see all link")
    listed = admin_client.get(see_all.get("href")).text
    assert "Owned laptop" in listed and "Assigned phone" in listed and "Somebody else" not in listed


def test_the_supplier_page_is_a_summary_and_viewers_get_no_contact_detail(app, db, make_asset, make_contract,
                                                                         admin_client):
    rec = _records(db, make_asset, make_contract)
    sid = rec["suppliers"]
    viewer_page = _client(app, _user(db, "viewer")).get(f"/suppliers/{sid}").text
    viewer_main = _main_element(viewer_page)
    _record_header(viewer_main)
    _assert_cards(viewer_main, ["Supplier"])
    for hidden in ("Contact and review", "Pat Contact", "pat@acme.example", "GRC-9", f"/suppliers/{sid}/edit"):
        assert hidden not in viewer_page and hidden not in text(viewer_main), hidden
    for client in (admin_client, _client(app, _user(db, "editor"))):
        main = _main_element(client.get(f"/suppliers/{sid}").text)
        _assert_cards(main, ["Supplier", "Contact and review"])
        assert _record_header(main).xpath(".//a[@href=$url]", url=f"/suppliers/{sid}/edit?return_to=record")


# --------------------------------------------------------------------------- the quick-add forms as panels
def test_the_quick_add_forms_are_sheets_with_head_body_foot_and_a_close_button(admin_client):
    page = admin_client.get("/assets/new").text
    purposes = {"supplier": "Saved straight into the asset you are editing.",
                "location": "Added to your locations and picked for this asset.",
                "person": "Added to the directory and picked for this field."}
    doc = document_fromstring(page)
    for kind, fields in QUICK_ADD_FIELDS.items():
        dialog = one(doc.xpath("//dialog[@id=$key]", key=f"quick-{kind}"), kind)
        assert "sheet" in dialog.classes and "modal" not in dialog.classes, kind
        form = one(dialog.xpath(".//form"), kind)
        head, body, foot = [one(form.find_class(f"sheet__{part}"), part) for part in ("head", "body", "foot")]
        assert form.getchildren() == [head, body, foot], kind
        close = one(head.xpath(".//button[@data-dialog-cancel]"), "close button")
        assert set(close.classes) == {"btn", "secondary", "small", "icon-action", "sheet__close"}
        assert purposes[kind] in text(head), kind
        assert body.xpath(".//input[@name='csrf_token' and @type='hidden']"), kind
        for field_id, field_name in fields:
            field = one(doc.xpath("//*[@id=$key]", key=field_id), field_id)
            assert body in field.iterancestors() and field.get("name") == field_name, field_id
            if field_name in {"catalogue_key", "certifications"}:
                assert field.tag == "input" and field.get("type") == "hidden"
            else:
                assert field.tag in {"input", "select"} and field.get("type") != "hidden"
                assert text(one(body.xpath(".//label[@for=$key]", key=field_id), field_id))


# --------------------------------------------------------------------------- the styles and the help
def _css() -> str:
    return (ROOT / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")


def test_the_panel_styles_slide_in_over_a_blurred_backdrop_and_fade_under_reduced_motion():
    css = _css()
    start = css.index("/* ---------- Panels that slide in (2.40.0)")
    block = css[start:css.index(".inline-add {", start)]
    assert "dialog.modal" not in css
    assert "dialog.sheet {" in block and "min(38rem, 100%)" in block
    assert "100vw" not in block
    backdrop = re.search(r"dialog\.sheet::backdrop\s*\{([^}]*)\}", block)
    assert backdrop and "blur(6px)" in backdrop.group(1)
    assert "light-dark(oklch(0.3 0.05 300 / 0.28), oklch(0.08 0.02 295 / 0.6))" in backdrop.group(1)
    assert "sheet-in 240ms" in block
    assert re.search(r"dialog\.sheet\[open\]\s*\{[^}]*sheet-fade 120ms[^}]*\}", css)


def test_the_help_page_has_the_quick_views_section_after_the_filtering_section():
    text = (template_path("help_getting_started.html")).read_text(encoding="utf-8")
    assert text.index("<h2>Filtering, exporting and the API</h2>") < text.index("<h2>Quick views</h2>") < text.index(
        "<h2>Searching</h2>")
    section = text[text.index("<h2>Quick views</h2>"):text.index("<h2>Searching</h2>")]
    assert section.count("<p>") == 2
    assert "New supplier" in section and "New location" in section and "New person" in section
    assert "\u2014" not in section and "\u2013" not in section
