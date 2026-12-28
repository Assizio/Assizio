"""G1 regression tests: security, auth, config and container changes from the outside review.

Each test pins behaviour that was wrong (or missing) before task G1; the docstring of
each test states the old behaviour it pins, so failures are traceable to an item.
"""
from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

from app import security
from app.config import Settings
from app.constants import DEFAULT_CLASSIFICATION_LEVELS
from app.models import AuditEvent, SignInAccount, User
from app.models import issue_token, user_for_token
from app.deps import api_user
from tests.test_auth_dashboard import csrf_from, post_input

ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct horse battery staple"
THROTTLE_MESSAGE = "Too many sign-in attempts from your network. Wait a few minutes and try again."
DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


# ---------------------------------------------------------------- item 1: scrypt cap
def test_scrypt_runs_hold_one_slot_of_the_bounded_semaphore(monkeypatch):
    """Old code: no limit at all — every concurrent hash ran unbounded and _HASH_SLOTS did not exist."""
    observed: list[int] = []
    real_scrypt = security.hashlib.scrypt
    stored = security.hash_password("some password 12")  # hashed before the patch, for the third call

    def fake_scrypt(*args, **kwargs):
        observed.append(security._HASH_SLOTS._value)  # slots free while this call holds one
        return real_scrypt(*args, **kwargs)

    monkeypatch.setattr(security.hashlib, "scrypt", fake_scrypt)
    security.hash_password("some password 12")
    security.verify_password("some password 12", None)  # the dummy-hash path
    security.verify_password("some password 12", stored)
    assert isinstance(security._HASH_SLOTS, threading.BoundedSemaphore)
    assert security._HASH_SLOTS._value == 4
    assert len(observed) == 3
    assert all(free == 3 for free in observed), "a scrypt call ran without holding a slot"


# ------------------------------------------------------------- item 2: password length cap
def test_password_problems_refuse_more_than_1024_characters():
    """Old code: password_problems had no upper bound, so a 1025-character password validated."""
    assert "Use at most 1024 characters." in security.password_problems("a" * 1025, 12)
    assert "Use at most 1024 characters." not in security.password_problems("a" * 1024, 12)


def test_hash_password_raises_for_more_than_1024_characters():
    """Old code: hash_password accepted any length and spent 32 MiB hashing it."""
    with pytest.raises(ValueError):
        security.hash_password("a" * 1025)


def test_verify_password_over_long_runs_only_the_dummy_hash(monkeypatch):
    """Old code: verify_password hashed the over-long password against the real salt; the
    answer was False by luck, not because the input was refused on the missing-hash path."""
    stored = security.hash_password(ADMIN_PASSWORD)
    calls: list[bytes] = []
    real_scrypt = security.hashlib.scrypt

    def fake_scrypt(password, **kwargs):
        calls.append(password)
        return real_scrypt(password, **kwargs)

    monkeypatch.setattr(security.hashlib, "scrypt", fake_scrypt)
    assert security.verify_password("a" * 1025, stored) is False
    assert len(calls) == 1
    assert calls[0] == b"x", "over-long password must take the dummy-hash timing path"


def test_change_password_form_refuses_more_than_1024_characters(admin_client):
    """Old code: the account form accepted a 1025-character password and stored its hash."""
    token = csrf_from(admin_client.get("/account").text, "/account/password")
    long_password = "z" * 1025
    response = admin_client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": ADMIN_PASSWORD,
            "new_password": long_password,
            "confirm_password": long_password,
        },
    )
    assert response.status_code == 200
    assert "Use at most 1024 characters." in response.text


# ------------------------------------------------------------ item 3: per-IP sign-in throttle
def test_login_throttle_sliding_window():
    """Old code: security.LoginThrottle did not exist."""
    limiter = security.LoginThrottle()
    assert limiter.allow("1.2.3.4", 0.0)
    for _ in range(limiter.max_failures):
        limiter.record_failure("1.2.3.4", 0.0)
    assert not limiter.allow("1.2.3.4", 299.0)  # still inside the 300-second window
    assert limiter.allow("9.9.9.9", 299.0)  # another key is untouched
    assert limiter.allow("1.2.3.4", 301.0)  # the window has slid past the failures


def test_login_throttle_caps_the_table_at_max_keys():
    """Old code: no limiter and therefore no key cap to violate."""
    limiter = security.LoginThrottle(max_failures=1, max_keys=3)
    for key in "abcd":  # four keys into a table capped at three: the oldest is dropped
        limiter.record_failure(key, 0.0)
    assert limiter.allow("a", 0.5)
    assert not limiter.allow("b", 0.5)
    assert not limiter.allow("d", 0.5)


def test_login_returns_429_after_20_failures_from_one_ip_and_other_ips_still_try(client, db):
    """Old code: every attempt ran authenticate and wrote a login_failed audit row, forever."""
    token = csrf_from(client.get("/login").text, "/login")
    for _ in range(20):
        response = client.post(
            "/login",
            data={"email": "ghost@example.test", "password": "wrong password x", "csrf_token": token},
        )
        assert response.status_code == 200
    throttled = client.post(
        "/login",
        data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "csrf_token": token},
    )
    assert throttled.status_code == 429
    assert THROTTLE_MESSAGE in throttled.text
    # authenticate was skipped: no login event even though the password was correct
    assert db.query(AuditEvent).filter_by(action="login").count() == 0
    # the throttled attempt itself wrote no audit event: only the 20 failures did
    assert db.query(AuditEvent).filter_by(action="login_failed").count() == 20
    # a second client IP is unaffected and signs in normally
    other = TestClient(client.app, follow_redirects=False, client=("203.0.113.7", 40000))
    other_token = csrf_from(other.get("/login").text, "/login")
    signed_in = other.post(
        "/login",
        data={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD, "csrf_token": other_token},
    )
    assert signed_in.status_code == 303


# ------------------------------------------------------ item 4: atomic failed-login counter
def test_failed_login_increments_failed_logins_with_one_sql_statement(app, db):
    """Old code: the counter was read in Python and written back by the ORM flush
    ((user.failed_logins or 0) + 1), so two racing failures could lose one increment."""
    statements: list[str] = []

    @event.listens_for(app.state.engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    try:
        assert security.authenticate(db, ADMIN_EMAIL, "wrong password 1") is None
    finally:
        event.remove(app.state.engine, "before_cursor_execute", _capture)

    updates = [s for s in statements if s.lstrip().upper().startswith("UPDATE SIGN_IN_ACCOUNTS") and "failed_logins" in s]
    assert updates, "no failed_logins UPDATE executed"
    assert all("coalesce" in s.lower() for s in updates), updates
    assert db.query(SignInAccount.failed_logins).join(User, User.id == SignInAccount.person_id).filter(
        User.email == ADMIN_EMAIL).scalar() == 1


# -------------------------------------------------------------- item 5: secrets out of repr
def test_settings_repr_hides_the_three_secrets():
    """Old code: Settings' dataclass repr printed secret_key, encryption_key and bootstrap_admin_password.
    From 2.0.0 the PostgreSQL address is hidden too: it carries the database password."""
    settings = Settings(
        database_url="postgresql://asset_register:db-value-four@db/asset_register",
        secret_key="sekret-value-one",
        encryption_key="encryption-value-two",
        bootstrap_admin_email="admin@example.test",
        bootstrap_admin_password="bootstrap-value-three",
    )
    text = repr(settings)
    for secret in ("sekret-value-one", "encryption-value-two", "bootstrap-value-three", "db-value-four"):
        assert secret not in text
    assert "admin@example.test" in text  # still a usable repr of the non-secrets


# ------------------------------------------------------ item 6: blank CLASSIFICATION_LEVELS
def test_blank_classification_levels_fall_back_to_the_defaults(monkeypatch, make_empty_engine):
    """Old code: CLASSIFICATION_LEVELS set to only blanks produced () and no level could be chosen.

    From 1.3.0 the variable only seeds the classification_levels table (migration 0005),
    so the rule is checked on the seeded table.
    """
    from app import migrate
    from app.db import make_session_factory
    from app.register.services import classification

    for raw, expected in ((" , ,, ", list(DEFAULT_CLASSIFICATION_LEVELS)), ("Top Secret, Secret", ["Top Secret", "Secret"])):
        monkeypatch.setenv("CLASSIFICATION_LEVELS", raw)
        engine = make_empty_engine()
        migrate.upgrade(engine)
        with make_session_factory(engine)() as db:
            assert classification.active_names(db) == expected


# --------------------------------------------------------------------------- item 7: CSP
def test_csp_sets_base_uri_and_object_src(client):
    """Old code: the CSP omitted base-uri and object-src."""
    csp = client.get("/login").headers["content-security-policy"]
    assert "base-uri 'none'" in csp
    assert "object-src 'none'" in csp


# -------------------------------------------------------------------- item 8: /healthz
def test_healthz_returns_ok_without_a_session_cookie(client):
    """Old code: /healthz did not exist, so the container probed /login."""
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.text == "ok"
    assert "set-cookie" not in response.headers


def test_healthz_reports_db_unavailable(app, client, monkeypatch):
    """Old code: no health endpoint existed to report a dead database. From 2.50.0 (#110) /healthz is liveness only and
    /readyz carries the database check, answering without naming the reason."""

    class _BrokenEngine:
        def connect(self):
            raise RuntimeError("database is gone")

    monkeypatch.setattr(app.state, "engine", _BrokenEngine())
    assert client.get("/healthz").text == "ok"
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.text == "not ready"


def test_dockerfile_healthchecks_healthz_and_locks_down_data():
    """Old code: the HEALTHCHECK probed /login with no start-period, and /data was chmod 755."""
    text = DOCKERFILE.read_text()
    healthcheck = text[text.index("HEALTHCHECK"):text.index("HEALTHCHECK") + 300]
    assert "http://127.0.0.1:8000/healthz" in healthcheck
    assert "--start-period=30s" in healthcheck
    assert "chown assetreg:assetreg /data" in text  # neutral user name from 2.1.0
    assert "chmod 700 /data" in text


# --------------------------------------------------------------------- item 9: logout audit
def test_logout_records_one_audit_event_for_a_signed_in_user(admin_client, db):
    """Old code: POST /logout wrote no audit event at all."""
    token = csrf_from(admin_client.get("/account").text, "/logout")
    response = admin_client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    events = db.query(AuditEvent).filter_by(action="logout").all()
    assert len(events) == 1
    assert events[0].actor == ADMIN_EMAIL
    assert events[0].entity_type == "user"
    assert events[0].entity_id is not None
    assert events[0].summary == "Signed out"


def test_logout_writes_no_event_for_an_anonymous_or_stale_session(client, db):
    """Old code also wrote nothing here; this guards the new code against over-recording."""
    token = csrf_from(client.get("/login").text, "/login")
    response = client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert db.query(AuditEvent).filter_by(action="logout").count() == 0

    # a session whose user row has since been deleted is stale: still no event
    stale = User(email="gone@example.test", display_name="Gone", role="viewer", is_active=True)
    db.add(stale)
    db.commit()
    sign_in = client.post(f"/test/sign-in/{stale.id}")
    csrf_token = sign_in.json()["csrf"]
    db.delete(stale)
    db.commit()
    response = client.post("/logout", data={"csrf_token": csrf_token})
    assert response.status_code == 303
    assert db.query(AuditEvent).filter_by(action="logout").count() == 0


def test_logout_writes_no_event_after_the_password_changed(app, db):
    """Review fix: a session issued before a password reset is dead, so its sign-out is not audited."""
    user = User(email="reset@example.test", display_name="Reset", role="viewer", is_active=True,
                password_hash=security.hash_password("first password 1234"))
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    csrf_token = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    user.password_hash = security.hash_password("second password 1234")
    db.commit()
    assert c.post("/logout", data={"csrf_token": csrf_token}).status_code == 303
    assert db.query(AuditEvent).filter_by(action="logout").count() == 0


# ------------------------------------------------------- item 10: GET /login stale session
def test_login_page_with_a_deactivated_users_session_renders_the_form(client, db):
    """Old code: any session with a uid redirected 303, so a deactivated user bounced to /."""
    user = User(email="ex@example.test", display_name="Ex", role="viewer", is_active=True)
    db.add(user)
    db.commit()
    client.post(f"/test/sign-in/{user.id}")
    user.is_active = False
    db.commit()
    response = client.get("/login")
    assert response.status_code == 200
    assert csrf_from(response.text, "/login")


def test_login_page_still_redirects_a_valid_session(admin_client):
    """A still-valid session must keep the old 303 behaviour (guards against over-broad change)."""
    assert admin_client.get("/login").status_code == 303
    assert admin_client.get("/login").headers["location"] == "/"


def test_login_page_passes_the_sanitised_next_to_the_form(client):
    """Old code: the raw ?next value was rendered into the form's hidden input verbatim."""
    response = client.get("/login", params={"next": "//evil.example"})
    assert response.status_code == 200
    destination = post_input(response.text, "/login", "next")
    assert destination.get("type") == "hidden" and destination.get("value") == "/"
    assert "//evil.example" not in response.text


# ------------------------------------------------------------------ item 11: read-only API
def _post_scope(app, authorization: str) -> Request:
    """A minimal POST request scope, so api_user can be exercised without routing."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/assets",
            "raw_path": b"/api/v1/assets",
            "query_string": b"",
            "headers": [(b"authorization", authorization.encode())],
            "client": ("198.51.100.1", 5000),
            "server": ("testserver", 80),
            "scheme": "http",
            "http_version": "1.1",
            "app": app,
        }
    )


def test_api_user_rejects_post_with_405_before_touching_any_credential(app, db):
    """Old code: api_user checked credentials for any method; the read-only promise
    rested entirely on routing (and a hand-built Request proved nothing)."""
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    _row, plaintext = issue_token(db, "probe", admin)
    db.commit()

    request = _post_scope(app, f"Bearer {plaintext}")
    request.state.db = db
    with pytest.raises(HTTPException) as exc_info:
        api_user(request)
    assert exc_info.value.status_code == 405
    assert "read-only" in str(exc_info.value.detail)

    # a POST with a bad token is a 405 first: the credential is never looked at
    request = _post_scope(app, "Bearer not-a-real-token")
    request.state.db = db
    with pytest.raises(HTTPException) as exc_info:
        api_user(request)
    assert exc_info.value.status_code == 405


# ---------------------------------------------------- item 12: token last_used is best effort
def test_user_for_token_survives_a_locked_database(app, db, monkeypatch):
    """Old code: a failed last_used_at commit raised and failed the read-only API call."""
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    _row, plaintext = issue_token(db, "probe", admin)
    db.commit()

    def _locked_commit():
        raise OperationalError("UPDATE api_tokens SET last_used_at=...", {}, RuntimeError("database is locked"))

    monkeypatch.setattr(db, "commit", _locked_commit)
    user = user_for_token(db, plaintext)
    assert user is not None
    assert user.id == admin.id


# ------------------------------------------------------------------- item 13: admin hygiene
def test_admin_module_has_no_unused_http_status_alias():
    """Old code: admin.py imported `status as http_status` and never used it."""
    import app.platform.routes.admin as admin_module

    assert not hasattr(admin_module, "http_status")


def test_new_user_rejects_an_email_over_254_characters(admin_client, db):
    """Old code: no length check; SQLite silently stored the over-long email (String(254) is not enforced)."""
    long_email = ("a" * 243) + "@example.test"
    assert len(long_email) == 256
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,  # type: ignore[attr-defined]
            "email": long_email,
            "display_name": "Long Mail",
            "role": "viewer",
            "department": "",
            "password": "another long secret",
            "confirm_password": "another long secret",
        },
    )
    assert response.status_code == 200
    assert "Email must be at most 254 characters." in response.text
    assert db.query(User).filter_by(email=long_email).first() is None


def test_new_user_still_accepts_a_254_character_email(admin_client, db):
    """Guards the boundary: exactly 254 characters must remain valid."""
    email = ("a" * 241) + "@example.test"
    assert len(email) == 254
    response = admin_client.post(
        "/admin/users/new",
        data={
            "csrf_token": admin_client.csrf_token,  # type: ignore[attr-defined]
            "email": email,
            "display_name": "Edge Mail",
            "role": "viewer",
            "department": "",
            "password": "another long secret",
            "confirm_password": "another long secret",
        },
    )
    assert response.status_code == 303
    assert db.query(User).filter_by(email=email).first() is not None
