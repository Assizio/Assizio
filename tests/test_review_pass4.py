"""Regression tests for the findings of code review pass 4 (page and route logic)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from lxml.html import document_fromstring
from sqlalchemy import event

from app import constants
from app.models import Asset, Contract, ContractAsset, SoftwareRequest, Supplier, User
from app.reporting.routes.dashboard import _TILES as TILES
from tests.html_query import one

from .test_requests_pages import all_reviews, base_form


def _count_queries(app):
    """Context manager that counts SQL statements on the app's engine."""
    class Counter:
        def __enter__(self):
            self.n = 0
            event.listen(app.state.engine, "before_cursor_execute", self._hit)
            return self

        def _hit(self, *args, **kwargs):
            self.n += 1

        def __exit__(self, *exc):
            event.remove(app.state.engine, "before_cursor_execute", self._hit)
    return Counter()


# ------------------------------------------------ medium: non-finite money
@pytest.mark.parametrize("value", ["1e999", "nan", "-inf"])
def test_contract_cost_must_be_finite(admin_client, db, value):
    r = admin_client.post("/contracts/new", data={
        "csrf_token": admin_client.csrf_token, "name": f"C {value}", "kind": "licence", "status": "upcoming",
        "currency": "GBP", "annual_cost": value})
    assert r.status_code == 200 and "Annual cost must be an ordinary number." in r.text
    assert db.query(Contract).count() == 0


@pytest.mark.parametrize("value", ["1e999", "nan"])
def test_asset_purchase_cost_must_be_finite(admin_client, db, value):
    r = admin_client.post("/assets/new", data={
        "csrf_token": admin_client.csrf_token, "name": "Laptop", "category": "hardware",
        "lifecycle_stage": "in_use", "currency": "GBP", "purchase_cost": value})
    assert r.status_code == 200 and "Purchase cost must be an ordinary number." in r.text
    assert db.query(Asset).count() == 0


# ------------------------------------------------ medium: request asset link on create
def test_new_request_cannot_link_an_asset_through_the_form(admin_client, db, make_asset):
    asset = make_asset(name="Someone else's asset")
    form = base_form(asset_id=str(asset.id), decision="denied", fs_ticket="SR-4040")
    form.update(all_reviews())
    r = admin_client.post("/requests/new", data={**form, "csrf_token": admin_client.csrf_token})
    assert r.status_code == 303
    assert db.query(SoftwareRequest).filter_by(fs_ticket="SR-4040").one().asset_id is None


# ------------------------------------------------ low: N+1 queries
def test_contract_list_and_renewals_do_not_query_per_row(app, admin_client, db):
    today = date.today()
    for i in range(15):
        supplier = Supplier(name=f"Supplier {i}")
        owner = User(email=f"o{i}@example.test", display_name=f"Owner {i}", role="viewer")
        db.add_all([supplier, owner])
        db.flush()
        db.add(Contract(name=f"Contract {i}", kind="licence", status="upcoming", currency="GBP",
                        end_date=today + timedelta(days=10 + i), supplier_id=supplier.id, owner_id=owner.id))
    db.commit()
    for path in ("/contracts", "/renewals"):
        with _count_queries(app) as counter:
            assert admin_client.get(path).status_code == 200
        assert counter.n < 15, f"{path}: {counter.n} queries for 15 rows"


def test_contract_detail_offers_unlinked_assets_only(admin_client, db, make_asset):
    linked, free = make_asset(name="Linked"), make_asset(name="Free")
    contract = Contract(name="Support", kind="support", status="upcoming", currency="GBP")
    db.add(contract)
    db.flush()
    db.add(ContractAsset(contract_id=contract.id, asset_id=linked.id))
    db.commit()
    page = admin_client.get(f"/contracts/{contract.id}").text
    doc = document_fromstring(page)
    action = f"/contracts/{contract.id}/assets"
    form = one(doc.xpath("//form[@method='post'][@action=$url]", url=action), "link asset form")
    choices = one(form.xpath(".//select[@name='asset_id']"), "asset choices")
    assert str(free.id) in choices.xpath(".//option/@value")
    assert str(linked.id) not in doc.xpath("//option/@value")


# ------------------------------------------------ low: renewal tiles link to matching lists
def test_renewal_tiles_link_to_lists_with_the_same_count(admin_client, db):
    today = date.today()
    for days in (-5, 30, 120, 300):
        db.add(Contract(name=f"Ends {days}", kind="licence", status="upcoming", currency="GBP",
                        end_date=today + timedelta(days=days)))
    db.commit()
    links = {key: url for key, _label, _tone, url in TILES}
    assert links["renewals_due"] == f"/contracts?due={constants.WARNING_DAYS}"
    assert str(constants.WARNING_DAYS) in ("30", "60", "90")  # values the contract list accepts
    due = admin_client.get(links["renewals_due"]).text
    overdue = admin_client.get(links["renewals_overdue"]).text
    assert "Ends 30" in due and "Ends 120" not in due and "Ends -5" not in due
    assert "Ends -5" in overdue and "Ends 30" not in overdue


# ------------------------------------------------ low: audit dates
@pytest.mark.parametrize("query,message", [
    ("from=2026-13-45", "From date must be a real date"),
    ("to=not-a-date", "To date must be a real date"),
    ("from=2026-11-10&to=2026-11-01", "To date is before the From date."),
])
def test_bad_audit_dates_are_reported_and_show_no_events(admin_client, db, query, message):
    from app.platform.services import audit

    audit.record(db, "someone@example.test", "update", "asset", 1, "Marker event for the audit test")
    db.commit()
    assert "Marker event for the audit test" in admin_client.get("/audit").text
    page = admin_client.get(f"/audit?{query}")
    assert page.status_code == 200 and message in page.text
    assert "No events are shown until the dates are corrected." in page.text
    assert "Marker event for the audit test" not in page.text


def test_good_audit_dates_still_work(admin_client):
    today = date.today().isoformat()
    page = admin_client.get(f"/audit?from={today}&to={today}").text
    assert "must be a real date" not in page
