"""API tokens that can make changes (2.23.0, FINAL): migration 0024, models_api scopes, deps.api_writer and
api_actor, the read check in deps.api_user, app/platform/routes/api_write.py and the token form's permissions.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import text

from app.models import Asset, AuditEvent, SoftwareRequest, User
from app.models import SCOPE_HELP, SCOPES, ApiToken, clean_scopes, issue_token
from tests.html_query import one, text as html_text

ALL = tuple(SCOPES)


def _token(db, *scopes, email="admin@example.test", name="Integration") -> str:
    creator = db.query(User).filter_by(email=email).one()
    _row, plaintext = issue_token(db, name, creator, scopes or ("read",))
    db.commit()
    return plaintext


def _api(client: TestClient, method: str, path: str, token: str | None, body=None, raw: bytes | None = None, *, revision=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if revision:
        headers["If-Match"] = revision
    if raw is not None:
        return client.request(method, path, content=raw, headers={**headers, "Content-Type": "application/json"})
    return client.request(method, path, json=body, headers=headers)


ASSET = {"name": "API laptop", "category": "hardware", "classification": "Internal", "serial_number": "SN-API-1"}


# --------------------------------------------------------------------------- scopes
def test_clean_scopes_orders_and_refuses():
    assert clean_scopes(["assets:update", "read"]) == ["read", "assets:update"]
    with pytest.raises(ValueError, match="Unknown permission: admin"):
        clean_scopes(["read", "admin"])
    with pytest.raises(ValueError, match="Choose at least one permission"):
        clean_scopes([])


def test_a_token_holds_read_by_default_and_unknown_stored_values_grant_nothing(db):
    creator = db.query(User).filter_by(email="admin@example.test").one()
    row, _ = issue_token(db, "Default", creator)
    assert row.scopes == ["read"] and row.allows("read") and not row.allows("assets:create")
    row.scopes = ["read", "everything"]
    assert not row.allows("everything")


def test_tokens_made_before_the_upgrade_read_only(db):
    creator = db.query(User).filter_by(email="admin@example.test").one()
    db.execute(text("INSERT INTO api_tokens (name, token_sha256, created_by, created_at, is_active, expires_at) "
                    "VALUES ('old', :h, :c, now(), true, now() + interval '365 days')"), {"h": "a" * 64, "c": creator.id})
    db.commit()
    row = db.query(ApiToken).filter_by(name="old").one()
    assert row.scopes == ["read"]


def test_the_admin_form_stores_the_ticked_permissions(admin_client, db):
    r = admin_client.post("/admin/tokens/new", data={"csrf_token": admin_client.csrf_token, "name": "Writer",
                                                     "scope_assets:create": "on", "scope_assets:update": "on"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/tokens"
    row = db.query(ApiToken).filter_by(name="Writer").one()
    assert row.scopes == ["assets:create", "assets:update"]
    event = db.query(AuditEvent).filter_by(entity_type="api_token", entity_id=row.id).one()
    assert event.summary == "Created API token Writer with permissions: assets:create, assets:update"


def test_the_admin_form_needs_a_permission(admin_client, db):
    r = admin_client.post("/admin/tokens/new", data={"csrf_token": admin_client.csrf_token, "name": "Nothing"})
    assert r.status_code == 200 and "Choose at least one permission." in r.text
    assert db.query(ApiToken).count() == 0


# --------------------------------------------------------------------------- who may call
def test_a_token_without_read_cannot_read(client, db):
    token = _token(db, "assets:create")
    assert _api(client, "GET", "/api/v1/assets", token).status_code == 403
    assert _api(client, "GET", "/api/v1/assets", _token(db, "read", name="Reader")).status_code == 200


def test_changes_need_a_bearer_token_not_a_cookie(admin_client):
    r = admin_client.post("/api/v1/assets", json=ASSET)
    assert r.status_code == 401 and r.json()["detail"] == "Changes need an API token"


@pytest.mark.parametrize("header", ["Bearer nope", "Basic abc", "Bearer "])
def test_bad_credentials_are_401(client, header):
    assert client.post("/api/v1/assets", json=ASSET, headers={"Authorization": header}).status_code == 401


def test_a_token_needs_the_scope(client, db):
    r = _api(client, "POST", "/api/v1/assets", _token(db, "read", "assets:update"), ASSET)
    assert r.status_code == 403 and r.json()["detail"] == "This token is not allowed to: add assets"
    assert db.query(Asset).count() == 0


def test_the_creator_must_still_be_an_editor(client, db):
    token = _token(db, *ALL)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.is_owner = False  # the bootstrap admin is an Owner (#358); an Owner must be an admin
    admin.role = "viewer"
    db.commit()
    r = _api(client, "POST", "/api/v1/assets", token, ASSET)
    assert r.status_code == 403 and "can no longer make changes" in r.json()["detail"]


def test_a_revoked_token_or_inactive_creator_is_401(client, db):
    token = _token(db, *ALL)
    row = db.query(ApiToken).one()
    row.is_active = False
    db.commit()
    assert _api(client, "POST", "/api/v1/assets", token, ASSET).status_code == 401
    row.is_active = True
    db.query(User).filter_by(email="admin@example.test").one().is_active = False
    db.commit()
    assert _api(client, "POST", "/api/v1/assets", token, ASSET).status_code == 401


# --------------------------------------------------------------------------- creating assets
def test_create_an_asset(client, db):
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create", name="CMDB feed"), ASSET)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "API laptop" and body["asset_tag"] and r.headers["location"] == f"/api/v1/assets/{body['id']}"
    asset = db.get(Asset, body["id"])
    assert asset.serial_number == "SN-API-1" and asset.lifecycle_stage == "in_use"
    event = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="create").one()
    assert event.actor == "api token CMDB feed (admin@example.test)"


@pytest.mark.parametrize("body,detail", [
    ({**ASSET, "evil": 1}, "Unknown field: evil"),
    ({**ASSET, "asset_tag": "HW-1"}, "Unknown field: asset_tag"),
    ({**ASSET, "name": {"x": 1}}, "Field name: use a string"),
    ({**ASSET, "notes": "x" * 20001}, "Field notes is too long."),
])
def test_refused_bodies(client, db, body, detail):
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), body)
    assert r.status_code == 400 and r.json()["detail"].startswith(detail), r.text
    assert db.query(Asset).count() == 0


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b"\"text\"", b"", b"\xff\xfe"])
def test_the_body_must_be_a_json_object(client, db, raw):
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), raw=raw)
    assert r.status_code == 400 and r.json()["detail"] == "The body must be a JSON object."


def test_too_many_fields(client, db):
    body = {f"f{n}": "x" for n in range(201)}
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), body)
    assert r.status_code == 400 and r.json()["detail"] == "At most 200 fields."


def test_the_form_rules_apply(client, db):
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), {**ASSET, "category": "nope"})
    assert r.status_code == 400 and "Category must be one of the known categories." in r.json()["errors"]


def test_json_values_become_form_values(client, db):
    body = {**ASSET, "contains_personal_data": True, "criticality": 3, "purchase_cost": 12.5}
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), body)
    assert r.status_code == 201, r.text
    asset = db.get(Asset, r.json()["id"])
    assert asset.contains_personal_data is True and asset.criticality == 3 and str(asset.purchase_cost) == "12.50"


def test_creating_straight_into_retired_needs_the_retire_scope(client, db):
    body = {**ASSET, "lifecycle_stage": "retired"}
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create"), body)
    assert r.status_code == 403 and db.query(Asset).count() == 0
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create", "assets:retire", name="Both"), body)
    assert r.status_code == 201


# --------------------------------------------------------------------------- changing assets
def _existing(client, db) -> dict:
    r = _api(client, "POST", "/api/v1/assets", _token(db, "assets:create", name="Seeder"), ASSET)
    return {**r.json(), "revision": r.headers["ETag"]}


def test_patch_changes_only_the_fields_sent(client, db):
    created = _existing(client, db)
    token = _token(db, "assets:update", name="Updater")
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", token, {"name": "Renamed"}, revision=created["revision"])
    assert r.status_code == 200 and r.json()["name"] == "Renamed"
    db.expire_all()
    asset = db.get(Asset, created["id"])
    assert asset.serial_number == "SN-API-1" and asset.classification == "Internal"
    event = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="update").one()
    assert event.actor == "api token Updater (admin@example.test)" and event.changes["name"] == ["API laptop", "Renamed"]


def test_patch_with_no_change_writes_no_audit_entry(client, db):
    created = _existing(client, db)
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", _token(db, "assets:update", name="U"),
             {"name": "API laptop"}, revision=created["revision"])
    assert r.status_code == 200
    assert db.query(AuditEvent).filter_by(entity_type="asset", action="update").count() == 0


def test_patch_refusals(client, db):
    created = _existing(client, db)
    token = _token(db, "assets:update", name="U")
    assert _api(client, "PATCH", "/api/v1/assets/999999", token, {"name": "x"}).status_code == 404
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", token, {}, revision=created["revision"])
    assert r.status_code == 400 and r.json()["detail"] == "Send at least one field to change."
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", token, {"category": "nope"}, revision=created["revision"])
    assert r.status_code == 400 and r.json()["errors"]
    db.expire_all()
    assert db.get(Asset, created["id"]).category == "hardware"


def test_retiring_through_patch_needs_the_retire_scope(client, db):
    created = _existing(client, db)
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", _token(db, "assets:update", name="U"),
             {"lifecycle_stage": "retired"}, revision=created["revision"])
    assert r.status_code == 403
    db.expire_all()
    assert db.get(Asset, created["id"]).lifecycle_stage == "in_use"
    both = _token(db, "assets:update", "assets:retire", name="UR")
    assert _api(client, "PATCH", f"/api/v1/assets/{created['id']}", both, {"lifecycle_stage": "lost_stolen"}, revision=created["revision"]).status_code == 200


def test_bringing_a_retired_asset_back_needs_the_retire_scope(client, db):
    created = _existing(client, db)
    result = _api(client, "POST", f"/api/v1/assets/{created['id']}/retire", _token(db, "assets:retire", name="R"))
    created["revision"] = result.headers["ETag"]
    r = _api(client, "PATCH", f"/api/v1/assets/{created['id']}", _token(db, "assets:update", name="U"),
             {"lifecycle_stage": "in_stock"}, revision=created["revision"])  # 3.13.0: Retired can go back to In stock, not straight to In use
    assert r.status_code == 403
    db.expire_all()
    assert db.get(Asset, created["id"]).lifecycle_stage == "retired"


def test_the_retire_route(client, db):
    created = _existing(client, db)
    token = _token(db, "assets:retire", name="Retirer")
    r = _api(client, "POST", f"/api/v1/assets/{created['id']}/retire", token)
    assert r.status_code == 200 and r.json()["lifecycle_stage"] == "retired"
    assert _api(client, "POST", f"/api/v1/assets/{created['id']}/retire", token).status_code == 200
    events = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=created["id"], action="retire").all()
    assert len(events) == 1 and events[0].actor == "api token Retirer (admin@example.test)"
    assert _api(client, "POST", "/api/v1/assets/999999/retire", token).status_code == 404
    assert _api(client, "POST", f"/api/v1/assets/{created['id']}/retire",
                _token(db, "assets:update", name="U")).status_code == 403


# --------------------------------------------------------------------------- software requests
def test_create_a_software_request(client, db):
    token = _token(db, "requests:create", name="Freshservice")
    r = _api(client, "POST", "/api/v1/requests", token, {"application_name": "Notion", "fs_ticket": "SR-1234",
                                                         "requester_email": "a@example.test", "decision": "withdrawn",
                                                         "decision_date": "2026-11-29"})
    assert r.status_code == 201, r.text
    req = db.get(SoftwareRequest, r.json()["id"])
    assert req.application_name == "Notion" and req.asset_id is None
    assert req.created_by == "api token Freshservice (admin@example.test)"
    assert db.query(AuditEvent).filter_by(entity_type="software_request", entity_id=req.id).one().actor == req.created_by


def test_software_request_refusals(client, db):
    token = _token(db, "requests:create")
    r = _api(client, "POST", "/api/v1/requests", token, {"application_name": "X", "asset_id": 1})
    assert r.status_code == 400 and r.json()["detail"] == "Unknown field: asset_id"
    r = _api(client, "POST", "/api/v1/requests", token, {"application_name": ""})
    assert r.status_code == 400 and r.json()["errors"]
    assert db.query(SoftwareRequest).count() == 0
    assert _api(client, "POST", "/api/v1/requests", _token(db, "assets:create", name="A"),
                {"application_name": "X", "decision": "withdrawn", "decision_date": "2026-11-29"}).status_code == 403


def test_the_body_never_echoes_secrets(client, db):
    token = _token(db, "assets:create")
    r = _api(client, "POST", "/api/v1/assets", token, ASSET)
    assert token not in json.dumps(r.json())


def test_the_ticks_come_back_after_a_refused_name(admin_client, db):
    r = admin_client.post("/admin/tokens/new", data={"csrf_token": admin_client.csrf_token, "name": "",
                                                     "scope_assets:retire": "on"})
    assert r.status_code == 200 and "Name is required." in r.text
    doc = document_fromstring(r.text)
    form = one(doc.xpath("//form[@action='/admin/tokens/new']"), "new token form")
    assert not doc.xpath("//input[@name='scope_read'][@checked]")
    for key, label in SCOPES.items():
        box = one(form.xpath(".//input[@name=$name]", name=f"scope_{key}"), key)
        assert box.get("type") == "checkbox" and box.get("value") == "on"
        assert box.get("id") and "disabled" not in box.attrib
        caption = one(form.xpath(".//label[@for=$id]", id=box.get("id")), f"{key} label")
        assert html_text(caption) == f"{label} {SCOPE_HELP[key]}"
        assert ("checked" in box.attrib) == (key == "assets:retire"), key
    assert db.query(ApiToken).count() == 0
