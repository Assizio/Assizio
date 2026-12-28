"""Panels that slide in (2.40.0, docs/SIDE-PANELS-SPEC.md, design calls 1 to 15): the read-only person and supplier
pages and what each role sees on them, the record pages every quick view loads (same address, same route, same
refusal), the panel shell's place in the page, and the quick-add forms' server side, which is unchanged."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import Location, SoftwareRequest, Supplier, User
from tests.html_query import one, text

_n = [0]

SUPPLIER_DETAILS = ("Contact name", "Contact email", "Website", "Company number", "GRC reference",
                    "Data processing agreement", "Certifications", "Trust centre", "Privacy notice")


def _user(db, role, **kw):
    _n[0] += 1
    user = User(email=f"panel-{role}-{_n[0]}@example.test", display_name=f"Panel {role} {_n[0]}", role=role,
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


def _main(page: str) -> HtmlElement:
    return one(document_fromstring(page).xpath("//main[@id='main']"), "main content")


def _raw_main(page: str) -> str:
    # Disclosure checks include comments, attributes and the original escaping.
    (source,) = re.findall(r"<main\b.*?</main\s*>", page, re.IGNORECASE | re.DOTALL)
    return source


def _headers(root: HtmlElement) -> list[HtmlElement]:
    return [header for header in root.iter("header") if "record" in header.classes]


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
            "requests": request.id, "_supplier": supplier, "_person": person}


# --------------------------------------------------------------------------- the two new record pages
def test_a_person_page_shows_the_people_list_columns_and_owned_assets(app, db, make_asset, make_contract):
    rec = _records(db, make_asset, make_contract)
    viewer = _client(app, _user(db, "viewer"))
    page = viewer.get(f"/people/{rec['people']}")
    assert page.status_code == 200
    main = _main(page.text)
    person = rec["_person"]
    raw = _raw_main(page.text)
    assert person.display_name in raw and person.email in raw and "Finance" in raw
    assert main.xpath(".//a[@href=$url]", url=f"/assets?owner={person.id}")
    assert _headers(main)
    assert "password" not in raw.lower()
    assert f'href="/people/{person.id}/edit' not in raw
    assert not main.xpath(".//*[starts-with(@href, $url)]", url=f"/people/{person.id}/edit")


def test_editors_get_the_person_edit_link(app, db, make_asset, make_contract, admin_client):
    rec = _records(db, make_asset, make_contract)
    for client in (_client(app, _user(db, "editor")), admin_client):
        main = _main(client.get(f"/people/{rec['people']}").text)
        assert main.xpath(".//a[@href=$url]", url=f"/people/{rec['people']}/edit?return_to=record")


def test_a_supplier_page_shows_viewers_the_list_columns_only(app, db, make_asset, make_contract):
    rec = _records(db, make_asset, make_contract)
    page = _client(app, _user(db, "viewer")).get(f"/suppliers/{rec['suppliers']}")
    assert page.status_code == 200
    main = _main(page.text)
    raw = _raw_main(page.text)
    assert "Acme Hosting" in raw and "United Kingdom" in raw and "Approved" in raw
    for label in SUPPLIER_DETAILS:
        assert label not in raw, label
    for secret in ("Pat Contact", "pat@acme.example", "acme.example", "GRC-9", "0123"):
        assert secret not in raw, secret
    assert f'href="/suppliers/{rec["suppliers"]}/edit' not in raw
    assert not main.xpath(".//*[starts-with(@href, $url)]", url=f"/suppliers/{rec['suppliers']}/edit")


def test_editors_and_admins_see_the_suppliers_contact_and_review_details(app, db, make_asset, make_contract,
                                                                        admin_client):
    rec = _records(db, make_asset, make_contract)
    for client in (_client(app, _user(db, "editor")), admin_client):
        page = client.get(f"/suppliers/{rec['suppliers']}").text
        main = _main(page)
        raw = _raw_main(page)
        for value in ("Pat Contact", "pat@acme.example", "https://acme.example", "GRC-9", "0123"):
            assert value in raw, value
        assert main.xpath(".//a[@href=$url]", url=f"/suppliers/{rec['suppliers']}/edit?return_to=record")


def test_supplier_facts_are_built_per_role_in_the_route():
    from app.register.routes.lookups import supplier_facts

    class _Db:
        def query(self, *a):
            return self

        def filter(self, *a):
            return self

        def scalar(self):
            return 2

    supplier = Supplier(id=1, name="S", contact_email="x@y.example", certifications=["ISO 27001"])
    viewer = supplier_facts(_Db(), supplier, "viewer")
    editor = supplier_facts(_Db(), supplier, "editor")
    assert viewer["details"] == [] and [label for label, _ in viewer["summary"]][-1] == "Assets"
    assert ("Contact email", "x@y.example") in editor["details"]
    assert ("Certifications", "ISO 27001") in editor["details"]


def test_unknown_ids_are_404_and_signed_out_visitors_go_to_sign_in(app, db, admin_client):
    assert admin_client.get("/people/999999").status_code == 404
    assert admin_client.get("/suppliers/999999").status_code == 404
    assert admin_client.get("/people/99999999999").status_code in (404, 422)
    anonymous = TestClient(app, follow_redirects=False)
    for path in ("/people/1", "/suppliers/1"):
        response = anonymous.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == "/login?next=" + path.replace("/", "%2F")


def test_new_and_edit_pages_still_win_over_the_record_pages(app, db, admin_client):
    assert admin_client.get("/people/new").status_code == 200
    assert admin_client.get("/suppliers/new").status_code == 200


# --------------------------------------------------------------------------- every quick view's source
def test_person_and_supplier_quick_views_require_viewer_at_the_route(app):
    # A later directory check can return the same refusal as the route itself.
    from tests.test_custom_role_routes import _gated

    paths = {"/people/{person_id}", "/suppliers/{supplier_id}"}
    rules = {(path, role) for method, path, role in _gated(app) if method == "GET" and path in paths}
    assert rules == {(path, "viewer") for path in paths}


def test_every_record_page_a_quick_view_loads_answers_each_role_as_the_full_page(app, db, make_asset, make_contract,
                                                                              admin_client):
    rec = _records(db, make_asset, make_contract)
    clients = {"admin": admin_client, "editor": _client(app, _user(db, "editor")),
               "viewer": _client(app, _user(db, "viewer")), "staff": _client(app, _user(db, "staff"))}
    for kind in ("assets", "people", "contracts", "suppliers", "requests"):
        path = f"/{kind}/{rec[kind]}"
        for role, client in clients.items():
            response = client.get(path)
            if role == "staff":
                assert response.status_code == 403, (role, path)
                assert not _headers(document_fromstring(response.text))
                continue
            assert response.status_code == 200, (role, path)
            main = _main(response.text)
            header = one(_headers(main), f"{role} record header for {path}")
            # The edit link the panel copies into its foot is only there for those who may edit.
            if role in ("editor", "admin"):
                # People and suppliers come back to the record after an edit (#796).
                back = "?return_to=record" if kind in ("people", "suppliers") else ""
                assert header.xpath(".//a[@href=$url]", url=f"{path}/edit{back}"), (role, path)
            else:
                assert not main.xpath(".//*[starts-with(@href, $url)]", url=f"{path}/edit"), (role, path)
                assert f'href="{path}/edit' not in _raw_main(response.text), (role, path)


def test_staff_get_no_panel_and_no_lists(app, db):
    staff = _client(app, _user(db, "staff"))
    page = staff.get("/my-assets").text
    assert 'id="sheet"' not in page and "panels.js" not in page
    assert not document_fromstring(page).xpath("//*[@id='sheet']")
    for path in ("/assets", "/people", "/contracts", "/suppliers", "/requests"):
        assert staff.get(path).status_code == 403


def test_the_panel_shell_is_on_every_page_for_register_levels_with_its_wording(app, db, admin_client):
    viewer = _client(app, _user(db, "viewer"))
    for client in (admin_client, viewer):
        page = client.get("/assets").text
        doc = document_fromstring(page)
        shell = one(doc.xpath("//*[@id='sheet']"), "quick view")
        assert shell.tag == "dialog" and "sheet" in shell.classes
        assert shell.get("aria-labelledby") == "sheet-title"
        title = one(doc.xpath("//*[@id='sheet-title']"), "quick view title")
        assert title in shell.xpath(".//h2[@tabindex='-1' and @data-sheet-title]")
        assert shell.xpath(".//button[@data-sheet-close]") and shell.xpath(".//a[@data-sheet-full]")
        # Keep the raw client hook spelling and entity checks scoped to this dialog.
        (source,) = re.findall(r"""<dialog\b(?=[^>]*\sid\s*=\s*["']sheet["']).*?</dialog\s*>""", page, re.DOTALL)
        for kind in ("assets", "people", "contracts", "suppliers", "requests"):
            assert f'data-sheet-kind="{kind}"' in source
            assert shell.xpath(".//*[@data-sheet-kind=$kind]", kind=kind)
        refused = one(shell.xpath(".//*[@data-sheet-msg='refused']"), "access refusal")
        assert text(refused) == "This record is not part of your access."
        scripts = [script for script in doc.iter("script")
                   if re.fullmatch(r"/static/js/panels\.js\?v=[0-9a-f]{12}", script.get("src", ""))]
        script = one(scripts, "versioned panels script")
        assert "defer" in script.attrib and not script.text and not len(script)
        # Wording is the panel's own: no dashes, nothing from an error page.
        assert "\u2014" not in source and "\u2013" not in source and "&mdash;" not in source
    anonymous = TestClient(app, follow_redirects=False).get("/login").text
    assert 'id="sheet"' not in anonymous
    assert not document_fromstring(anonymous).xpath("//*[@id='sheet']")


def test_record_pages_keep_the_content_security_policy(app, db, make_asset, admin_client):
    asset = make_asset(name="CSP check")
    response = admin_client.get(f"/assets/{asset.id}")
    policy = response.headers["content-security-policy"]
    assert "script-src 'self'" in policy and "style-src 'self'" in policy and "unsafe" not in policy
    assert response.headers["cache-control"] == "no-store"
    assert "vary" not in {k.lower() for k in response.headers.keys()} or "x-panel" not in response.headers["vary"].lower()


def test_panels_js_never_builds_markup_from_text():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "panels.js").read_text()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in src, banned
    assert 'fetch(path, {credentials: "same-origin", headers: {Accept: "text/html"}, redirect: "manual", cache: "no-store"})' in src
    assert "new DOMParser().parseFromString(html, \"text/html\")" in src
    assert "document.importNode(part, true)" in src


# --------------------------------------------------------------------------- quick add's server side
def test_quick_add_still_creates_exactly_one_record_and_answers_json(app, db, admin_client):
    data = {"csrf_token": admin_client.csrf_token, "name": "Panel Office", "kind": "Office"}
    first = admin_client.post("/quick/locations", data=data)
    assert first.status_code == 201 and first.json()["name"] == "Panel Office"
    second = admin_client.post("/quick/locations", data=data)
    assert second.status_code == 422
    assert db.query(Location).filter(Location.name == "Panel Office").count() == 1
    no_token = admin_client.post("/quick/locations", data={"name": "No token"})
    assert no_token.status_code in (400, 403)


def test_the_quick_add_forms_are_panels_with_a_head_and_a_close_button(admin_client):
    doc = document_fromstring(admin_client.get("/assets/new").text)
    for kind in ("supplier", "location", "person"):
        dialog = one(doc.xpath("//dialog[@id=$key]", key=f"quick-{kind}"), kind)
        assert "sheet" in dialog.classes
        form = one(dialog.xpath(".//form"), kind)
        assert form.xpath(".//input[@type='hidden' and @name='csrf_token']"), kind
        assert form.xpath(".//button[@data-dialog-cancel]"), kind


# --------------------------------------------------------------------------- script rules no server test reaches
def _src(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / "app" / "static" / "js" / name).read_text()


def test_quick_add_takes_the_full_pages_guard_mark_before_it_posts():
    body = _src("quick-add.js").split("async function handleSubmit", 1)[1].split("function attachVendorSuggestions", 1)[0]
    guard = body.index('if (form.hasAttribute("data-submitting")) return;')
    assert guard < body.index('form.setAttribute("data-submitting", "")') < body.index("await fetch(")
    assert 'form.removeAttribute("data-submitting")' in body[body.index("finally {"):]


def test_escape_belongs_to_an_open_dialog_alone():
    src = _src("app.js")
    handler = src.split("// ---- Escape closes one layer", 1)[1].split("document.querySelectorAll(\".tip\")", 1)[0]
    assert handler.index('if (document.querySelector("dialog[open]")) { return; }') < handler.index("closeMenus(null, true)")


def test_tab_wraps_inside_an_open_panel():
    src = _src("panels.js")
    block = src.split('if (event.key !== "Tab"', 1)[1].split("root.AssizioPanels", 1)[0]
    assert 'document.querySelector("dialog.sheet[open]")' in block
    assert "last.focus();" in block and "first.focus();" in block
    assert block.count("event.preventDefault();") >= 3
