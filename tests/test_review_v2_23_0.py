"""Regression tests for the bugs fixed after the code review of 2.23.0 (released as 2.23.1).

One test (or one parametrised group) per fix; each fails on the 2.23.0 code.

Core's tests. Those that need ee/ are in ee/tests/test_review_v2_23_0.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import event, text

from app.collaboration.services import checkouts as co
from app.connectors import reconcile
from app.connectors.services import source_presence
from app.models import Asset, AuditEvent, Location, SourceRecord, Supplier, User, issue_token, utcnow
from app.register.services import custom_fields, saved_filters


ROOT = Path(__file__).resolve().parents[1]


def _token(db, *scopes, email="admin@example.test", name="Integration") -> str:
    creator = db.query(User).filter_by(email=email).one()
    _row, plaintext = issue_token(db, name, creator, scopes)
    db.commit()
    return plaintext


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ write API: retire and check-outs
def test_the_api_retire_route_refuses_a_checked_out_device(client, db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    alice = User(email="alice@example.test", display_name="Alice", role="viewer", is_active=True)
    db.add(alice)
    db.commit()
    laptop = make_asset(name="Laptop")
    co.check_out(db, laptop, alice, admin, {})
    db.commit()
    token = _token(db, "assets:retire")

    response = client.post(f"/api/v1/assets/{laptop.id}/retire", headers=_bearer(token))
    assert response.status_code == 400
    assert "Record its return before retiring" in response.json()["errors"][0]
    db.expire_all()
    assert db.get(Asset, laptop.id).lifecycle_stage == "in_use"
    assert db.query(AuditEvent).filter_by(action="retire", entity_id=laptop.id).count() == 0

    co.record_return(db, laptop, admin, {})
    db.commit()
    assert client.post(f"/api/v1/assets/{laptop.id}/retire", headers=_bearer(token)).status_code == 200
    db.expire_all()
    assert db.get(Asset, laptop.id).lifecycle_stage == "retired"


# ------------------------------------------------------------------ write API: detail and custom fields
def test_the_write_api_takes_the_category_s_detail_and_custom_fields(client, db, make_asset):
    custom_fields.add(db, "Cost centre", "text", ["hardware"], True, "", None, "admin@example.test", key="cost_centre")
    db.commit()
    token = _token(db, "assets:create", "assets:update")
    body = {"name": "API laptop", "category": "hardware", "classification": "Internal",
            "detail_disk_encryption": "yes", "custom_cost_centre": "CC-7"}
    response = client.post("/api/v1/assets", json=body, headers=_bearer(token))
    assert response.status_code == 201, response.text
    asset = db.get(Asset, response.json()["id"])
    assert asset.attributes["details"]["disk_encryption"] == "yes"
    assert asset.attributes["custom"]["cost_centre"] == "CC-7"

    changed = client.patch(f"/api/v1/assets/{asset.id}", json={"custom_cost_centre": "CC-8"},
                           headers={**_bearer(token), "If-Match": response.headers["ETag"]})
    assert changed.status_code == 200, changed.text
    db.expire_all()
    assert db.get(Asset, asset.id).attributes["custom"]["cost_centre"] == "CC-8"

    # A field that belongs to another category is still unknown.
    other = client.post("/api/v1/assets", json={**body, "category": "software", "detail_disk_encryption": "yes"},
                        headers=_bearer(token))
    assert other.status_code == 400 and "Unknown field" in other.json()["detail"]


def test_the_migration_guard_names_no_command_that_does_not_exist():
    assert "app.cli migrate" not in (ROOT / "app" / "migrations" / "env.py").read_text()


def test_a_saved_filter_name_whose_lower_case_is_longer_is_refused():
    with pytest.raises(saved_filters.SavedFilterError, match="at most"):
        saved_filters.clean_name("\u0130" * saved_filters.MAX_NAME)


def test_back_dated_check_outs_are_documented_as_noon():
    assert "noon" in co._parse_when.__doc__


# ------------------------------------------------------------------ retire limit
def test_retired_assets_do_not_raise_the_retire_limit(db, make_asset):
    for n in range(200):
        asset = make_asset(name=f"old{n}", category="virtual", lifecycle_stage="retired")
        db.add(SourceRecord(source="vcenter", external_id=f"old{n}", asset_id=asset.id, synced_at=utcnow()))
    for n in range(50):
        asset = make_asset(name=f"vm{n}", category="virtual")
        db.add(SourceRecord(source="vcenter", external_id=f"vm{n}", asset_id=asset.id, synced_at=utcnow()))
    db.commit()
    assert source_presence.retire_limit(db, "vcenter") == source_presence.RETIRE_FLOOR  # not 25


# ------------------------------------------------------------------ placeholder serials
@pytest.mark.parametrize("serial", ["00000000", "0000", "xxxxxxxx", " 11111111 "])
def test_a_serial_of_one_repeated_character_is_a_placeholder(serial):
    assert reconcile._serial_key(serial) is None


def test_two_machines_with_an_all_zero_serial_are_not_merged(db, make_asset):
    make_asset(name="kiosk-01", serial_number="00000000", hostname="kiosk-01")
    device = reconcile.DiscoveredDevice(source="defender", external_id="k2", serial_number="00000000",
                                        hostname="kiosk-02")
    asset, _reason = reconcile.match_asset(db, device)
    assert asset is None


# ------------------------------------------------------------------ a second create at the same moment
def test_a_duplicate_supplier_or_location_from_a_double_click_is_a_message_not_an_error(admin_client, db,
                                                                                          monkeypatch):
    from app.register.routes import lookups
    from app.register.services import suppliers as suppliers_service

    db.add(Supplier(name="Acme"))
    db.add(Location(name="HQ"))
    db.commit()
    real_supplier, real_location = suppliers_service.validate_supplier_form, lookups._validate_location_form

    def no_duplicate_check(real):  # the second click passed the check before the first one committed
        def wrapper(form, session, existing):
            values, errors = real(form, session, existing)
            return values, [e for e in errors if "already" not in e]
        return wrapper

    monkeypatch.setattr(suppliers_service, "validate_supplier_form", no_duplicate_check(real_supplier))
    monkeypatch.setattr(lookups, "_validate_location_form", no_duplicate_check(real_location))
    token = admin_client.csrf_token
    response = admin_client.post("/suppliers/new", data={"csrf_token": token, "name": "Acme"})
    assert response.status_code == 303 and response.headers["location"] == "/suppliers"
    response = admin_client.post("/locations/new", data={"csrf_token": token, "name": "HQ", "kind": "office"})
    assert response.status_code == 303 and response.headers["location"] == "/locations"
    quick = admin_client.post("/quick/suppliers", data={"csrf_token": token, "name": "Acme"})
    assert quick.status_code == 422 and "already exists" in quick.json()["errors"][0]


# ------------------------------------------------------------------ API tokens page
def test_the_api_tokens_page_loads_creators_in_one_query(app, admin_client, db):
    def count_for(creators: int) -> int:
        for n in range(creators):
            person = User(email=f"maker{creators}-{n}@example.test", display_name=f"Maker {n}", role="admin",
                          is_active=True)
            db.add(person)
            db.flush()
            issue_token(db, f"t{creators}-{n}", person, ("read",))
        db.commit()
        statements: list[str] = []
        listener = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(app.state.engine, "before_cursor_execute", listener)
        try:
            assert admin_client.get("/admin/tokens").status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", listener)
        return len(statements)

    assert count_for(2) == count_for(6)


# ------------------------------------------------------------------ team members
def test_an_impossible_member_id_gives_the_team_page_s_own_message(admin_client, db):
    from app.register.services import teams

    team, errors = teams.create(db, "Finance", "admin@example.test")
    db.commit()
    assert not errors
    response = admin_client.post(f"/teams/{team.id}/members", data={"csrf_token": admin_client.csrf_token,
                                                                    "user_id": "99999999999"})
    assert response.status_code == 303 and response.headers["location"] == f"/teams/{team.id}"


# ------------------------------------------------------------------ check-out evidence CSV
def test_the_check_out_csv_holds_every_row_past_the_page_limit(admin_client, db, make_asset):
    laptop = make_asset(name="Laptop")
    db.execute(text(
        "INSERT INTO asset_checkouts (asset_id, recipient_email, recipient_name, checked_out_at, checked_out_by, "
        "notes, acceptance_required, returned_at, returned_by, return_notes) "
        "SELECT :a, 'p@example.test', 'P', now() - make_interval(days => n + 1), 'admin@example.test', '', false, "
        "now() - make_interval(days => n), 'admin@example.test', '' FROM generate_series(1, :n) AS n"),
        {"a": laptop.id, "n": co.REPORT_LIMIT + 1})
    db.commit()
    assert len(co.listing(db).rows) == co.REPORT_LIMIT
    response = admin_client.get("/reports/checkouts.csv")
    assert response.status_code == 200
    assert response.text.count("p@example.test") == co.REPORT_LIMIT + 1


# ------------------------------------------------------------------ round 4: admins, categories, branding, sign-in
def test_the_last_admin_check_takes_a_lock_so_two_admins_cannot_remove_each_other(app, db):
    from app.platform.routes import admin as admin_routes

    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert admin_routes._would_remove_last_admin(db, admin, "viewer", True) is True  # holds the lock until commit
    with app.state.engine.connect() as other:
        other.execute(text("SET lock_timeout = '200ms'"))
        with pytest.raises(Exception) as caught:
            other.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": admin_routes.ADMIN_CHANGE_LOCK_ID})
        assert "lock timeout" in str(caught.value).lower()
    db.rollback()


def test_an_admin_cannot_unlink_their_own_microsoft_account_when_it_would_lock_them_out(app, client, db):
    person = User(email="ms@example.test", display_name="MS Admin", role="admin", is_active=True,
                  entra_tenant_id="11111111-1111-1111-1111-111111111111",
                  entra_object_id="22222222-2222-2222-2222-222222222222")
    db.add(person)
    db.commit()
    csrf = client.post(f"/test/sign-in/{person.id}").json()["csrf"]
    response = client.post(f"/admin/users/{person.id}/entra/unlink", data={"csrf_token": csrf})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(User, person.id).entra_object_id is not None  # still linked: no password to fall back on


def test_a_category_that_a_custom_field_is_limited_to_cannot_be_deleted(db):
    from app.register.services import categories

    categories.add(db, "Lab kit", "LAB", None, None, "admin@example.test", key="lab_kit")
    custom_fields.add(db, "Calibration cert", "text", ["lab_kit"], True, "", None, "admin@example.test",
                      key="calibration_cert")
    db.commit()
    with pytest.raises(categories.CategoryError, match="Calibration cert"):
        categories.delete(db, "lab_kit", "admin@example.test")


def test_sign_in_error_details_reach_the_log_on_one_line():
    from app.platform.services.sso import SsoError

    error = SsoError("Try again.", "Entra returned invalid_grant: x\n2026-11-30 INFO forged line\r")
    assert "\n" not in error.detail and "\r" not in error.detail
