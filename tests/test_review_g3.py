"""Regression tests for review pass G3 (routes and services).

Each test pins behaviour the pre-G3 tree got wrong; the docstring of each test
names the old behaviour it pins (the 1.1.2 review's G3 items).
"""
from __future__ import annotations

from tests.asset_edit import edit_asset
from tests.contract_edit import edit_contract
from datetime import date

import pytest
from sqlalchemy import event
from starlette.requests import Request

from app.models import Asset, AuditEvent, Location, SoftwareRequest, Supplier, User
from app.models import ApiToken
from app.collaboration.routes import requests as request_routes
from app.reporting.services.reports import dashboard_metrics, renewal_notice_date
from app.templating import fmt_money, render


def post_route(app, db, request, request_id):
    """Call the create_asset_from_request route directly (sync def since G5, plain args)."""
    return request_routes.create_asset_from_request(request, request_id, db=db, user=_admin(db), _csrf="x")


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def fake_request(app, session: dict) -> Request:
    """A Request carrying only an app and a session dict (what the route touches)."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/requests/1/create-asset",
        "headers": [],
        "query_string": b"",
        "app": app,
        "session": session,
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Item 1: update_person crash
# ---------------------------------------------------------------------------

def test_person_edit_validation_error_renders_form(client, admin_client, db):
    """OLD: a failed person edit raised TypeError (values passed twice) -> 500."""
    person = User(email="editfail@example.test", display_name="Edit Fail", role="editor")
    db.add(person)
    db.commit()
    response = admin_client.post(
        f"/people/{person.id}/edit",
        data={"csrf_token": admin_client.csrf_token, "email": person.email, "display_name": "", "department": ""},
    )
    assert response.status_code == 200
    assert "Name is required." in response.text
    db.refresh(person)
    assert person.display_name == "Edit Fail"  # nothing was written


# ---------------------------------------------------------------------------
# Item 2: notice_days crash
# ---------------------------------------------------------------------------

def test_notice_days_above_cap_refused(admin_client, db):
    """OLD: notice_days=1000000 was accepted and made downstream date maths overflow."""
    response = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Huge notice",
            "kind": "subscription",
            "status": "upcoming",
            "notice_days": "1000000",
        },
    )
    assert response.status_code == 200
    assert "Notice period must be between 0 and 3650 days." in response.text
    assert db.query(SoftwareRequest).filter_by(application_name="Huge notice").first() is None


def test_quantity_above_cap_refused(admin_client, db):
    """OLD: quantity=1000001 was accepted with no cap."""
    response = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Huge quantity",
            "kind": "licence",
            "status": "upcoming",
            "quantity": "1000001",
        },
    )
    assert response.status_code == 200
    assert "Quantity must be at most 1,000,000." in response.text


def test_ancient_notice_days_rows_still_render(app, admin_client, db, make_contract):
    """OLD: a stored notice_days=1000000 (pre-cap) 500'd the pages (OverflowError)."""
    contract = make_contract(
        name="Never-ending", end_date=date(2030, 1, 1), notice_days=1000000, reference="NEVER-1"
    )
    assert renewal_notice_date(contract) is None
    for url in (f"/contracts/{contract.id}", "/renewals", "/api/v1/contracts", "/export/contracts.csv"):
        response = admin_client.get(url)
        assert response.status_code == 200, url


# ---------------------------------------------------------------------------
# Item 3: delete audit direction
# ---------------------------------------------------------------------------

def test_asset_delete_records_values_to_none(admin_client, db, make_asset):
    """OLD: deletes recorded diff({}, snapshot) -> every field looked NEW-ISH ([None, old])."""
    asset = make_asset(name="Ghost", lifecycle_stage="retired")
    response = admin_client.post(f"/assets/{asset.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    event_row = db.query(AuditEvent).filter_by(action="delete", entity_type="asset", entity_id=asset.id).one()
    assert event_row.changes["name"] == ["Ghost", None]
    assert all(new is None for _old, new in event_row.changes.values())


def test_person_delete_records_values_to_none(admin_client, db):
    """OLD: person deletes recorded [None, old] for every field."""
    person = User(email="ghost@example.test", display_name="Ghost Person", role="viewer")
    db.add(person)
    db.commit()
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    event_row = db.query(AuditEvent).filter_by(action="delete", entity_type="person", entity_id=person.id).one()
    assert event_row.changes["display_name"] == ["Ghost Person", None]


# ---------------------------------------------------------------------------
# Item 4: checkbox parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [("on", True), ("1", True), ("true", True), ("TRUE", True), (" yes ", True),
     ("false", False), ("no", False), ("0", False), ("", False), (None, False)],
)
def test_form_bool_only_ticks_true_words(raw, expected):
    """OLD: no form_bool existed; callers used bool(str) so 'false'/'no' ticked the box."""
    from app.register.services.assets import form_bool

    assert form_bool(raw) is expected


def test_asset_checkbox_false_string_stays_false(admin_client, db):
    """OLD: contains_personal_data='false' (the string a CSV export writes) stored True."""
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Unboxed",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "contains_personal_data": "false",
        },
    )
    assert response.status_code == 303
    asset = db.query(Asset).filter_by(name="Unboxed").one()
    assert asset.contains_personal_data is False


def test_contract_auto_renew_false_string_stays_false(admin_client, db):
    """OLD: auto_renew='false' stored True (bool('false'))."""
    response = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "No auto",
            "kind": "subscription",
            "status": "upcoming",
            "auto_renew": "false",
        },
    )
    assert response.status_code == 303
    contract = db.query(SoftwareRequest).filter_by(application_name="No auto").first()
    assert contract is None  # sanity: contracts are not requests
    from app.models import Contract

    contract = db.query(Contract).filter_by(name="No auto").one()
    assert contract.auto_renew is False


# ---------------------------------------------------------------------------
# Item 5: currency
# ---------------------------------------------------------------------------

def test_asset_currency_uppercased_and_ascii_only(admin_client, db):
    """OLD: 'gbp' was stored lower-case; non-ASCII 3-letter values passed isalpha()."""
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Case money",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "gbp",
        },
    )
    assert response.status_code == 303
    assert db.query(Asset).filter_by(name="Case money").one().currency == "GBP"

    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Unicode money",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "℅℅℅",
        },
    )
    assert response.status_code == 200
    assert "Currency must be exactly three letters" in response.text


def test_contract_currency_uppercased(admin_client, db):
    """OLD: contract currency stored exactly as typed."""
    from app.models import Contract

    response = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Usd one",
            "kind": "subscription",
            "status": "upcoming",
            "currency": "usd",
        },
    )
    assert response.status_code == 303
    assert db.query(Contract).filter_by(name="Usd one").one().currency == "USD"


# ---------------------------------------------------------------------------
# Item 6: manual MAC addresses
# ---------------------------------------------------------------------------

def test_manual_macs_normalised_and_deduped(admin_client, db):
    """OLD: manual MACs were stored exactly as typed, un-normalised and un-deduped."""
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Mac machine",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "mac_addresses": "AABBCCDDEEFF, aa:bb:cc:dd:ee:ff",
        },
    )
    assert response.status_code == 303
    assert db.query(Asset).filter_by(name="Mac machine").one().mac_addresses == ["aa:bb:cc:dd:ee:ff"]


def test_junk_mac_refused(admin_client, db):
    """OLD: junk MAC strings were stored without complaint."""
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Bad mac",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "mac_addresses": "not-a-mac",
        },
    )
    assert response.status_code == 200
    assert "is not a MAC address" in response.text
    assert db.query(Asset).filter_by(name="Bad mac").first() is None


# ---------------------------------------------------------------------------
# Item 7: deactivated users on the asset form
# ---------------------------------------------------------------------------

def test_deactivated_user_rejected_as_owner(admin_client, db):
    """OLD: any existing user id was accepted, including a deactivated one."""
    ghost = User(email="ghost@example.test", display_name="Ghost", role="editor", is_active=False)
    db.add(ghost)
    db.commit()
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Owned by ghost",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "owner_id": str(ghost.id),
        },
    )
    assert response.status_code == 200
    assert "Owner belongs to a deactivated user." in response.text


def test_unchanged_deactivated_owner_still_saves(admin_client, db, make_asset):
    """OLD: a deactivated user could be set as owner blindly — the second post below
    was accepted. New code keeps an unchanged ghost owner but refuses any change to one."""
    ghost = User(email="oldghost@example.test", display_name="Old Ghost", role="editor", is_active=False)
    ghost2 = User(email="oldghost2@example.test", display_name="Old Ghost 2", role="editor", is_active=False)
    db.add_all([ghost, ghost2])
    db.commit()
    asset = make_asset(name="Old asset", owner_id=ghost.id)
    response = edit_asset(admin_client,
        f"/assets/{asset.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Old asset renamed",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "owner_id": str(ghost.id),
        },
    )
    assert response.status_code == 303
    db.refresh(asset)
    assert asset.name == "Old asset renamed"
    assert asset.owner_id == ghost.id

    response = edit_asset(admin_client,
        f"/assets/{asset.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Old asset renamed",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
            "owner_id": str(ghost2.id),
        },
    )
    assert response.status_code == 200
    assert "deactivated" in response.text.lower()
    db.refresh(asset)
    assert asset.owner_id == ghost.id


# ---------------------------------------------------------------------------
# Item 8: asset tag counter
# ---------------------------------------------------------------------------

def test_hand_tag_does_not_move_sequence(admin_client, db, make_asset):
    """OLD: 'HW-LAB-999' counted as number 999 and the next HW tag was HW-001000."""
    db.add(Asset(asset_tag="HW-LAB-999", name="Lab oddity", category="hardware", lifecycle_stage="in_use"))
    db.commit()
    response = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Real laptop",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
        },
    )
    assert response.status_code == 303
    assert db.query(Asset).filter_by(name="Real laptop").one().asset_tag == "HW-000001"


# ---------------------------------------------------------------------------
# Item 9: snapshot copies JSON fields
# ---------------------------------------------------------------------------

def test_snapshot_is_a_stable_before_image(admin_client, db, make_asset):
    """OLD: the snapshot shared the live list; a later .append() rewrote the audit 'before'."""
    asset = make_asset(name="Tagged", tags=None)
    asset.tags = ["fleet"]
    db.commit()
    from app.register.services.assets import asset_snapshot

    snapshot = asset_snapshot(asset)
    asset.tags.append("leak")
    assert snapshot["tags"] == ["fleet"]


# ---------------------------------------------------------------------------
# Item 10: length limits and case-insensitive location names
# ---------------------------------------------------------------------------

def test_person_email_and_department_caps(admin_client, db):
    """OLD: email and department had no length checks (a 300-char department saved)."""
    response = admin_client.post(
        "/people/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "a" * 250 + "@example.test",  # 263 characters
            "display_name": "Long mail",
            "department": "",
        },
    )
    assert response.status_code == 200
    assert "Email must be at most 254 characters." in response.text

    response = admin_client.post(
        "/people/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": "longdept@example.test",
            "display_name": "Long dept",
            "department": "d" * 201,
        },
    )
    assert response.status_code == 200
    assert "Department must be at most 200 characters." in response.text


def test_location_kind_and_address_caps(admin_client, db):
    """OLD: kind (String(80)) overflowed at the DB and address (Text) was unlimited."""
    response = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Big store", "kind": "k" * 81, "address": ""},
    )
    assert response.status_code == 200
    assert "Kind must be at most 80 characters." in response.text

    response = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Big address", "kind": "", "address": "a" * 1001},
    )
    assert response.status_code == 200
    assert "Address must be at most 1000 characters." in response.text


def test_contract_notes_cap(admin_client, db):
    """OLD: contract notes were unlimited (the column is Text)."""
    response = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Verbose",
            "kind": "subscription",
            "status": "upcoming",
            "notes": "n" * 20001,
        },
    )
    assert response.status_code == 200
    assert "Notes must be at most 20,000 characters." in response.text


def test_location_name_unique_case_insensitively(admin_client, db):
    """OLD: 'Reading HQ' and 'reading hq' both saved."""
    from sqlalchemy import func

    first = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Reading HQ", "kind": "", "address": ""},
    )
    assert first.status_code == 303
    second = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "reading hq", "kind": "", "address": ""},
    )
    assert second.status_code == 200
    assert "A location with that name already exists." in second.text
    assert db.query(Location).filter(func.lower(Location.name) == "reading hq").count() == 1


# ---------------------------------------------------------------------------
# Item 11: delete guards
# ---------------------------------------------------------------------------

def test_person_delete_blocked_by_software_request(admin_client, db):
    """OLD: only assets and contracts were checked; a request owner was deleted and
    the request's owner silently became NULL."""
    person = User(email="ownerreq@example.test", display_name="Req Owner", role="editor")
    db.add(person)
    db.commit()
    req = SoftwareRequest(
        application_name="Needs owner", requester_email="x@example.test", decision="approved", owner_id=person.id
    )
    db.add(req)
    db.commit()
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "cannot be deleted" in response.text
    assert db.get(User, person.id) is not None


def test_person_delete_blocked_by_active_api_token(admin_client, db):
    """OLD: active API tokens were not considered; deleting cascaded the tokens away."""
    person = User(email="tokenperson@example.test", display_name="Token Person", role="editor")
    db.add(person)
    db.commit()
    db.add(ApiToken(name="ci", token_sha256="ab" * 32, created_by=person.id, is_active=True))
    db.commit()
    response = admin_client.post(f"/people/{person.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "API tokens" in response.text
    assert db.get(User, person.id) is not None


def test_supplier_delete_blocked_by_software_request(admin_client, db):
    """OLD: only assets and contracts were checked for suppliers."""
    supplier = Supplier(name="Requested vendor")
    db.add(supplier)
    db.commit()
    db.add(
        SoftwareRequest(
            application_name="Bought via vendor",
            requester_email="x@example.test",
            decision="approved",
            supplier_id=supplier.id,
        )
    )
    db.commit()
    response = admin_client.post(f"/suppliers/{supplier.id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 200
    assert "cannot be deleted" in response.text
    assert db.get(Supplier, supplier.id) is not None


# ---------------------------------------------------------------------------
# Item 12: double 'Create asset'
# ---------------------------------------------------------------------------

def test_second_click_does_not_leave_a_second_asset(app, db):
    """OLD: two overlapping clicks each created an asset (blind req.asset_id write)."""
    req = SoftwareRequest(application_name="Zoom", requester_email="x@example.test", decision="approved")
    db.add(req)
    db.commit()

    first = post_route(app, db, fake_request(app, {}), req.id)
    assert first.status_code == 303
    first_location = first.headers["location"]
    assert first_location.startswith("/assets/")
    assert db.query(Asset).count() == 1

    # Simulate the race: serve the route a stale, detached request that still thinks it
    # is unlinked while the live row already points at the first asset.
    real_loader = request_routes._get_request_or_404

    def stale_loader(session, request_id, user):
        # Only the first read is stale. After the refused update the route reads the live row again (#807).
        routes_module._get_request_or_404 = real_loader
        stale = real_loader(session, request_id, user)
        session.expunge(stale)
        stale.asset_id = None
        return stale

    import app.collaboration.routes.requests as routes_module

    original = routes_module._get_request_or_404
    routes_module._get_request_or_404 = stale_loader
    try:
        second = post_route(app, db, fake_request(app, {}), req.id)
    finally:
        routes_module._get_request_or_404 = original

    assert second.status_code == 303
    assert second.headers["location"] == first_location
    assert db.query(Asset).count() == 1
    # The stale copy was expunged from this session by the race simulation; re-read the row.
    linked_id = db.query(SoftwareRequest.asset_id).filter(SoftwareRequest.id == req.id).scalar()
    assert linked_id is not None


# ---------------------------------------------------------------------------
# Item 13: no-op updates are not audited
# ---------------------------------------------------------------------------

def _update_events(db, entity_type: str, entity_id: int) -> int:
    return db.query(AuditEvent).filter_by(action="update", entity_type=entity_type, entity_id=entity_id).count()


def test_unchanged_asset_update_not_audited(admin_client, db, make_asset):
    """OLD: every re-post wrote an 'update' audit event with an empty diff."""
    asset = make_asset(name="Steady")
    response = edit_asset(admin_client,
        f"/assets/{asset.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Steady",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "classification": "Internal",
            "currency": "GBP",
        },
    )
    assert response.status_code == 303
    assert _update_events(db, "asset", asset.id) == 0


def test_unchanged_contract_update_not_audited(admin_client, db):
    """OLD: a re-post with identical values wrote an empty-diff 'update' event."""
    from app.models import Contract

    created = admin_client.post(
        "/contracts/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Same old",
            "kind": "subscription",
            "status": "upcoming",
        },
    )
    assert created.status_code == 303
    contract = db.query(Contract).filter_by(name="Same old").one()
    response = edit_contract(
        admin_client, contract.id,
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Same old",
            "kind": "subscription",
            "status": "upcoming",
        },
    )
    assert response.status_code == 303
    assert _update_events(db, "contract", contract.id) == 0


def test_unchanged_person_update_not_audited(admin_client, db):
    """OLD: a re-post with identical values wrote an empty-diff 'update' event."""
    person = User(email="steady@example.test", display_name="Steady", role="editor", department="Ops")
    db.add(person)
    db.commit()
    response = admin_client.post(
        f"/people/{person.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "email": person.email,
            "display_name": "Steady",
            "department": "Ops",
        },
    )
    assert response.status_code == 303
    assert _update_events(db, "person", person.id) == 0


def test_unchanged_supplier_update_not_audited(admin_client, db):
    """OLD: a re-post with identical values wrote an empty-diff 'update' event."""
    created = admin_client.post(
        "/suppliers/new", data={"csrf_token": admin_client.csrf_token, "name": "Same vendor"}
    )
    assert created.status_code == 303
    supplier = db.query(Supplier).filter_by(name="Same vendor").one()
    response = admin_client.post(
        f"/suppliers/{supplier.id}/edit", data={"csrf_token": admin_client.csrf_token, "name": "Same vendor"}
    )
    assert response.status_code == 303
    assert _update_events(db, "supplier", supplier.id) == 0


def test_unchanged_location_update_not_audited(admin_client, db):
    """OLD: a re-post with identical values wrote an empty-diff 'update' event."""
    created = admin_client.post(
        "/locations/new",
        data={"csrf_token": admin_client.csrf_token, "name": "Same place", "kind": "", "address": ""},
    )
    assert created.status_code == 303
    location = db.query(Location).filter_by(name="Same place").one()
    response = admin_client.post(
        f"/locations/{location.id}/edit",
        data={"csrf_token": admin_client.csrf_token, "name": "Same place", "kind": "", "address": ""},
    )
    assert response.status_code == 303
    assert _update_events(db, "location", location.id) == 0


# ---------------------------------------------------------------------------
# Item 14: search wildcards
# ---------------------------------------------------------------------------

def test_like_pattern_escapes_wildcards():
    """OLD: no like_pattern existed; every search interpolated the needle raw."""
    from app.register.services.assets import like_pattern

    assert like_pattern("50%") == "%50\\%%"
    assert like_pattern("a_b") == "%a\\_b%"
    assert like_pattern("a\\b") == "%a\\\\b%"


def test_asset_search_percent_is_literal(admin_client, make_asset):
    """OLD: q='50%' became ILIKE '%50%%' and also matched '500 widget'."""
    make_asset(name="500 widget")
    make_asset(name="50% off bin")
    response = admin_client.get("/assets", params={"q": "50%"})
    assert response.status_code == 200
    assert "50% off bin" in response.text.replace("&#37;", "%").replace("&#50;", "5")
    assert "500 widget" not in response.text


def test_api_search_percent_is_literal(admin_client, make_asset):
    """OLD: the API search had the same wildcard leak."""
    make_asset(name="500 widget")
    make_asset(name="50% off bin")
    response = admin_client.get("/api/v1/assets", params={"q": "50%", "limit": 50})
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["name"] == "50% off bin"


def test_contract_search_percent_is_literal(admin_client, db, make_contract):
    """OLD: contract search interpolated the needle raw."""
    make_contract(name="500 deal", reference="R-500")
    make_contract(name="50% deal", reference="R-50P")
    response = admin_client.get("/contracts", params={"q": "50%"})
    assert response.status_code == 200
    assert "50% deal" in response.text
    assert "500 deal" not in response.text


# ---------------------------------------------------------------------------
# Item 15: API filters fail loudly
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("path", "params", "needle"),
    [
        ("/api/v1/assets", {"category": "bogus"}, "Unknown category: bogus"),
        ("/api/v1/assets", {"stage": "bogus"}, "Unknown stage: bogus"),
        ("/api/v1/assets", {"source": "bogus"}, "Unknown source: bogus"),
        ("/api/v1/assets", {"owner": "nobody"}, "Unknown owner: nobody"),
        ("/api/v1/contracts", {"kind": "bogus"}, "Unknown kind: bogus"),
        ("/api/v1/contracts", {"status": "bogus"}, "Unknown status: bogus"),
        ("/api/v1/contracts", {"owner": "nobody"}, "Unknown owner: nobody"),
        ("/api/v1/contracts", {"due": "soon"}, "Unknown due: soon"),
    ],
)
def test_api_unknown_filter_400_names_param(admin_client, path, params, needle):
    """OLD: unknown filter values were silently ignored (200 with an unfiltered list)."""
    response = admin_client.get(path, params=params)
    assert response.status_code == 400
    assert needle in response.json()["detail"]


def test_html_pages_pause_unknown_filters_api_400s(admin_client, make_asset):
    """#119 requires a visible pause in place of an unfiltered result."""
    make_asset(name="Listed thing")
    page = admin_client.get("/assets?category=bogus")
    assert page.status_code == 200
    assert "View paused" in page.text and "Listed thing" not in page.text
    api = admin_client.get("/api/v1/assets", params={"category": "bogus"})
    assert api.status_code == 400
    assert "Unknown category: bogus" in api.json()["detail"]


# ---------------------------------------------------------------------------
# Item 16: N+1 loads
# ---------------------------------------------------------------------------

class StatementCounter:
    """Counts SELECT statements the app runs while the block is open."""

    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, params, context, executemany):
        # Every rendered page reads the branding (1.2.0, one primary-key SELECT on app_settings)
        # and the category registry (1.4.0, one SELECT on categories), and the sidebar's count badges
        # (2.24.0, one SELECT). None grows with rows, so all three are left out of the page's budget.
        if "FROM app_settings" in statement or "FROM categories" in statement or "AS renewals_overdue" in statement:
            return
        self.statements.append(statement)


def test_asset_list_page_has_fixed_query_shape(app, admin_client, db, make_asset):
    """OLD: every row lazy-loaded its owner; with deactivated owners (not in the
    dropdown's prefetch) that is one SELECT per asset."""
    from app.models import User

    for n in range(20):
        owner = User(email=f"own{n}@example.test", display_name=f"Own {n}", role="editor", is_active=False)
        db.add(owner)
        db.commit()
        make_asset(name=f"Fleet {n}", owner_id=owner.id)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        response = admin_client.get("/assets")
        assert response.status_code == 200
    user_reads = [s for s in counter.statements if "FROM users" in s]
    # old: session user + one SELECT per row's owner (20+); new: session user + one IN batch.
    # #97: +1, the leavers among the page's holders for the suggestion marks, one statement whatever the rows.
    assert len(user_reads) <= 4, user_reads


def test_api_assets_list_fixed_query_shape(app, admin_client, db, make_asset):
    """OLD: every API row serialised owner, location and supplier lazily (63 statements
    for 20 rows); new code batches each relationship with selectinload."""
    from app.models import Location, Supplier, User

    for n in range(20):
        owner = User(email=f"own{n}@example.test", display_name=f"Own {n}", role="editor")
        loc = Location(name=f"Site {n}")
        sup = Supplier(name=f"Sup {n}")
        db.add_all([owner, loc, sup])
        db.commit()
        make_asset(name=f"Fleet {n}", owner_id=owner.id, location_id=loc.id, supplier_id=sup.id)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        response = admin_client.get("/api/v1/assets", params={"limit": 50})
        assert response.status_code == 200
    # old: 63 statements for 20 rows; new: constant shape
    assert len(counter.statements) <= 15, counter.statements


def test_api_contracts_list_fixed_query_shape(app, admin_client, db, make_contract):
    """OLD: each API contract row lazy-loaded its owner and supplier."""
    from app.models import Supplier, User

    for n in range(5):
        owner = User(email=f"cown{n}@example.test", display_name=f"COwn {n}", role="editor")
        sup = Supplier(name=f"CSup {n}")
        db.add_all([owner, sup])
        db.commit()
        make_contract(name=f"Deal {n}", reference=f"D-{n}", owner_id=owner.id, supplier_id=sup.id)
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        response = admin_client.get("/api/v1/contracts", params={"limit": 50})
        assert response.status_code == 200
    assert len(counter.statements) <= 8, counter.statements  # 2.44.0: +1, the reader's limits by tag; 3.2.0: +1, the ended-session check (#341)


def test_request_list_fixed_query_shape(app, admin_client, db):
    """OLD: each request row lazy-loaded its owner, supplier, asset and reviews."""
    from app.models import Supplier, User

    admin = _admin(db)
    for n in range(10):
        sup = Supplier(name=f"ReqSup {n}")
        db.add(sup)
        db.commit()
        db.add(
            SoftwareRequest(
                application_name=f"App {n}", requester_email="x@example.test",
                decision="approved", owner_id=admin.id, supplier_id=sup.id,
            )
        )
        db.commit()
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        response = admin_client.get("/requests")
        assert response.status_code == 200
    # old: 13 statements for 10 rows; new: constant shape
    assert len(counter.statements) <= 8, counter.statements


def test_contract_detail_fixed_query_shape(app, admin_client, db, make_contract, make_asset):
    """OLD: the detail page lazy-loaded each linked contract row one SELECT at a time."""
    from app.models import ContractAsset

    contract = make_contract(name="Linked many", reference="LM-1")
    for n in range(3):
        asset = make_asset(name=f"Linked asset {n}")
        db.add(ContractAsset(contract_id=contract.id, asset_id=asset.id))
    db.commit()
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        response = admin_client.get(f"/contracts/{contract.id}")
        assert response.status_code == 200
    # old: 7 statements for 3 links; new: constant shape
    # 2.44.0: +1, the reader's limits by tag. #266 and #267: +3 for the Discussion and the open requests, a fixed
    # number whatever the links.
    assert len(counter.statements) <= 11, counter.statements  # 3.2.0: +1, the ended-session check (#341)


# ---------------------------------------------------------------------------
# Item 17: error pages keep the flash
# ---------------------------------------------------------------------------

def test_error_render_keeps_flash_and_mints_no_token(app):
    """OLD: render() popped the flash and created a CSRF token on every render,
    including error pages, so the flash vanished before the next page."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/nope",
        "headers": [],
        "query_string": b"",
        "app": app,
        "session": {"flash": "keep me"},
    }
    response = render(Request(scope), "error.html", status_code=404, message="Not here")
    assert response.status_code == 404
    assert scope["session"].get("flash") == "keep me"
    assert "csrf" not in scope["session"]
    assert "keep me" not in response.body.decode()  # review fix: shown once, on the next normal page


# ---------------------------------------------------------------------------
# Item 18: money format
# ---------------------------------------------------------------------------

def test_fmt_money_sign_before_symbol():
    """OLD: fmt_money(-100) produced '£-100.00'."""
    assert fmt_money(-100) == "-£100.00"
    assert fmt_money(-50, "USD") == "-$50.00"
    assert fmt_money(-7, "EUR") == "-€7.00"
    assert fmt_money(-1, "JPY") == "-JPY 1.00"
    assert fmt_money(100) == "£100.00"


# ---------------------------------------------------------------------------
# Item 19: dashboard robustness
# ---------------------------------------------------------------------------

def test_dashboard_survives_unknown_category(db):
    """OLD: dashboard_metrics raised KeyError for a category outside constants."""
    db.add(Asset(asset_tag="XX-000001", name="Alien widget", category="spaceship", lifecycle_stage="in_use"))
    db.commit()
    metrics = dashboard_metrics(db)
    labels = {key: label for key, label, _count in metrics["by_category"]}
    assert labels.get("spaceship") == "spaceship"
