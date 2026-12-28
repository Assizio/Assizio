"""The first admin by invitation (2.50.0; docs/HOSTING-READINESS-SPEC.md, design calls 16 and 17): app/platform/services/bootstrap.py,
the first-admin command, the invitation link and the Microsoft sign-in guard in app/platform/services/sso.py.

An empty register has no password to sign in with and no Microsoft account it may create, so the single-use link from
``first-admin`` is the only way in. Two processes starting on an empty database must not both create one.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy.orm import Session

from app import cli, migrate
from app.main import create_app
from app.models import AuditEvent, User, UserInvitation, utcnow
from app.platform.routes.auth import LOGIN_ERROR
from app.platform.services import audit, bootstrap, invitations, sso
from app.platform.services.bootstrap import FirstAdminError, ensure_bootstrap_admin, invite_first_admin
from tests.html_query import one, text
from tests.hosting_fixtures import hosted_env, hosted_settings  # noqa: F401
from tests.test_auth_dashboard import csrf_from

ADMIN_PASSWORD = "a long password for the first admin"
ALREADY_ACCOUNTS = ("The register already has accounts, so there is no first admin to invite. Invite people from "
                    "Admin, Users.")
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
OID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
SECRET = "client~secret~value~0123456789"


# ------------------------------------------------------------------ helpers
@pytest.fixture()
def empty_database(make_empty_engine, settings):
    """A migrated database with no accounts, and the settings that point at it."""
    engine = make_empty_engine()
    migrate.upgrade(engine)
    url = engine.url.render_as_string(hide_password=False)
    return replace(settings, database_url=url, bootstrap_admin_password=""), engine


@pytest.fixture()
def empty_app(empty_database):
    """A non-hosted app on the empty database (no bootstrap password, so no admin is created)."""
    settings, _engine = empty_database
    application = create_app(settings)
    yield application
    application.state.engine.dispose()


def _token_of(link: str) -> str:
    return link.rsplit("/", 1)[1]


class _FakeMsal:
    """Stand-in for msal.ConfidentialClientApplication, as in tests/test_sso_foundation.py."""

    claims: dict = {}

    def __init__(self, client_id, authority, client_credential):
        pass

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, response_mode=None, **kw):
        state = secrets.token_urlsafe(8)
        return {"auth_uri": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize?state={state}",
                "state": state, "nonce": secrets.token_urlsafe(8), "code_verifier": "VERIFIER-" + state,
                "redirect_uri": redirect_uri, "scope": ["openid", "profile", "offline_access"]}

    def acquire_token_by_auth_code_flow(self, flow, response):
        if flow.get("state") != response.get("state"):
            raise ValueError("state mismatch")
        return {"id_token_claims": dict(_FakeMsal.claims), "access_token": "not-used"}


def _claims(**overrides) -> dict:
    base = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "tid": TENANT, "oid": OID, "aud": CLIENT,
            "preferred_username": "jane.doe@example.org", "name": "Jane Doe", "amr": ["pwd", "mfa"],
            "exp": int(time.time()) + 3600}
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


# ------------------------------------------------------------------ the invitation itself
def test_the_first_admin_is_an_owner_without_a_password_and_one_single_use_link(empty_database):
    settings, engine = empty_database
    now = utcnow()
    with Session(engine) as db:
        invited = invite_first_admin(db, "Owner@Example.org", "https://org.example", now=now)
        db.commit()
        users = db.query(User).all()
        assert [(u.email, u.role, u.is_owner, u.password_hash, u.display_name, u.is_active) for u in users] == [
            ("owner@example.org", "admin", True, None, "Owner", True)]
        token = _token_of(invited.link)
        assert invited.link == f"https://org.example/invite/{token}" and len(token) == 43
        rows = db.query(UserInvitation).all()
        assert len(rows) == 1
        assert rows[0].user_id == users[0].id
        assert rows[0].token_sha256 == hashlib.sha256(token.encode()).hexdigest()
        assert rows[0].token_sha256 != token
        assert rows[0].expires_at - rows[0].created_at == timedelta(hours=72)
        assert invited.expires_at == now + timedelta(hours=72) == rows[0].expires_at
        assert db.query(AuditEvent).filter(AuditEvent.action == "invite").count() == 1


@pytest.mark.parametrize("email, address", [
    ("it@example.org", "http://org.example"),
    ("it@example.org", "https://org.example/x"),
    ("not-an-address", "https://org.example"),
    ("it@example.org", "ftp://org.example"),
])
def test_an_invitation_is_refused_for_a_bad_address_or_an_unsafe_register_address(empty_database, email, address):
    _settings, engine = empty_database
    with Session(engine) as db:
        with pytest.raises(FirstAdminError):
            invite_first_admin(db, email, address)
        db.rollback()
        assert db.query(User).count() == 0
        assert db.query(UserInvitation).count() == 0


def test_an_invitation_is_refused_once_the_register_has_any_account(empty_database):
    _settings, engine = empty_database
    with Session(engine) as db:
        db.add(User(email="staff@example.org", display_name="Staff", role="viewer", is_active=True))
        db.commit()
        with pytest.raises(FirstAdminError) as refused:
            invite_first_admin(db, "owner@example.org", "https://org.example")
        assert str(refused.value) == ALREADY_ACCOUNTS
        db.rollback()
        assert [u.email for u in db.query(User).all()] == ["staff@example.org"]


# ------------------------------------------------------------------ the link over HTTP
def test_the_link_works_once_and_then_says_it_is_not_valid(empty_app):
    with empty_app.state.session_factory() as db:
        invited = invite_first_admin(db, "owner@example.org", "https://org.example")
        db.commit()
        user_id = invited.user.id
    token = _token_of(invited.link)
    client = TestClient(empty_app, follow_redirects=False)
    page = client.get(f"/invite/{token}")
    assert page.status_code == 200 and "owner@example.org" in page.text
    csrf = csrf_from(page.text, f"/invite/{token}")
    first = client.post(f"/invite/{token}", data={"csrf_token": csrf, "password": ADMIN_PASSWORD,
                                                  "confirm_password": ADMIN_PASSWORD})
    assert first.status_code == 303 and first.headers["location"] == "/login"
    again = {"password": "another long password 1", "confirm_password": "another long password 1"}
    # Accepting ends the browser's session (#1009), so the earlier form's token has gone with it.
    assert client.post(f"/invite/{token}", data={"csrf_token": csrf, **again}).status_code == 403
    fresh = csrf_from(client.get("/login").text, "/login")
    second = client.post(f"/invite/{token}", data={"csrf_token": fresh, **again})
    assert second.status_code == 404 and invitations.INVALID in second.text
    with empty_app.state.session_factory() as db:
        assert db.get(User, user_id).password_hash is not None
    login_page = client.get("/login")
    signed_in = client.post("/login", data={"csrf_token": csrf_from(login_page.text, "/login"), "email": "owner@example.org",
                                            "password": ADMIN_PASSWORD})
    # The password is accepted; the authenticator app set-up that every account must do next follows (2.18.0).
    assert signed_in.status_code == 303 and signed_in.headers["location"] == "/login/enrol"


def test_after_seventy_three_hours_the_link_is_refused_and_a_new_link_replaces_it(empty_app, monkeypatch):
    """Review fix: an unused first-admin link that expired must not leave the register with no way in. A new link
    replaces it (the old one stays refused), for the same account, with the address given the second time."""
    with empty_app.state.session_factory() as db:
        invited = invite_first_admin(db, "owner@example.org", "https://org.example")
        db.commit()
    token = _token_of(invited.link)
    later = utcnow() + timedelta(hours=73)
    monkeypatch.setattr(invitations, "utcnow", lambda: later)
    client = TestClient(empty_app, follow_redirects=False)
    page = client.get(f"/invite/{token}")
    assert page.status_code == 404 and invitations.INVALID in page.text
    with empty_app.state.session_factory() as db:
        again = invite_first_admin(db, "other@example.org", "https://org.example", now=later)
        db.commit()
        assert [u.email for u in db.query(User).all()] == ["other@example.org"]
        assert again.user.id == invited.user.id
    assert client.get(f"/invite/{token}").status_code == 404  # the old link stays refused
    assert client.get(f"/invite/{_token_of(again.link)}").status_code == 200


def test_once_the_first_admin_has_a_password_no_new_first_admin_link_is_possible(empty_app):
    with empty_app.state.session_factory() as db:
        invited = invite_first_admin(db, "owner@example.org", "https://org.example")
        db.commit()
        user = db.get(User, invited.user.id)
        from app.security import hash_password

        user.password_hash = hash_password("a long enough password 1")
        db.commit()
        with pytest.raises(FirstAdminError) as refused:
            invite_first_admin(db, "other@example.org", "https://org.example")
        assert str(refused.value) == ALREADY_ACCOUNTS


# ------------------------------------------------------------------ no other way in on an empty register
def test_a_password_sign_in_for_the_invited_email_fails_because_there_is_no_password(empty_app):
    with empty_app.state.session_factory() as db:
        invite_first_admin(db, "owner@example.org", "https://org.example")
        db.commit()
    client = TestClient(empty_app, follow_redirects=False)
    csrf = csrf_from(client.get("/login").text, "/login")
    response = client.post("/login", data={"csrf_token": csrf, "email": "owner@example.org",
                                           "password": ADMIN_PASSWORD})
    assert response.status_code == 200 and LOGIN_ERROR in response.text


def test_microsoft_sign_in_creates_no_account_while_the_register_is_empty(empty_database, monkeypatch):
    settings, _engine = empty_database
    application = create_app(settings)
    try:
        monkeypatch.setattr(sso, "msal_factory", _FakeMsal)
        _FakeMsal.claims = _claims()
        with application.state.session_factory() as db:
            errors = sso.save(db, settings.encryption_key, {
                "tenant_id": TENANT, "client_id": CLIENT, "redirect_base": "https://org.example",
                "client_secret": SECRET, "enabled": "on", "require_mfa": "on", "auto_create": "on",
                "password_sign_in": "on", "_checkboxes": "1"}, "admin@example.test")
            assert errors == []
            db.commit()
            sso.refresh_policy(application, db)
        https = TestClient(application, base_url="https://testserver", follow_redirects=False)
        start = https.get("/auth/entra/start", params={"next": "/"})
        assert start.status_code == 303
        state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
        callback = https.post("/auth/entra/callback", data={"code": "the-code", "state": state})
        assert callback.status_code == 303 and "sso_error=" in callback.headers["location"]
        page = https.get(callback.headers["location"]).text
        alert = one(document_fromstring(page).find_class("errors"), "sign-in error")
        assert alert.get("role") == "alert"
        message = text(alert)
        assert message == sso.MSG_NO_ACCOUNT
        with application.state.session_factory() as db:
            assert db.query(User).count() == 0
    finally:
        application.state.engine.dispose()


def test_a_hosted_app_on_an_empty_database_creates_no_admin_from_the_environment(empty_database, hosted_env,
                                                                                  hosted_settings):
    settings, engine = empty_database
    hosted = replace(hosted_settings, database_url=settings.database_url, bootstrap_admin_password="")
    application = create_app(hosted)
    try:
        with application.state.session_factory() as db:
            assert db.query(User).count() == 0
    finally:
        application.state.engine.dispose()
    with Session(engine) as db:
        ensure_bootstrap_admin(db, replace(hosted, bootstrap_admin_password="a long bootstrap password"))
        db.commit()
        assert db.query(User).count() == 0


def test_the_bootstrap_admin_is_an_owner(empty_database):
    """#358: a self-hosted install's first account is its Owner, so someone can make other Owners."""
    settings, engine = empty_database
    settings = replace(settings, bootstrap_admin_password=ADMIN_PASSWORD, bootstrap_admin_email="first@example.test")
    with Session(engine) as db:
        ensure_bootstrap_admin(db, settings)
        assert db.query(User).one().is_owner is True


# ------------------------------------------------------------------ two at once
def _race(engine, work) -> list:
    """Run ``work(session)`` in two threads, each with its own session, released together; the outcomes."""
    barrier = threading.Barrier(2)
    outcomes: list = []
    lock = threading.Lock()

    def run_one():
        with Session(engine) as db:
            barrier.wait()
            try:
                result = work(db)
                outcome = result
            except Exception as exc:  # noqa: BLE001 - the outcome is what the test compares
                outcome = type(exc).__name__
            with lock:
                outcomes.append(outcome)

    threads = [threading.Thread(target=run_one) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert all(not thread.is_alive() for thread in threads)
    return outcomes


def test_two_starts_on_an_empty_database_create_one_bootstrap_admin(empty_database, monkeypatch):
    settings, engine = empty_database
    settings = replace(settings, bootstrap_admin_password=ADMIN_PASSWORD, bootstrap_admin_email="admin@example.test")
    real_hash = bootstrap.hash_password

    def slow_hash(password):  # holds the first start inside its transaction, so the other one must wait for the lock
        time.sleep(0.5)
        return real_hash(password)

    monkeypatch.setattr(bootstrap, "hash_password", slow_hash)

    def work(db):
        ensure_bootstrap_admin(db, settings)
        db.commit()
        return "done"

    assert _race(engine, work) == ["done", "done"]
    with Session(engine) as db:
        assert [u.email for u in db.query(User).all()] == ["admin@example.test"]


def test_two_invitations_at_once_make_one_first_admin(empty_database, monkeypatch):
    _settings, engine = empty_database
    real_record = audit.record

    def slow_record(*args, **kwargs):  # holds the winner inside its transaction, after the account is added
        time.sleep(0.5)
        return real_record(*args, **kwargs)

    monkeypatch.setattr(audit, "record", slow_record)

    def work(db):
        invite_first_admin(db, "owner@example.org", "https://org.example")
        db.commit()
        return "invited"

    # Both may succeed (the second, seeing the first admin's link unused, replaces it), but there is only ever one
    # first admin and at most one usable link.
    results = _race(engine, work)
    assert set(results) <= {"FirstAdminError", "invited"} and "invited" in results
    with Session(engine) as db:
        assert db.query(User).count() == 1
        usable = db.query(UserInvitation).filter(UserInvitation.used_at.is_(None),
                                                 UserInvitation.cancelled_at.is_(None)).count()
        assert usable == 1


# ------------------------------------------------------------------ the command
def test_the_first_admin_command_prints_the_link_once_and_then_refuses(empty_app, capsys):
    assert cli.main(["first-admin", "--email", "a@b.example", "--address", "https://org.example"], app=empty_app) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 2 and lines[0].startswith("First admin a@b.example created. Send them this link; it works once, "
                                                  "until ")
    assert lines[1].startswith("https://org.example/invite/") and out.count("/invite/") == 1
    # Before the link is used a second run replaces it (and the address); once the admin has a password, no more.
    assert cli.main(["first-admin", "--email", "other@b.example", "--address", "https://org.example"],
                    app=empty_app) == 0
    assert capsys.readouterr().out.count("/invite/") == 1
    with empty_app.state.session_factory() as db:
        from app.security import hash_password

        db.query(User).one().password_hash = hash_password("a long enough password 1")
        db.commit()
    assert cli.main(["first-admin", "--email", "third@b.example", "--address", "https://org.example"],
                    app=empty_app) == 1
    assert capsys.readouterr().out == ALREADY_ACCOUNTS + "\n"
