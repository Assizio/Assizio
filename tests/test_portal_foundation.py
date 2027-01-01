"""User portal (2.20.0): the staff level and what it may open (app/deps.py, app/platform/services/portal.py, FINAL).

Pins: staff below viewer; the whole-app list of routes a staff account can reach (structural and black-box);
the API refusing staff by cookie and by token; the dashboard sending staff to the portal; new accounts made by
the register getting staff; the database check on users.role; the portal's "in your name" list (assigned user
or custodian, active only, nobody else's); the staff summary holding only its fixed fields; staff confirming
and accepting only their own items; the help pages staff can read; and constant statement counts.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import APIRouter, Depends
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app import constants, security
from app.models import Asset, AssetCheckout, Location, Team, TeamMember, User, today_utc, utcnow
from app.models import issue_token
from app import deps
from app.collaboration.services import confirmations
from app.platform.services import portal, sso

# Every route a staff account may reach. Adding one here is a decision: the portal shows only the person's own
# items, so a route on this list must check that itself.
STAFF_ROUTES = {
    # DDR-049. Assignment, subject and company are rechecked for every personal access review.
    ("GET", "/reports/certifications/{campaign_id}/items/{item_id}"),
    ("POST", "/reports/certifications/{campaign_id}/items/{item_id}"),
    ("GET", "/"),                                   # redirects staff to /my-assets
    ("POST", "/list-views"),  # only the person’s own portal, notifications and search
    ("GET", "/list-views/manage"),
    ("POST", "/list-views/{view_id}/update"),
    ("POST", "/list-views/{view_id}/default"),
    ("POST", "/list-views/{view_id}/delete"),
    ("POST", "/list-views/column-preference/reset"),
    ("GET", "/my-assets"), ("POST", "/my-assets/confirm-all"),
    ("POST", "/my-assets/nhi-ownership/{suggestion_id}"),  # 4.9.0 (#966): confirm/decline own NHI ownership request
    ("POST", "/my-assets/offboarding-handover/{action_id}"),  # 4.22.0 (Wave 22): confirm/decline own offboarding handover
    # #95: a label's short link; Staff may confirm their own device there (services/confirmations decides)
    ("GET", "/a/{tag}"), ("POST", "/a/{tag}/confirm"),
    # #268: everyone's own notification centre (services/notifications re-checks what Staff may see)
    ("GET", "/notifications"), ("GET", "/notifications/count"), ("GET", "/notifications/panel"),
    ("POST", "/notifications/read"), ("GET", "/account/notifications"), ("POST", "/account/notifications"),
    ("POST", "/assets/{asset_id}/review"),          # confirmations.owner_role decides
    ("POST", "/checkouts/{checkout_id}/accept"),    # checkouts.accept checks the recipient
    ("POST", "/moves/{move_id}/receive"),          # 3.13.0 (#206): moves.confirm_receipt checks the recipient
    ("GET", "/account"), ("POST", "/account/password"),
    # 2.59.0: staff see a sentence that their access level cannot use AI assistants, and no list; a disconnect answers 404.
    ("GET", "/account/assistants"), ("POST", "/account/assistants/{grant_id}/disconnect"),
    ("GET", "/account/mfa"), ("POST", "/account/mfa/setup"), ("POST", "/account/mfa/codes"),
    ("POST", "/account/mfa/remove"), ("POST", "/account/mfa/codes.txt"),
    ("GET", "/help"), ("GET", "/help/{slug}"),      # only help.STAFF_PAGES for staff
    ("GET", "/help/connectors/{kind}"),           # 2.48.0: answers 403 to staff, like the help pages not theirs
    ("GET", "/whats-new"), ("GET", "/roadmap"),      # 2.35.0: for everyone signed in
    # 2.37.0: search finds only the person's own items for staff (search_scope.own_items_clause).
    ("GET", "/search"), ("GET", "/search/all"),
}
# No sign-in needed, or sign-out (tests/test_route_security.py keeps those lists).
from tests.test_route_security import (API_QUERY_READ, API_WRITE, AUTH_EXEMPT, COLLECTOR_API, _app_routes, _concrete,  # noqa: E402
                                       _dependency_calls)


def _minimum_level(route: APIRoute) -> str | None:
    """The lowest level a route lets through: from user_dep/require_role, "viewer" for the API dependency,
    "staff" when it only asks for a signed-in user, None when it asks for nothing."""
    calls = _dependency_calls(route.dependant)
    levels = [getattr(c, "minimum_role") for c in calls if hasattr(c, "minimum_role")]
    if deps.api_user in calls:
        levels.append("viewer")
    if levels:
        return max(levels, key=constants.ROLES.index)
    if security.current_user in calls:
        return "staff"
    return None


def _staff_reachable(app) -> set[tuple[str, str]]:
    # 2.55.0: the on-site collector's routes take a collector token, never a person's session (test_route_security).
    return {(m, r.path) for m, r in _app_routes(app) if (m, r.path) not in AUTH_EXEMPT | COLLECTOR_API
            and _minimum_level(r) in (None, "staff")}


def _staff(db, email="staff@example.org", **kw) -> User:
    user = User(email=email, display_name=email.split("@")[0], role="staff", is_active=True,
                password_hash=security.hash_password("staff password 123"), **kw)
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _asset(db, tag, **kw) -> Asset:
    kw.setdefault("category", "hardware")
    kw.setdefault("lifecycle_stage", "in_use")
    asset = Asset(asset_tag=tag, name=kw.pop("name", tag.lower()), **kw)
    db.add(asset)
    db.commit()
    return asset


# ------------------------------------------------------------------ the level
def test_staff_is_the_lowest_level():
    assert constants.ROLES == ("staff", "viewer", "editor", "admin")
    assert set(constants.ROLE_LABELS) == set(constants.ROLES) | {"custom"}  # 2.47.0: custom roles are not ranked
    assert constants.ROLE_LABELS["staff"] == "Staff: own items only"
    assert constants.DEFAULT_NEW_ROLE == "staff"


def test_the_database_refuses_an_unknown_level(db):
    db.add(User(email="odd@example.org", display_name="Odd", role="boss", is_active=True))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ------------------------------------------------------------------ what staff can reach
def test_only_the_listed_routes_are_open_to_staff(app):
    from app.platform import extensions

    expected = set(STAFF_ROUTES)
    if not extensions.load().has("ee.intelligence"):
        expected = {(m, p) for m, p in expected if not p.startswith("/account/assistants")}
    if not extensions.load().has("ee.identity"):
        expected = {
            (m, p)
            for m, p in expected
            if not p.startswith("/reports/certifications/")
            and p not in ("/my-assets/nhi-ownership/{suggestion_id}", "/my-assets/offboarding-handover/{action_id}")
        }
    reachable = _staff_reachable(app)
    assert reachable == expected, (
        f"open to staff but not listed: {sorted(reachable - expected)}; "
        f"listed but not open: {sorted(expected - reachable)}")


def test_the_route_check_catches_a_new_staff_route(app):
    rogue = APIRouter()

    @rogue.get("/rogue-staff-page")
    def _rogue(user: User = Depends(deps.user_dep("staff"))):  # noqa: ANN202
        return {}

    @rogue.get("/rogue-signed-in-page")
    def _rogue2(user: User = Depends(security.current_user)):  # noqa: ANN202
        return {}

    app.include_router(rogue)
    reachable = _staff_reachable(app)
    assert ("GET", "/rogue-staff-page") in reachable and ("GET", "/rogue-signed-in-page") in reachable


def test_staff_get_403_on_every_other_page(app, db):
    staff = _staff(db)
    c = _signed_in(app, staff)
    opened = []
    for method, route in _app_routes(app):
        key = (method, route.path)
        if key in STAFF_ROUTES or key in AUTH_EXEMPT | COLLECTOR_API or method not in {"GET", "POST"}:
            continue
        path = _concrete(route.path)
        r = c.get(path) if method == "GET" else c.post(path, data={"csrf_token": c.csrf_token})
        # 2.23.0 / 4.4.0: Bearer-only API routes refuse every session cookie with 401, staff included.
        expected = 401 if key in API_WRITE | API_QUERY_READ else 403
        if r.status_code != expected:
            opened.append(f"{method} {route.path} -> {r.status_code}")
    assert opened == []


def test_the_api_refuses_staff_by_cookie_and_by_token(app, db):
    staff = _staff(db)
    c = _signed_in(app, staff)
    assert c.get("/api/v1/assets").status_code == 403
    _row, token = issue_token(db, "old token", staff)  # a token made before the account was moved to staff
    db.commit()
    anon = TestClient(app, follow_redirects=False)
    assert anon.get("/api/v1/assets", headers={"authorization": f"Bearer {token}"}).status_code == 403
    viewer = User(email="v@example.org", display_name="V", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    _row, vtoken = issue_token(db, "viewer token", viewer)
    db.commit()
    assert anon.get("/api/v1/assets", headers={"authorization": f"Bearer {vtoken}"}).status_code == 200


def test_the_dashboard_sends_staff_to_the_portal(app, db, admin_client):
    c = _signed_in(app, _staff(db))
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/my-assets"
    assert c.get("/my-assets").status_code == 200
    assert admin_client.get("/").status_code == 200


def test_staff_read_only_their_help_pages(app, db):
    c = _signed_in(app, _staff(db))
    assert c.get("/help/signing-in").status_code == 200
    assert c.get("/help/portal").status_code == 200
    assert c.get("/help/categories").status_code == 403
    assert c.get("/help/no-such-page").status_code == 404
    index = c.get("/help")
    assert index.status_code == 200 and "/help/portal" in index.text and "/help/categories" not in index.text


def test_staff_manage_their_own_account(app, db):
    staff = _staff(db)
    c = _signed_in(app, staff)
    assert c.get("/account").status_code == 200
    r = c.post("/account/password", data={"csrf_token": c.csrf_token, "current_password": "staff password 123",
                                         "new_password": "a new staff password 9", "confirm_password": "a new staff password 9"})
    assert r.status_code == 303
    db.expire_all()
    assert security.verify_password("a new staff password 9", db.get(User, staff.id).password_hash)


# ------------------------------------------------------------------ new accounts get staff
def test_people_added_from_forms_get_staff(app, db, admin_client):
    r = admin_client.post("/quick/people", data={"csrf_token": admin_client.csrf_token, "display_name": "Quick Person",
                                                 "email": "quick@example.org"})
    assert r.status_code in (200, 201), r.text
    assert db.query(User).filter_by(email="quick@example.org").one().role == "staff"
    r = admin_client.post("/people/new", data={"csrf_token": admin_client.csrf_token, "display_name": "Form Person",
                                               "email": "form@example.org"})
    assert r.status_code == 303, r.text
    assert db.query(User).filter_by(email="form@example.org").one().role == "staff"


def test_the_csv_people_import_creates_staff(app, db):
    from app.register.services import teams

    data = b"email,display_name,team\nimported@example.org,Imported Person,Finance\n"
    teams.import_csv(db, data, "admin@example.test", apply=True)
    db.commit()
    assert db.query(User).filter_by(email="imported@example.org").one().role == "staff"


def test_existing_levels_are_kept_and_staff_cannot_be_break_glass(db):
    viewer = User(email="keep@example.org", display_name="Keep", role="viewer", is_active=True,
                  password_hash=security.hash_password("x" * 20))
    db.add(viewer)
    db.commit()
    assert db.get(User, viewer.id).role == "viewer"
    problem = sso.break_glass_problem(db, viewer, "staff", True, True, sso.SignInPolicy())
    assert problem == "Only active admins can be break-glass accounts."


# ------------------------------------------------------------------ the portal's own lists
def test_items_in_name_lists_assigned_and_custodian_once_each(db):
    staff = _staff(db)
    other = _staff(db, "other@example.org")
    both = _asset(db, "HW-000001", assigned_user_id=staff.id, custodian_id=staff.id)
    assigned = _asset(db, "HW-000002", assigned_user_id=staff.id)
    kept = _asset(db, "HW-000003", custodian_id=staff.id)
    _asset(db, "HW-000004", assigned_user_id=other.id)                       # someone else's
    _asset(db, "HW-000005", assigned_user_id=staff.id, lifecycle_stage="retired")  # not active
    _asset(db, "HW-000006", owner_id=staff.id)                               # owned: My items' own section
    items = portal.items_in_name(db, staff)
    assert [(i.asset.id, i.roles) for i in items] == [
        (both.id, [portal.ROLE_ASSIGNED, portal.ROLE_CUSTODIAN]),
        (assigned.id, [portal.ROLE_ASSIGNED]),
        (kept.id, [portal.ROLE_CUSTODIAN])]


def test_the_staff_summary_holds_only_its_fields(db):
    staff = _staff(db)
    loc = Location(name="Leeds office")
    db.add(loc)
    db.commit()
    asset = _asset(db, "HW-000010", name="Laptop 10", assigned_user_id=staff.id, owner_id=staff.id,
                   manufacturer="Dell", model="Latitude 7450", serial_number="SN-10", location_id=loc.id,
                   warranty_end=today_utc() + timedelta(days=100), notes="secret note", purchase_cost=1234)
    db.add(AssetCheckout(asset_id=asset.id, user_id=staff.id, recipient_email=staff.email,
                         recipient_name=staff.display_name, checked_out_at=utcnow(), checked_out_by="admin@example.test"))
    db.commit()
    summary = dict(portal.summaries(db, [asset])[asset.id])
    assert list(summary) == [label for label, _key in portal.STAFF_FIELDS]
    assert summary["Manufacturer and model"] == "Dell Latitude 7450" and summary["Location"] == "Leeds office"
    assert summary["Category"] == "Hardware" and summary["Lifecycle stage"] == constants.LIFECYCLE_STAGES["in_use"]
    assert summary["Checked out"] and summary["Owner"] == staff.display_name
    assert "secret note" not in str(summary) and "1234" not in str(summary)


def test_the_portal_lists_cost_constant_statements(db):
    staff = _staff(db)

    def count(n):
        # A location and an owner of its own for each asset, so a lazy load per asset would show in the count.
        for i in range(n):
            loc = Location(name=f"Site {n}-{i}")
            owner = User(email=f"owner{n}-{i}@example.org", display_name=f"Owner {i}", role="staff", is_active=True)
            db.add_all([loc, owner])
            db.flush()
            _asset(db, f"HW-1{n:02d}{i:03d}", assigned_user_id=staff.id, location_id=loc.id, owner_id=owner.id)
        db.expire_all()
        from app.register.services.categories import registry

        registry(db)  # the page has the category registry loaded already (templating)
        seen = []
        listener = lambda *a: seen.append(1)  # noqa: E731
        event.listen(db.get_bind(), "before_cursor_execute", listener)
        try:
            items = portal.items_in_name(db, staff)
            portal.summaries(db, [i.asset for i in items])
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", listener)
        return len(seen)

    assert count(2) == count(12)


# ------------------------------------------------------------------ staff acting on their own items
def test_staff_confirm_only_their_own_assets(app, db):
    staff = _staff(db)
    mine = _asset(db, "HW-000020", owner_id=staff.id, next_review=today_utc() - timedelta(days=1))
    theirs = _asset(db, "HW-000021", owner_id=_staff(db, "x@example.org").id)
    c = _signed_in(app, staff)
    r = c.post(f"/assets/{mine.id}/review", data={"csrf_token": c.csrf_token})
    assert r.status_code == 303 and r.headers["location"] == "/my-assets"
    assert c.post(f"/assets/{theirs.id}/review", data={"csrf_token": c.csrf_token}).status_code == 403
    assert c.post("/assets/999999/review", data={"csrf_token": c.csrf_token}).status_code == 403  # no probing ids


def test_staff_confirm_through_a_team(app, db):
    staff = _staff(db)
    team = Team(name="Finance", name_key="finance", source="manual")
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=staff.id))
    db.commit()
    asset = _asset(db, "HW-000022", owner_group="Finance")
    assert confirmations.owner_role(db, asset, staff) == (confirmations.KIND_OWNER, team)
    c = _signed_in(app, staff)
    assert c.post(f"/assets/{asset.id}/review", data={"csrf_token": c.csrf_token}).status_code == 303


def test_staff_accept_only_their_own_check_outs(app, db):
    staff = _staff(db)
    other = _staff(db, "y@example.org")
    a1, a2 = _asset(db, "HW-000030"), _asset(db, "HW-000031")
    mine = AssetCheckout(asset_id=a1.id, user_id=staff.id, recipient_email=staff.email, recipient_name="S",
                         checked_out_at=utcnow(), checked_out_by="admin@example.test", acceptance_required=True)
    theirs = AssetCheckout(asset_id=a2.id, user_id=other.id, recipient_email=other.email, recipient_name="Y",
                           checked_out_at=utcnow(), checked_out_by="admin@example.test", acceptance_required=True)
    db.add_all([mine, theirs])
    db.commit()
    c = _signed_in(app, staff)
    c.post(f"/checkouts/{theirs.id}/accept", data={"csrf_token": c.csrf_token, "agree": "yes"})
    c.post(f"/checkouts/{mine.id}/accept", data={"csrf_token": c.csrf_token, "agree": "yes"})
    db.expire_all()
    assert db.get(AssetCheckout, mine.id).accepted_at is not None
    assert db.get(AssetCheckout, theirs.id).accepted_at is None


def test_staff_page_context(app, db):
    staff = _staff(db)
    _asset(db, "HW-000040", assigned_user_id=staff.id)
    c = _signed_in(app, staff)
    page = c.get("/my-assets")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")


def test_staff_sessions_end_like_any_other(app, db):
    staff = _staff(db)
    c = _signed_in(app, staff)
    staff = db.get(User, staff.id)
    staff.is_active = False
    db.commit()
    assert c.get("/my-assets").status_code in (303, 401, 403)
