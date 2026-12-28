"""Supplier and location pages with the 1.1 supplier due-diligence fields."""
from __future__ import annotations

from lxml.html import document_fromstring

from app.constants import RATING_LABELS, SUPPLIER_REVIEW_OUTCOMES
from app.models import Location, Supplier
from tests.html_query import one, text

SUPPLIER_POST = {
    "name": "Acme Cloud Ltd",
    "website": "https://acme.example",
    "privacy_url": "https://acme.example/privacy",
    "trust_url": "https://acme.example/trust",
    "country": "Ireland",
    "company_number": "IE123456",
    "contact_name": "Jane Roe",
    "contact_email": "jane@acme.example",
    "criticality": "2",
    "processes_personal_data": "on",
    "dpa_in_place": "on",
    "certifications": "ISO 27001, SOC 2",
    "review_outcome": "approved",
    "last_review_date": "2026-05-01",
    "next_review_date": "2027-05-01",
    "grc_reference": "GRC-42",
    "notes": "Preferred supplier.",
    "catalogue_key": "acme-cloud",
}


def _row_for(html, table_class, name):
    table = one([t for t in document_fromstring(html).iter("table") if table_class in t.classes], table_class)
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert {"Name", "Assets"} <= set(headings) and len(headings) == len(set(headings)), headings
    names = table.xpath("./tbody/tr/td[$pos]", pos=headings.index("Name") + 1)
    row = one([cell for cell in names if text(cell) == name], name).getparent()
    # DDR-018: skip the phone-only card cells, which have no heading.
    cells = dict(zip(headings, [c for c in row.findall("td") if not {"card-chip", "card-summary"} & set(c.classes)], strict=True))
    assert "num" in cells["Assets"].classes
    return {heading: text(cell) for heading, cell in cells.items()}


def _control(form, name):
    field = one(form.xpath(".//*[@name=$name]", name=name), name)
    assert field.get("id") == name
    assert text(one(form.xpath(".//label[@for=$name]", name=name), f"{name} label"))
    return field


# ------------------------------------------------------------------- supplier


def test_supplier_form_page_renders_with_suggestions_hook(admin_client):
    response = admin_client.get("/suppliers/new")
    assert response.status_code == 200
    html = response.text
    assert "data-vendor-suggest" in html
    # DDR-021: no "i" buttons on a form; the guidance that matters sits under its field.
    assert "tip-btn" not in html and 'class="form-sheet"' in html
    assert "High and Critical suppliers need a yearly review." in html


def test_supplier_create_round_trips_new_fields(admin_client, db):
    response = admin_client.post(
        "/suppliers/new", data={**SUPPLIER_POST, "csrf_token": admin_client.csrf_token}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/suppliers"
    supplier = db.query(Supplier).filter_by(name="Acme Cloud Ltd").one()
    assert supplier.country == "Ireland"
    assert supplier.criticality == 2
    assert supplier.certifications == ["ISO 27001", "SOC 2"]
    assert supplier.review_outcome == "approved"
    assert supplier.processes_personal_data and supplier.dpa_in_place
    # vendors.json is absent in this checkout, so the built-in catalogue is empty and
    # the service deliberately drops an unknown catalogue key rather than store it
    assert supplier.catalogue_key is None

    response = admin_client.get(f"/suppliers/{supplier.id}/edit")
    assert response.status_code == 200
    action = f"/suppliers/{supplier.id}/edit"
    form = one(document_fromstring(response.text).xpath("//form[@method='post'][@action=$url]", url=action), action)
    for name in ("country", "company_number", "privacy_url", "trust_url", "contact_email", "certifications",
                 "last_review_date", "next_review_date", "grc_reference"):
        field = _control(form, name)
        assert field.tag == "input" and field.get("value") == SUPPLIER_POST[name], name
    for name in ("criticality", "review_outcome"):
        select = _control(form, name)
        assert select.tag == "select"
        assert one(select.xpath(".//option[@selected]"), name).get("value") == SUPPLIER_POST[name]
    for name in ("processes_personal_data", "dpa_in_place"):
        box = _control(form, name)
        assert box.tag == "input" and box.get("type") == "checkbox" and "checked" in box.attrib, name
    one(form.xpath(".//input[@type='hidden'][@name='catalogue_key']"), "catalogue key")
    assert text(_control(form, "notes")) == SUPPLIER_POST["notes"]


def test_suppliers_list_counts_and_outcome_badges(admin_client, db, make_asset):
    unreviewed = Supplier(name="Alpha Hosting")
    reviewed = Supplier(name="Beta Cloud", review_outcome="approved", criticality=3)
    db.add_all([unreviewed, reviewed])
    db.commit()
    make_asset(name="A1", supplier_id=unreviewed.id)
    make_asset(name="A2", supplier_id=unreviewed.id)
    make_asset(name="B1", supplier_id=reviewed.id)

    response = admin_client.get("/suppliers")
    assert response.status_code == 200
    html = response.text
    assert "tip-page_suppliers" in html

    alpha = _row_for(html, "supplier-portfolio", "Alpha Hosting")
    assert alpha["Last review outcome"] == "Not reviewed"
    assert alpha["Criticality"] == "Not rated"
    assert alpha["Assets"] == "2"

    beta = _row_for(html, "supplier-portfolio", "Beta Cloud")
    assert beta["Last review outcome"] == SUPPLIER_REVIEW_OUTCOMES["approved"]
    assert beta["Criticality"] == RATING_LABELS[3]
    assert beta["Assets"] == "1"


# ------------------------------------------------------------------ locations


def test_locations_list_counts(admin_client, db, make_asset):
    location = Location(name="HQ Office", kind="Office", address="1 Main Street")
    db.add(location)
    db.commit()
    make_asset(name="L1", location_id=location.id)
    make_asset(name="L2", location_id=location.id)

    response = admin_client.get("/locations")
    assert response.status_code == 200
    html = response.text
    assert "The sites and rooms where physical assets are kept" in html
    assert "tip-page_locations" in html
    row = _row_for(html, "locations-list", "HQ Office")
    assert row["Assets"] == "2"


def test_location_form_offers_kind_suggestions(admin_client):
    response = admin_client.get("/locations/new")
    assert response.status_code == 200
    html = response.text
    doc = document_fromstring(html)
    one(doc.xpath("//input[@name='kind'][@list='location-kinds']"), "location kind")
    choices = one(doc.xpath("//datalist[@id='location-kinds']"), "location kinds")
    for kind in (
        "Office",
        "Data centre",
        "Comms room",
        "Secure storage",
        "Cloud region",
        "Home worker",
        "Third-party site",
    ):
        assert choices.xpath(".//option[@value=$kind]", kind=kind), kind
