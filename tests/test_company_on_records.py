"""Company on the records (2.47.0, issue 80; docs/TENANTS-ROLES-SPEC.md design call 5 and Task X3): the asset form's
Company select (new, edit, a refused value, absent with one company), the audit entry on a move, the asset and person
pages' Company line only with two companies, the API's company field, and the CSV's company column (#273, 3.1.0)."""
from __future__ import annotations

from tests.asset_edit import edit_asset
import csv
import html
import io
import re

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AuditEvent, User
from app.models import issue_token
from app.platform.services import companies
from tests.html_query import one, text
from tests import paid_rows

TENANT = "11111111-2222-3333-4444-555555555555"
OBJECT = "66666666-7777-8888-9999-aaaaaaaaaaaa"


def _second(db, name: str = "Northwind Ltd"):
    company = paid_rows.create_company(db, name, "test")
    db.commit()
    return company


def _form(client, **fields) -> dict:
    data = {"csrf_token": client.csrf_token, "name": "Laptop", "category": "hardware", "lifecycle_stage": "in_use",
            "classification": "Internal", "currency": "GBP"}
    data.update(fields)
    return data


def _moves(db, asset_id: int) -> list[AuditEvent]:
    db.expire_all()
    return [e for e in db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset_id).all()
            if e.changes and "company" in e.changes]


# ------------------------------------------------------------------ the asset form, two companies

def _check_company_choice(page, action, selected, *others):
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@method='post' and @action=$url]", url=action), action)
    select = one(form.xpath(".//select[@name='company_id']"), "company select")
    assert select.get("id") and "multiple" not in select.attrib
    assert text(one(form.xpath(".//label[@for=$id]", id=select.get("id")), "company label")) == "Company"
    for company in (selected, *others):
        option = one(select.xpath(".//option[@value=$id]", id=str(company.id)), company.name)
        assert text(option) == company.name
        assert html.escape(company.name) in page
        assert ("selected" in option.attrib) == (company.id == selected.id)
    assert one(select.xpath(".//option[@selected]"), "selected company").get("value") == str(selected.id)


def _no_company_field(page):
    assert 'name="company_id"' not in page
    assert not document_fromstring(page).xpath("//*[@name='company_id']")


def test_the_new_asset_form_offers_every_company_with_the_first_selected(admin_client, db):
    first = companies.first_company(db)
    other = _second(db)
    page = admin_client.get("/assets/new")
    assert page.status_code == 200
    _check_company_choice(page.text, "/assets/new", first, other)


def test_a_new_asset_takes_the_company_the_form_chose(admin_client, db):
    other = _second(db)
    response = admin_client.post("/assets/new", data=_form(admin_client, company_id=str(other.id)))
    assert response.status_code == 303
    db.expire_all()
    assert db.query(Asset).filter(Asset.name == "Laptop").one().company_id == other.id


@pytest.mark.parametrize("value", ["999999", "acme", ""])
def test_a_company_the_list_does_not_hold_is_the_fields_error_and_changes_nothing(admin_client, db, value):
    _second(db)
    before = db.query(Asset).count()
    response = admin_client.post("/assets/new", data=_form(admin_client, company_id=value))
    assert response.status_code == 200
    assert "Choose a company from the list." in response.text
    db.expire_all()
    assert db.query(Asset).count() == before


def test_the_edit_form_selects_the_assets_company(admin_client, db, make_asset):
    other = _second(db)
    asset = make_asset(name="Desk PC", company_id=other.id)
    assert admin_client.get(f"/assets/{asset.id}/edit").status_code == 404
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.company_id = other.id
    db.commit()
    action = f"/assets/{asset.id}/edit"
    _check_company_choice(admin_client.get(action).text, action, other)


def test_an_edit_moves_the_asset_to_the_chosen_company_and_audits_the_move(admin_client, db, make_asset):
    first = companies.first_company(db)
    other = _second(db)
    asset = make_asset(name="Desk PC", company_id=first.id)
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data=_form(admin_client, name="Desk PC",
                                                                          company_id=str(other.id)))
    assert response.status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == other.id
    moves = _moves(db, asset.id)
    assert len(moves) == 1
    assert moves[0].changes == {"company": [first.name, other.name]}
    assert moves[0].actor == "admin@example.test"


def test_an_edit_with_a_refused_company_changes_nothing(admin_client, db, make_asset):
    first = companies.first_company(db)
    _second(db)
    asset = make_asset(name="Desk PC", company_id=first.id)
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data=_form(admin_client, name="Renamed",
                                                                          company_id="999999"))
    assert response.status_code == 200
    assert "Choose a company from the list." in response.text
    db.expire_all()
    fresh = db.get(Asset, asset.id)
    assert fresh.company_id == first.id and fresh.name == "Desk PC"
    assert _moves(db, asset.id) == []


def test_an_edit_to_the_same_company_writes_no_move(admin_client, db, make_asset):
    first = companies.first_company(db)
    _second(db)
    asset = make_asset(name="Desk PC", company_id=first.id)
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data=_form(admin_client, name="Desk PC",
                                                                          company_id=str(first.id)))
    assert response.status_code == 303
    assert _moves(db, asset.id) == []


# ------------------------------------------------------------------ one company: nothing changes

def test_with_one_company_the_form_has_no_company_field_and_an_edit_leaves_it_alone(admin_client, db, make_asset):
    first = companies.first_company(db)
    asset = make_asset(name="Desk PC", company_id=first.id)
    _no_company_field(admin_client.get("/assets/new").text)
    _no_company_field(admin_client.get(f"/assets/{asset.id}/edit").text)
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data=_form(admin_client, name="Renamed"))
    assert response.status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == first.id


def test_with_one_company_a_new_asset_takes_the_first_company(admin_client, db):
    first = companies.first_company(db)
    response = admin_client.post("/assets/new", data=_form(admin_client))
    assert response.status_code == 303
    db.expire_all()
    assert db.query(Asset).filter(Asset.name == "Laptop").one().company_id == first.id


# ------------------------------------------------------------------ the Company lines

def _check_fact(page, label, value):
    doc = document_fromstring(page)
    term = one([dt for dt in doc.xpath("//*[@data-panel-summary]//dl//dt") if text(dt) == label], label)
    assert not (term.tail or "").strip()
    definition = one(term.xpath("following-sibling::*[1][self::dd]"), label)
    assert text(definition) == value
    assert html.escape(value) in page


def _no_fact(page, label):
    assert label not in [text(dt) for dt in document_fromstring(page).iter("dt")]


def test_the_asset_page_names_the_company_only_with_two_companies(admin_client, db, make_asset):
    first = companies.first_company(db)
    asset = make_asset(name="Desk PC", company_id=first.id)
    _no_fact(admin_client.get(f"/assets/{asset.id}").text, "Company")
    _second(db)
    page = admin_client.get(f"/assets/{asset.id}").text
    _check_fact(page, "Company", first.name)


def test_the_person_page_names_the_company_and_the_tenant_only_with_two_companies(admin_client, db):
    first = companies.first_company(db)
    other = _second(db)
    person = User(email="pat@example.test", display_name="Pat Person", role="viewer", is_active=True,
                  company_id=other.id, entra_tenant_id=TENANT, entra_object_id=OBJECT)
    unlinked = User(email="una@example.test", display_name="Una Unlinked", role="viewer", is_active=True,
                    company_id=first.id)
    db.add_all([person, unlinked])
    db.commit()
    page = admin_client.get(f"/people/{person.id}").text
    _check_fact(page, "Company", other.name)
    _check_fact(page, "Microsoft tenant ID", TENANT)
    _no_fact(admin_client.get(f"/people/{unlinked.id}").text, "Microsoft tenant ID")


def test_the_person_page_has_no_company_line_with_one_company(admin_client, db):
    first = companies.first_company(db)
    person = User(email="pat@example.test", display_name="Pat Person", role="viewer", is_active=True,
                  company_id=first.id, entra_tenant_id=TENANT, entra_object_id=OBJECT)
    db.add(person)
    db.commit()
    page = admin_client.get(f"/people/{person.id}").text
    _no_fact(page, "Company")
    _no_fact(page, "Microsoft tenant ID")


# ------------------------------------------------------------------ the API and the CSV

def test_the_api_names_the_company_of_every_asset_with_one_company_too(app, db, make_asset):
    first = companies.first_company(db)
    make_asset(name="Desk PC", company_id=first.id)
    other = _second(db)
    make_asset(name="Lab PC", company_id=other.id)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    _, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    body = client.get("/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}).json()
    by_name = {item["name"]: item for item in body["items"]}
    assert by_name["Desk PC"]["company"] == first.name
    assert "Lab PC" not in by_name
    admin.company_id = other.id
    db.commit()
    body = client.get("/api/v1/assets", headers={"Authorization": f"Bearer {plaintext}"}).json()
    assert [(item["name"], item["company"]) for item in body["items"]] == [("Lab PC", other.name)]


def _import(client, text: str):
    response = client.post("/import/assets", data={"csrf_token": client.csrf_token},
                           files={"file": ("assets.csv", text.encode("utf-8"), "text/csv")})
    assert response.status_code == 200
    fields = document_fromstring(response.text).xpath("//*[@name='token']")
    if not fields:
        return response, None
    field = one(fields, "import token")
    assert field.tag == "input" and field.get("type") == "hidden"
    form = one(field.xpath("ancestor::form[@method='post' and @action='/import/assets']"), "apply import")
    one(form.xpath(".//input[@type='checkbox' and @name='confirm' and @value='1']"), "confirm import")
    token = field.get("value") or None
    assert token is None or re.fullmatch(r'[^"]+', token)
    return response, token


def test_the_csv_writes_the_company_last_and_an_export_imports_again_unchanged(admin_client, db, make_asset):
    """#273 (3.1.0): the export's last column is the company by name, and the import accepts it."""
    other = _second(db)
    asset = make_asset(name="Lab PC")
    asset.company_id = other.id
    db.commit()
    assert "Lab PC" not in admin_client.get("/export/assets.csv").text
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.company_id = other.id
    db.commit()
    exported = admin_client.get("/export/assets.csv").text
    rows = list(csv.reader(io.StringIO(exported.lstrip("\ufeff"))))
    assert rows[0][-1] == "company"
    assert next(r for r in rows[1:] if r[1] == "Lab PC")[-1] == other.name
    page, token = _import(admin_client, exported.lstrip("\ufeff"))
    assert token, page.text
    assert admin_client.post("/import/assets", data={"csrf_token": admin_client.csrf_token, "token": token,
                                                     "confirm": "1"}).status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == other.id
    assert _moves(db, asset.id) == []


def test_an_import_creates_and_moves_assets_by_company_name_and_audits_the_move(admin_client, db, make_asset):
    first = companies.first_company(db)
    other = _second(db)
    asset = make_asset(name="Desk PC")
    assert asset.company_id == first.id
    _page, token = _import(admin_client, f"asset_tag,name,category,company\n{asset.asset_tag},Desk PC,hardware,"
                                         f"northwind ltd\n,New laptop,hardware,{other.name}\n,Blank laptop,hardware,\n")
    assert token
    admin_client.post("/import/assets", data={"csrf_token": admin_client.csrf_token, "token": token, "confirm": "1"})
    db.expire_all()
    assert db.get(Asset, asset.id).company_id == other.id and len(_moves(db, asset.id)) == 1
    assert db.query(Asset).filter_by(name="New laptop").one().company_id == other.id
    assert db.query(Asset).filter_by(name="Blank laptop").one().company_id == first.id


def test_an_import_refuses_a_company_it_does_not_know(admin_client, db):
    page, token = _import(admin_client, "asset_tag,name,category,company\n,New laptop,hardware,Nowhere plc\n")
    assert token is None
    assert "Row 2: Company &#39;Nowhere plc&#39; is not a known company." in page.text \
        or "Row 2: Company 'Nowhere plc' is not a known company." in page.text
