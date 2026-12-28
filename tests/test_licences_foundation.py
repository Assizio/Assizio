"""Licences from Microsoft 365 (2.38.0, FINAL; trimmed to who holds what in 3.6.0, issue #418): leavers who still hold
a licence, who may see the pages, the leavers email alert kind, and that prices, costs, counts, renewals, the reclaim
CSV and the prices setting are gone.

Core's tests. Those that need ee/ are in ee/tests/test_licences_foundation.py.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.m365.services import licences
from app.models import LicenceProduct, SignInAccount, User
from tests.html_query import text  # noqa: F401
from tests.test_confirmation_foundation import OID, TENANT, _configure, _user  # noqa: F401
from tests.test_licences_import import E3, VISIO, run_import, standard_graph  # noqa: F401


def _setup(db, settings):
    """The standard import: OID[2]'s Entra account is switched off and nobody in the register."""
    _configure(db, settings)
    linked = _user(db, "linked@example.test", entra_tenant_id=TENANT, entra_object_id=OID[0])
    by_email = _user(db, "byemail@example.test")
    assert run_import(db, settings, standard_graph()).ok
    return linked, by_email


def _product(db, sku_id):
    return db.query(LicenceProduct).filter_by(sku_id=sku_id).one()


def _client(app, db, role):
    user = db.query(User).join(SignInAccount, SignInAccount.person_id == User.id).filter(
        SignInAccount.role == role).first() or _user(db, f"{role}@x.test", role=role)
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    client.csrf_token = response.json()["csrf"]
    return client


# ------------------------------------------------------------------ leavers who still hold a licence
def test_leaver_licences_lists_licences_held_by_switched_off_accounts(db, settings):
    _setup(db, settings)
    rows = licences.leaver_licences(db)
    assert [(r.holder.entra_object_id, r.product.sku_id, r.reason) for r in rows] == [(OID[2], E3, "switched_off")]
    assert rows[0].reason_label == "Entra account switched off"


@pytest.mark.parametrize("change,reason", [
    ({"is_active": False}, "register_inactive"),
    ({"entra_account_state": "disabled"}, "switched_off"),
    ({"entra_account_state": "not_found"}, "not_found")])
def test_a_matched_person_who_left_counts_as_a_leaver(db, settings, change, reason):
    linked, by_email = _setup(db, settings)
    for key, value in change.items():
        setattr(by_email, key, value)
    db.commit()
    rows = {(r.holder.entra_object_id, r.product.sku_id): r.reason for r in licences.leaver_licences(db)}
    assert rows == {(OID[2], E3): "switched_off", (OID[1], E3): reason, (OID[1], VISIO): reason}


def test_a_product_no_longer_listed_lists_no_leavers_but_any_listed_product_does(db, settings):
    _setup(db, settings)
    e3 = _product(db, E3)
    e3.capability_status = "Suspended"  # still listed: a leaver holding it is still worth knowing about
    db.commit()
    assert [r.product.sku_id for r in licences.leaver_licences(db)] == [E3]
    e3.gone_at = datetime(2026, 12, 1)
    db.commit()
    assert licences.leaver_licences(db) == []


def test_another_tenants_products_are_not_listed(db, settings):
    _setup(db, settings)
    db.add(LicenceProduct(tenant_id="99999999-2222-3333-4444-555555555555", sku_id=E3, sku_part_number="SPE_E3",
                          applies_to="User", capability_status="Enabled"))
    db.commit()
    assert [p.tenant_id for p in licences.products(db)] == [TENANT] * 3


def test_no_tenant_means_no_licences_anywhere(db):
    assert licences.products(db) == [] and licences.leaver_licences(db) == [] and licences.tenant(db) == ""


# ------------------------------------------------------------------ what was removed (#418)
def test_the_service_no_longer_offers_prices_costs_counts_renewals_or_the_csv():
    for name in ("prices_on", "save_settings", "save_price", "reclaim", "renewals", "csv_columns", "csv_rows",
                 "not_assigned", "usable", "SETTINGS_KEY", "Reclaim", "Unassigned"):
        assert not hasattr(licences, name), name


def test_the_removed_addresses_are_gone(app, db, settings):
    _setup(db, settings)
    e3 = _product(db, E3)
    admin = _client(app, db, "admin")
    assert admin.get("/licences.csv").status_code == 404
    assert admin.get("/licences/settings").status_code == 404
    for path in (f"/licences/{e3.id}/price", "/licences/settings"):
        response = admin.post(path, data={"csrf_token": admin.csrf_token, "price": "9", "prices": "on"})
        assert response.status_code in (404, 405), path
    assert not hasattr(LicenceProduct, "price")


def test_stored_prices_counts_and_renewals_never_appear(app, db, settings):
    _setup(db, settings)
    e3 = _product(db, E3)
    admin = _client(app, db, "admin")
    for path in ("/licences", f"/licences/{e3.id}"):
        response = admin.get(path)
        assert response.status_code == 200, path
        body = response.text
        for word in ("Bought", "Assigned</", "Not assigned", "Renews",
                     "reclaim", "Reclaim", "Price", "a month", "Download CSV", "/licences.csv", "/licences/settings"):
            assert word not in body, (path, word)
        # The removed count was labelled Assigned. The holder column is Assigned through.
        for element in document_fromstring(body).xpath("//*"):
            assert text(element) != "Assigned", (path, element.tag)


# ------------------------------------------------------------------ who sees what
@pytest.mark.parametrize("role,status", [("staff", 403), ("viewer", 403), ("editor", 200), ("admin", 200)])
def test_the_licence_pages_are_for_editors_and_admins(app, db, settings, role, status):
    _setup(db, settings)
    e3 = _product(db, E3)
    client = _client(app, db, role)
    for path in ("/licences", f"/licences/{e3.id}"):
        assert client.get(path).status_code == status, path


@pytest.mark.parametrize("role", ["staff", "viewer", "editor"])
def test_the_import_is_admin_only(app, db, settings, role):
    _setup(db, settings)
    client = _client(app, db, role)
    assert client.post("/licences/import", data={"csrf_token": client.csrf_token}).status_code == 403


def test_anonymous_callers_are_sent_to_sign_in_and_posts_need_the_csrf_token(app, db, settings):
    _setup(db, settings)
    anonymous = TestClient(app, follow_redirects=False)
    assert anonymous.get("/licences").status_code in (303, 401)
    admin = _client(app, db, "admin")
    assert admin.post("/licences/import", data={}).status_code in (400, 403)


def test_a_product_of_another_tenant_or_a_bad_id_is_not_found(app, db, settings):
    _setup(db, settings)
    other = LicenceProduct(tenant_id="99999999-2222-3333-4444-555555555555", sku_id=E3, sku_part_number="SPE_E3")
    db.add(other)
    db.commit()
    admin = _client(app, db, "admin")
    for path in (f"/licences/{other.id}", "/licences/abc", "/licences/99999999"):
        assert admin.get(path).status_code == 404, path


def test_admin_import_through_the_page(app, db, settings, run_jobs):
    _configure(db, settings)
    app.state.entra_client_factory = standard_graph().client
    admin = _client(app, db, "admin")
    response = admin.post("/licences/import", data={"csrf_token": admin.csrf_token})
    assert response.status_code == 303 and response.headers["location"] == "/licences"
    assert run_jobs() == 1
    assert db.query(LicenceProduct).filter_by(sku_id=E3).count() == 1
