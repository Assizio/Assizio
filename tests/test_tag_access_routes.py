"""Every route keeps to the limit by tag (2.44.0, issue #82; docs/TAG-ACCESS-SPEC.md, Proof).

A hidden asset with distinctive text, the records around it and an untagged asset are seeded; then every GET route in
the app is called as a Viewer, an Editor and an Admin limited to another tag, with each path parameter filled from the
hidden asset and the records around it, and no answer may hold any of the hidden text. The same call by somebody of that
role without a limit shows which pages hold the hidden text at all, and only those count as checked (#731). Every route's dependency is
also read: admin routes refuse limited people unless named in ALLOWED_ADMIN, and the editor-level routes that change
or read the whole register refuse them too.

Core's tests. Those that need ee/ are in ee/tests/test_tag_access_routes.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.models import (
    AssetCheckout, AssetLink, AssetRepair, AssetTag, AuditEvent, ContractAsset, SourceRecord, Team, TeamMember,
    User, issue_token, utcnow,
)
from app.platform.services import modules
from app.register.services import tags
from tests import paid_rows


MARKERS = ("Zanzibar", "ZZSECRET123", "zz-secret-host", "Quokka")


# Admin routes a limited admin may use: actions on one asset they can already see (design call 6).
ALLOWED_ADMIN = {("GET", "/assets/{asset_id}/delete"), ("POST", "/assets/{asset_id}/delete")}


# Editor-level routes that see or change the whole register (design calls 6 and 17).
WHOLE_REGISTER = {
    ("GET", "/software/decisions/new"), ("POST", "/software/decisions/new"),
    ("POST", "/software/{product}/applications"),
    ("POST", "/software/{product}/correction/{step}"),
    ("POST", "/software/{product}/decision"),  # #628: a company software decision, whole register
    ("POST", "/suppliers/publishers/link"), ("POST", "/suppliers/decisions/{step}"),
    ("GET", "/import/assets"), ("POST", "/import/assets"), ("POST", "/import/assets/map"),
    ("GET", "/import/assets/jobs/{token}"), ("GET", "/import/assets/jobs/{token}/status"),
    ("GET", "/reconciliation"), ("GET", "/reconciliation/items/{item_id}"),
    ("POST", "/reconciliation/items/{item_id}/merge"), ("POST", "/reconciliation/items/{item_id}/keep-separate"),
    ("POST", "/reconciliation/items/{item_id}/defer"), ("POST", "/reconciliation/do-not-merge"),
    ("POST", "/reconciliation/do-not-merge/{rule_id}/delete"),
    ("GET", "/reconciliation/explain"), ("POST", "/reconciliation/explain/merge"),
    ("POST", "/reconciliation/explain/relationship-correction"),
    ("POST", "/assets/{asset_id}/queue-field-conflicts"),
    ("GET", "/teams/new"), ("POST", "/teams/new"),
    ("POST", "/teams/{team_id}/members"), ("POST", "/teams/{team_id}/members/{user_id}/delete"),
    ("POST", "/teams/{team_id}/rename"), ("POST", "/teams/{team_id}/delete"), ("GET", "/audit"),
    ("POST", "/records/{kind}/{record_id}/notes"),  # #267: team and licence notes are whole-register records
    ("GET", "/reports/coverage-policies/new"),
    ("POST", "/reports/coverage-policies"),
    ("GET", "/reports/coverage-policies/{policy_id}/edit"),
    ("POST", "/reports/coverage-policies/{policy_id}"),
    ("POST", "/reports/coverage-policies/{policy_id}/delete"),
    ("POST", "/reports/coverage-policies/{policy_id}/notify"),
    ("POST", "/suggestions/refresh"),
}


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


def _dependencies(route):
    stack = list(route.dependant.dependencies)
    while stack:
        dep = stack.pop()
        yield dep.call
        stack.extend(dep.dependencies)


def _gate(route):
    for call in _dependencies(route):
        if hasattr(call, "minimum_role"):
            return call
    return None


@pytest.fixture()
def world(db, make_asset, make_contract):
    office, servers = tags.create_tag(db, "Office A", "test"), tags.create_tag(db, "Servers", "test")
    db.commit()
    visible = make_asset(name="Visible laptop", serial_number="VIS-1")
    hidden = make_asset(name="Zanzibar server", serial_number="ZZSECRET123", hostname="zz-secret-host")
    loose = make_asset(name="Quokka printer")
    for asset, tag in ((visible, office), (hidden, servers)):
        db.add(AssetTag(asset_id=asset.id, tag_id=tag.id))
    db.commit()
    tags.refresh_copies(db, [visible.id, hidden.id])
    person = User(email="owner.person@example.test", display_name="Owner Person", role="staff", is_active=True)
    db.add(person)
    db.flush()
    hidden.owner_id = person.id
    hidden.assigned_user_id = person.id
    contract = make_contract()
    team = Team(name="Infrastructure", name_key="infrastructure")
    db.add(team)
    db.flush()
    hidden.owner_group = "Infrastructure"
    db.add_all([
        ContractAsset(contract_id=contract.id, asset_id=visible.id),
        ContractAsset(contract_id=contract.id, asset_id=hidden.id),
        AssetLink(from_asset_id=visible.id, to_asset_id=hidden.id, relation="depends_on"),
        SourceRecord(source="vcenter", external_id="vm-zz", asset_id=hidden.id, payload={"name": "Zanzibar"},
                     synced_at=utcnow() - timedelta(days=1)),
        AssetCheckout(asset_id=hidden.id, user_id=person.id, recipient_email=person.email, recipient_name="Owner Person",
                      checked_out_at=utcnow(), checked_out_by="test"),
        AuditEvent(actor="test", action="update", entity_type="asset", entity_id=hidden.id,
                   summary="Updated Zanzibar server"),
        AssetRepair(asset_id=visible.id, fault="Visible hinge", opened_by="test"),
        AssetRepair(asset_id=hidden.id, fault="Zanzibar fan", opened_by="test"),
    ])
    modules.save(db, {key: True for key in modules.MODULES}, "test")  # #731: a module that is off answers 404
    db.commit()
    users, unlimited = {}, {}
    for role in ("viewer", "editor", "admin"):
        user = User(email=f"limited.{role}@example.test", display_name=f"Limited {role}", role=role, is_active=True)
        db.add(user)
        db.flush()
        users[role] = user
        paid_rows.set_limits(db, [office.id], "test", user=user)
        unlimited[role] = User(email=f"open.{role}@example.test", display_name=f"Open {role}", role=role, is_active=True)
        db.add(unlimited[role])
    db.commit()
    return {"visible": visible, "hidden": hidden, "loose": loose, "person": person, "contract": contract,
            "team": team, "users": users, "unlimited": unlimited, "office": office, "servers": servers}


def _client(app, user):
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _leaks(text: str) -> list[str]:
    return [marker for marker in MARKERS if marker in text]


WITHHELD, REFUSED, UNPROVEN = "withheld", "refused", "unproven"


def _visit(limited, unlimited, url):
    """What a limited person gets at an address: (outcome, leaks).

    A page proves something only when it shows the hidden records to somebody of the same role without a limit (#731).
    It is then WITHHELD when the limited person gets the page without them, and REFUSED when they get 403 or 404. Every
    other page is UNPROVEN: it is still searched for the hidden text, but never counted.
    """
    response, control = limited.get(url), unlimited.get(url)
    assert response.status_code < 500 and control.status_code < 500, url
    leaks = _leaks(response.text) if response.status_code < 400 else []
    if control.status_code != 200 or not _leaks(control.text):
        return UNPROVEN, leaks
    if response.status_code in (403, 404):
        return REFUSED, leaks
    assert response.status_code == 200, (url, response.status_code)
    return WITHHELD, leaks


def test_a_page_whose_module_is_off_is_not_counted(app, db, world):
    """#731: with Repairs off and no repairs the page answers 404 to everybody, which used to count as checked."""
    limited, unlimited = _client(app, world["users"]["viewer"]), _client(app, world["unlimited"]["viewer"])
    assert _visit(limited, unlimited, "/repairs") == (WITHHELD, [])
    db.query(AssetRepair).delete()
    db.commit()
    assert limited.get("/repairs").status_code == 200
    assert _visit(limited, unlimited, "/repairs") == (UNPROVEN, [])  # the page answers, with nothing to withhold
    modules.save(db, {key: key != "repairs" for key in modules.MODULES}, "test")
    db.commit()
    assert limited.get("/repairs").status_code == unlimited.get("/repairs").status_code == 404
    assert _visit(limited, unlimited, "/repairs") == (UNPROVEN, [])


def test_a_leak_is_reported_whether_or_not_the_page_is_counted(app, world):
    unlimited = _client(app, world["unlimited"]["viewer"])
    assert _visit(unlimited, unlimited, "/repairs") == (WITHHELD, ["Zanzibar"])
    anonymous = TestClient(app, follow_redirects=False)
    assert _visit(unlimited, anonymous, "/repairs") == (UNPROVEN, ["Zanzibar"])


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
def test_a_hidden_assets_own_pages_answer_404(app, world, role):
    client = _client(app, world["users"][role])
    for asset in (world["hidden"], world["loose"]):
        # /explore/ is paid: its 404 proves something only with ee/ installed.
        for url in (f"/assets/{asset.id}", f"/api/v1/assets/{asset.id}", f"/explore/asset/{asset.id}"):
            assert client.get(url).status_code == 404, url
    assert client.get(f"/assets/{world['visible'].id}").status_code == 200


def test_every_admin_route_refuses_limited_people_unless_allowed_and_whole_register_routes_too(app):
    wrong = []
    for route in _routes(app):
        gate = _gate(route)
        if gate is None:
            continue
        if not hasattr(gate, "unlimited_only"):
            # #312: a gate without the tag-limit setting (security.require_role) skips the refusal; use user_dep.
            wrong.extend(((method, route.path), gate.minimum_role, "no unlimited_only") for method in route.methods - {"HEAD"})
            continue
        for method in route.methods - {"HEAD"}:
            key = (method, route.path)
            expected = (gate.minimum_role == "admin" and key not in ALLOWED_ADMIN) or key in WHOLE_REGISTER
            if bool(gate.unlimited_only) != expected:
                wrong.append((key, gate.minimum_role, gate.unlimited_only))
    assert wrong == []


def test_an_api_token_keeps_to_its_owners_limit_for_reading_and_changing(app, db, world):
    editor = world["users"]["editor"]
    _row, token = issue_token(db, "limited", editor, scopes=["read", "assets:update"])
    db.commit()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    listed = client.get("/api/v1/assets", headers=headers)
    assert listed.status_code == 200 and not _leaks(listed.text) and "Visible laptop" in listed.text
    assert client.get(f"/api/v1/assets/{world['hidden'].id}", headers=headers).status_code == 404
    patched = client.patch(f"/api/v1/assets/{world['hidden'].id}", headers=headers, json={"notes": "x"})
    assert patched.status_code == 404


def test_team_limits_follow_membership(app, db, world):
    viewer = User(email="team.viewer@example.test", display_name="Team viewer", role="viewer", is_active=True)
    db.add(viewer)
    db.flush()
    db.add(TeamMember(team_id=world["team"].id, user_id=viewer.id))
    db.commit()
    paid_rows.set_limits(db, [world["servers"].id], "test", team=world["team"])
    db.commit()
    client = _client(app, viewer)
    assert client.get(f"/assets/{world['hidden'].id}").status_code == 200
    assert client.get(f"/assets/{world['visible'].id}").status_code == 404


def test_an_owner_and_an_unlimited_admin_see_everything(app, db, world):
    owner = User(email="the.owner@example.test", display_name="Owner", role="admin", is_owner=True, is_active=True)
    db.add(owner)
    db.commit()
    client = _client(app, owner)
    for asset in (world["hidden"], world["loose"], world["visible"]):
        assert client.get(f"/assets/{asset.id}").status_code == 200
