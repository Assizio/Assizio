"""Every route keeps to custom roles (2.47.0, issue #83; docs/TENANTS-ROLES-SPEC.md design calls 12 to 16).

Read: every route with a role gate maps to one rule in app/platform/services/permissions.py; no route Admins alone may use maps to
an area (only to a named action or to built-in roles only); users, roles, sign-in, connector settings, branding and
companies are built-in roles only.

Called: a person with a custom role is signed in and every gated route is called (GET and POST, with the CSRF token
and each path parameter filled). With no permissions every route answers 403 except the few open to everyone signed
in; with "assets: view" exactly the routes whose rule is assets view (and the signed-in ones) get past the gate.
API tokens follow their owner's custom role, and a change to the role applies to the next request.

Written: one permitted write or more for each editable area and for managing tags is carried out and read back, and a
narrower role is refused it (WRITES, #754). OUTSIDE names the writes that are only tested for their refusal.

Core's tests. Those that need ee/ are in ee/tests/test_custom_role_routes.py.
"""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import deps
from app.models import (
    Asset, AuditEvent, Contract, CustomRole, Location, SoftwareRequest, Supplier, Tag, Team, User, issue_token,
)
from app.platform.services import permissions
from tests.test_requests_pages import all_reviews, base_form  # noqa: F401


pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules


SKIP_PREFIXES = ("/static", "/test/", "/healthz", "/openapi", "/docs", "/redoc", "/logout", "/auth/", "/login",
                 "/support", "/invite", "/password")


# Pages a custom role can never reach whatever it is given (design call 13).
NEVER = re.compile(r"/admin/(users|roles|sign-in|branding|companies|email|people-import(?!/entra/run)|tokens)(/.*)?"
                   r"|/integrations(/\{kind\}(/(test|toggle|runs))?)?|/freshservice"
                   r"|/integrations/(new/\{kind\}|c/\{integration_id\}(/(test|toggle|runs|delete|edit))?)")


def _routes(app):
    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None) or getattr(route, "router", None)
            if inner is not None and hasattr(inner, "routes") and not hasattr(route, "methods"):
                yield from walk(inner.routes)
                continue
            if isinstance(route, APIRoute):
                yield route
    return list(walk(app.routes))


def _gate(route):
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        if hasattr(dep.call, "minimum_role") or dep.call is deps.api_user:
            return dep.call
        stack.extend(dep.dependencies)
    return None


def _gated(app):
    for route in _routes(app):
        if route.path.startswith(SKIP_PREFIXES):
            continue
        gate = _gate(route)
        if gate is None:
            continue
        minimum = getattr(gate, "minimum_role", "viewer")
        for method in sorted(route.methods - {"HEAD"}):
            yield method, route.path, minimum


# #403: a person's own saved filters change nothing in the register, so view on assets is enough to keep them.
PERSONAL_WRITES = {("POST", "/assets/saved-filters"), ("POST", "/assets/saved-filters/{filter_id}/delete")}


def test_every_gated_route_has_one_rule_and_admin_routes_never_open_an_area(app):
    seen = list(_gated(app))
    assert len(seen) > 200
    for method, path, minimum in seen:
        rule = permissions.rule_for(method, path, minimum)
        assert rule in (permissions.SIGNED_IN, permissions.BUILT_IN) or rule[0] in ("area", "action"), (method, path)
        if minimum == "admin":
            assert rule == permissions.BUILT_IN or rule[0] == "action", (method, path, rule)
        if NEVER.fullmatch(path):
            assert rule == permissions.BUILT_IN, (method, path, rule)
        if method not in permissions.READ_METHODS and rule[0] == "area" and (method, path) not in PERSONAL_WRITES:
            assert rule[2] == "edit", (method, path, rule)


def test_a_route_built_in_roles_open_to_editors_asks_for_edit():
    assert permissions.rule_for("GET", "/assets/new", "editor") == ("area", "assets", "edit")
    assert permissions.rule_for("GET", "/assets/{asset_id}", "viewer") == ("area", "assets", "view")
    assert permissions.rule_for("GET", "/licences", "editor") == ("area", "licences", "view")
    assert permissions.rule_for("GET", "/a/page/nobody/mapped", "viewer") == permissions.BUILT_IN


def _person(db, grants: dict, email="custom.person@example.test") -> User:
    role = CustomRole(name=f"Role for {email}", name_key=f"role for {email}", permissions=grants)
    db.add(role)
    db.flush()
    user = User(email=email, display_name="Custom Person", role="custom", custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


def _call(c, method, path):
    url = re.sub(r"\{[a-z_]+\}", "1", path)
    if method == "GET":
        return c.get(url)
    return c.request(method, url, data={"csrf_token": c.csrf_token}, headers={"x-csrf-token": c.csrf_token})


def _reaches(response) -> bool:
    """Past the role gate: anything but the gate's 403 (a 404 for a missing record, a 422, a redirect all count). The
    API's change routes refuse a session cookie with 401 before any role is read (2.23.0), so 401 never reaches."""
    if response.status_code == 401:
        return False
    refused = "Insufficient role" in response.text or "You do not have access to this page" in response.text
    return not (response.status_code == 403 and refused)


@pytest.mark.parametrize("grants, expected", [
    ({}, set()),
    ({"areas": {"assets": "view"}}, {("area", "assets", "view")}),
    ({"areas": {"suppliers": "edit"}, "actions": ["see_reports"]},
     {("area", "suppliers", "view"), ("area", "suppliers", "edit"), ("action", "see_reports")}),
])
def test_a_custom_role_reaches_only_what_it_was_given(app, db, grants, expected):
    client = _signed_in(app, _person(db, grants))
    wrong = []
    for method, path, minimum in _gated(app):
        rule = permissions.rule_for(method, path, minimum)
        if rule == permissions.SIGNED_IN:
            continue
        allowed = rule in expected
        if not allowed or method == "GET":
            response = _call(client, method, path)
            if _reaches(response) != allowed:
                wrong.append((method, path, rule, response.status_code))
    assert wrong == []


def test_the_api_follows_the_owners_custom_role_and_a_change_applies_on_the_next_request(app, db):
    user = _person(db, {"areas": {"assets": "view"}})
    _row, raw = issue_token(db, "custom token", user, scopes=["read", "assets:update"])
    db.commit()
    api = TestClient(app, follow_redirects=False)
    headers = {"authorization": f"Bearer {raw}"}
    assert api.get("/api/v1/assets", headers=headers).status_code == 200
    assert api.get("/api/v1/contracts", headers=headers).status_code == 403
    # Assets view only: the token's update scope does not let it change anything (design call 15).
    assert api.patch("/api/v1/assets/1", headers=headers, json={"name": "x"}).status_code == 403
    role = db.get(CustomRole, user.custom_role_id)
    role.permissions = {"areas": {"contracts": "view"}}
    db.commit()
    assert api.get("/api/v1/assets", headers=headers).status_code == 403  # the next request, no sign-out needed
    assert api.get("/api/v1/contracts", headers=headers).status_code == 200


def test_the_403_page_names_the_area_and_access_a_custom_role_lacks(app, db):
    """#131: for a custom role the refusal says which area and access the page needs, and the role it has."""
    c = _signed_in(app, _person(db, {"areas": {"suppliers": "view"}}, "area.refusal@example.test"))
    page = c.get("/contracts")
    assert page.status_code == 403
    assert "This page needs view access to Contracts." in page.text
    assert "Your access level is Custom role (Role for area.refusal@example.test)." in page.text
    assert "An Admin can change your access under Settings" in page.text
    assert "Insufficient role" not in page.text


# ---------------------------------------------------------------- permitted writes (#754)
def _form(address: str, n: int) -> dict:
    return {
        "/suppliers/new": {"name": f"Northwind {n}"},
        "/suppliers/{supplier_id}/edit": {"name": f"Northwind {n}", "notes": "Changed by a custom role"},
        "/contracts/new": {"name": f"Support {n}", "kind": "subscription", "status": "upcoming", "currency": "GBP"},
        "/people/new": {"email": f"new.person{n}@example.test", "display_name": f"New Person {n}"},
        "/teams/new": {"name": f"Field team {n}"},
        "/assets/new": {"name": f"Loan laptop {n}", "category": "hardware", "lifecycle_stage": "in_use",
                        "classification": "Internal", "currency": "GBP"},
        "/locations/new": {"name": f"Depot {n}"},
        "/requests/new": {**base_form(application_name=f"Diagram tool {n}", fs_ticket=f"SR-9000{n}"), **all_reviews()},
        "/admin/tags/new": {"name": f"Branch {n}"},
    }[address]


# Each write, the grants that permit it, the nearest grants that do not, and how its result is stored.
WRITES = [
    ("/suppliers/new", {"areas": {"suppliers": "edit"}}, {"areas": {"suppliers": "view"}}, Supplier, "name"),
    ("/suppliers/{supplier_id}/edit", {"areas": {"suppliers": "edit"}}, {"areas": {"suppliers": "view"}}, Supplier,
     "name"),
    ("/contracts/new", {"areas": {"contracts": "edit"}}, {"areas": {"contracts": "view", "suppliers": "edit"}}, Contract,
     "name"),
    ("/people/new", {"areas": {"people": "edit"}}, {"areas": {"people": "view"}}, User, "email"),
    ("/teams/new", {"areas": {"people": "edit"}}, {"areas": {"people": "view"}}, Team, "name"),
    ("/assets/new", {"areas": {"assets": "edit"}}, {"areas": {"assets": "view"}}, Asset, "name"),
    ("/locations/new", {"areas": {"assets": "edit"}}, {"areas": {"assets": "view"}}, Location, "name"),
    ("/requests/new", {"areas": {"requests": "edit"}}, {"areas": {"requests": "view"}}, SoftwareRequest,
     "application_name"),
    ("/admin/tags/new", {"actions": ["manage_tags"]}, {"areas": {"assets": "edit"}, "actions": ["see_reports"]}, Tag,
     "name"),
]


@pytest.mark.parametrize("address, grants, narrower, model, field", WRITES, ids=[w[0] for w in WRITES])
def test_a_permitted_write_is_stored_and_a_narrower_role_is_refused(app, db, address, grants, narrower, model, field):
    supplier = Supplier(name="Before")
    db.add(supplier)
    db.commit()
    url = address.replace("{supplier_id}", str(supplier.id))

    def stored(n: int) -> int:
        db.expire_all()
        return db.query(model).filter(getattr(model, field) == _form(address, n)[field]).count()

    refused = _signed_in(app, _person(db, narrower, "narrow@example.test"))
    before = db.query(model).count()
    answer = refused.post(url, data={"csrf_token": refused.csrf_token, **_form(address, 1)})
    assert answer.status_code == 403 and not _reaches(answer)
    assert stored(1) == 0 and db.query(model).count() == before

    allowed = _signed_in(app, _person(db, grants, "wide@example.test"))
    before = db.query(model).count()
    assert allowed.post(url, data=_form(address, 2)).status_code == 403  # the role alone is not enough: no CSRF token
    assert stored(2) == 0
    answer = allowed.post(url, data={"csrf_token": allowed.csrf_token, **_form(address, 2)})
    assert answer.status_code == 303, answer.text[:500]
    assert stored(2) == 1
    assert db.query(model).count() == before + (0 if "{" in address else 1)
    assert db.query(AuditEvent).filter(AuditEvent.actor == "wide@example.test").count() == 1
    assert db.query(AuditEvent).filter(AuditEvent.actor == "narrow@example.test").count() == 0
