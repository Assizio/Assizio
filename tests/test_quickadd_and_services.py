"""Inline-create endpoints, supplier validation and vendor catalogue (1.1)."""

from __future__ import annotations

import json
from datetime import date

import pytest

from app.models import AuditEvent, Location, Supplier, User
from app.register.services import suppliers as sup_service
from app.register.services import vendor_catalogue
from tests.test_auth_dashboard import csrf_from


def _viewer_client(app, db):
    from fastapi.testclient import TestClient

    viewer = User(email="viewer@example.test", display_name="Viewer", role="viewer", password_hash=None)
    db.add(viewer)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    client.post(f"/test/sign-in/{viewer.id}")
    return client


# ------------------------------------------------------------- quick add
def test_quick_supplier_creates_and_audits(admin_client, db):
    r = admin_client.post("/quick/suppliers", data={
        "csrf_token": admin_client.csrf_token, "name": "Tenable", "website": "https://www.tenable.com",
        "privacy_url": "https://www.tenable.com/privacy-policy", "certifications": "ISO 27001, SOC 2, iso 27001",
    })
    assert r.status_code == 201, r.text
    body = r.json()
    supplier = db.get(Supplier, body["id"])
    assert supplier.name == "Tenable" and supplier.certifications == ["ISO 27001", "SOC 2"]
    event = db.query(AuditEvent).filter_by(entity_type="supplier", entity_id=supplier.id).one()
    assert event.action == "create"


def test_quick_supplier_rejects_duplicate_name_ignoring_case(admin_client, db):
    db.add(Supplier(name="Tenable"))
    db.commit()
    r = admin_client.post("/quick/suppliers", data={"csrf_token": admin_client.csrf_token, "name": "tenable"})
    assert r.status_code == 422
    assert r.json() == {"errors": ["A supplier with that name already exists."]}


def test_quick_supplier_rejects_script_urls(admin_client):
    r = admin_client.post("/quick/suppliers", data={
        "csrf_token": admin_client.csrf_token, "name": "X", "website": "javascript:alert(1)"})
    assert r.status_code == 422
    assert "Website" in r.json()["errors"][0]


def test_quick_endpoints_need_csrf_and_editor(app, admin_client, db):
    assert admin_client.post("/quick/suppliers", data={"name": "NoToken"}).status_code == 403
    viewer = _viewer_client(app, db)
    # The viewer has no quick-add form. Use the session token in the account menu.
    token = csrf_from(viewer.get("/assets").text, "/logout")
    for path in ("/quick/suppliers", "/quick/locations", "/quick/people"):
        assert viewer.post(path, data={"csrf_token": token, "name": "X"}).status_code == 403
    assert viewer.get("/quick/vendor-catalogue?q=ten").status_code == 403


def test_quick_location_and_person(admin_client, db):
    r = admin_client.post("/quick/locations", data={"csrf_token": admin_client.csrf_token, "name": "Leatherhead HQ", "kind": "Office"})
    assert r.status_code == 201
    assert db.get(Location, r.json()["id"]).kind == "Office"
    r = admin_client.post("/quick/people", data={"csrf_token": admin_client.csrf_token,
                                                 "email": "New.Person@Example.test", "display_name": "New Person"})
    assert r.status_code == 201
    person = db.get(User, r.json()["id"])
    assert (person.email, person.role, person.password_hash) == ("new.person@example.test", "staff", None)
    r = admin_client.post("/quick/people", data={"csrf_token": admin_client.csrf_token,
                                                 "email": "new.person@example.test", "display_name": "Again"})
    assert r.status_code == 422


def test_quick_csrf_header_is_accepted(admin_client, db):
    r = admin_client.post("/quick/locations", data={"name": "Comms room 1"},
                          headers={"X-CSRF-Token": admin_client.csrf_token})
    assert r.status_code == 201


# ------------------------------------------------------------- supplier rules
def test_supplier_next_review_defaults_to_a_year_after_last(db):
    values, errors = sup_service.validate_supplier_form({"name": "A", "last_review_date": "2026-01-10"}, db, None)
    assert errors == []
    assert values["next_review_date"] == date(2027, 1, 10)


@pytest.mark.parametrize("form,message", [
    ({"name": "A", "criticality": "5"}, "Criticality must be from 1 to 4, or blank."),
    ({"name": "A", "criticality": "\u0663"}, "Criticality must be from 1 to 4, or blank."),  # Arabic-Indic digit
    ({"name": "A", "review_outcome": "great"}, "Review outcome must be one of the listed options, or blank."),
    ({"name": "A", "contact_email": "nope"}, "Contact email must look like a valid email address."),
    ({"name": "A", "last_review_date": "2026-05-01", "next_review_date": "2026-01-01"},
     "Next review date must be on or after the last review date."),
])
def test_supplier_validation_errors(db, form, message):
    _values, errors = sup_service.validate_supplier_form(form, db, None)
    assert errors == [message]


def test_unknown_catalogue_key_is_dropped(db):
    values, errors = sup_service.validate_supplier_form({"name": "A", "catalogue_key": "not-a-key"}, db, None)
    assert errors == [] and values["catalogue_key"] is None


# ------------------------------------------------------------- vendor catalogue
def test_catalogue_search_prefix_first(tmp_path, monkeypatch):
    data = {"checked": "2026-11-19", "vendors": [
        {"key": "tenable", "name": "Tenable", "website": "https://www.tenable.com", "aliases": ["Nessus"]},
        {"key": "sentinelone", "name": "SentinelOne", "website": "https://www.sentinelone.com"},
        {"key": "atten", "name": "Atten Ltd", "website": "https://atten.example"},
    ]}
    path = tmp_path / "vendors.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(vendor_catalogue, "DATA_FILE", path)
    vendor_catalogue._load.cache_clear()
    try:
        names = [e["name"] for e in vendor_catalogue.search("ten")]
        assert names == ["Tenable", "Atten Ltd"]  # prefix match before substring match; "SentinelOne" has no "ten"
        assert vendor_catalogue.search("nessus")[0]["key"] == "tenable"
        assert vendor_catalogue.search("t") == []
        assert "aliases" not in vendor_catalogue.get("tenable")
        assert vendor_catalogue.checked_on() == "2026-11-19"
    finally:
        vendor_catalogue._load.cache_clear()
