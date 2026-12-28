"""Regression tests for the findings of code review pass 1 (security and authentication)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import security
from app.models import User
from app.product import SESSION_COOKIE
from tests.test_auth_dashboard import csrf_from

# These tests cover password sign-in as it was before 2.18.0; the authenticator app requirement has its own
# tests (tests/test_local_mfa_foundation.py), so it is switched off here.
pytestmark = pytest.mark.usefixtures("local_mfa_off")

PASSWORD = "correct horse battery staple"  # bootstrap admin password from tests/conftest.py


def _login(app) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    page = c.get("/login").text
    token = csrf_from(page, "/login")
    r = c.post("/login", data={"csrf_token": token, "email": "admin@example.test", "password": PASSWORD, "next": "/"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    return c


def _csrf(client: TestClient, path: str = "/account") -> str:
    return csrf_from(client.get(path).text, "/account/password")


def test_changing_own_password_ends_other_sessions_but_keeps_this_one(app):
    laptop = _login(app)
    stolen = _login(app)  # e.g. a copied cookie
    assert stolen.get("/assets").status_code == 200
    r = laptop.post("/account/password", data={
        "csrf_token": _csrf(laptop), "current_password": PASSWORD,
        "new_password": "a brand new passphrase 2026", "confirm_password": "a brand new passphrase 2026"})
    assert r.status_code == 303
    assert laptop.get("/assets").status_code == 200
    r = stolen.get("/assets")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_admin_reset_ends_the_target_users_sessions(app, admin_client, db):
    person = User(email="victim@example.test", display_name="V", role="editor",
                  password_hash=security.hash_password("original password 123"))
    db.add(person)
    db.commit()
    victim = TestClient(app, follow_redirects=False)
    victim.post(f"/test/sign-in/{person.id}")
    assert victim.get("/assets").status_code == 200
    r = admin_client.post(f"/admin/users/{person.id}/password", data={
        "csrf_token": admin_client.csrf_token, "new_password": "reset by admin 2026!", "confirm_password": "reset by admin 2026!"})
    assert r.status_code == 303
    assert victim.get("/assets").status_code == 303
    assert admin_client.get("/assets").status_code == 200  # the admin's own session is untouched


def test_session_without_credential_stamp_is_rejected(app, db):
    """A cookie carrying only a uid (the 1.0 format, or a forged one) must not be accepted."""
    c = TestClient(app, follow_redirects=False)
    c.post("/test/sign-in/1")
    assert c.get("/assets").status_code == 200
    import base64
    import json

    from itsdangerous import TimestampSigner

    forged = TimestampSigner(app.state.settings.secret_key).sign(base64.b64encode(json.dumps({"uid": 1}).encode())).decode()
    c.cookies.set(SESSION_COOKIE, forged)
    assert c.get("/assets").status_code == 303


def test_failed_password_change_does_not_echo_the_new_password(app):
    c = _login(app)
    r = c.post("/account/password", data={
        "csrf_token": _csrf(c), "current_password": PASSWORD,
        "new_password": "secret-new-value-xyz-1", "confirm_password": "different-value-xyz-2"})
    assert r.status_code == 200 and "do not match" in r.text
    assert "secret-new-value-xyz-1" not in r.text and "different-value-xyz-2" not in r.text


def test_deactivated_account_burns_one_hash_like_any_other(db, monkeypatch):
    user = User(email="gone@example.test", display_name="Gone", role="viewer",
                password_hash=security.hash_password("whatever password 1"), is_active=False)
    db.add(user)
    db.commit()
    calls = []
    real = security.verify_password
    monkeypatch.setattr(security, "verify_password", lambda p, h: calls.append(h) or real(p, h))
    assert security.authenticate(db, "gone@example.test", "whatever password 1") is None
    assert calls == [None]  # hashed once, against the dummy, never against the real hash


@pytest.mark.parametrize("path", [
    "/assets?owner=\u00b2", "/contracts?owner=\u00b2", "/export/assets.csv?owner=\u00b2",
    "/api/v1/assets?owner=\u00b2", "/api/v1/contracts?owner=\u00b2", "/assets?owner=\u2460",
])
def test_unicode_digits_in_ids_do_not_cause_500s(admin_client, path):
    """'\u00b2'.isdigit() is True but int('\u00b2') raises: the id guards must accept ASCII digits only."""
    assert admin_client.get(path).status_code in (200, 400, 422)


def test_unicode_digits_in_form_ids_do_not_cause_500s(admin_client, make_asset):
    asset = make_asset()
    r = admin_client.post(f"/assets/{asset.id}/links", data={
        "csrf_token": admin_client.csrf_token, "to_asset_id": "\u00b2", "relation": "depends_on"})
    assert r.status_code in (200, 303, 400)
