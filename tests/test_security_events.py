"""Security events (3.7.0, issue #492 "Record structured security events for bearer-token failures, lockouts, Exchange
claims, and throttled MCP calls"): the shared helper, the four bearer guards, lockouts, the Exchange key claim, the
throttled MCP call, the sign-in actor, and the rule that no secret reaches a log line or an audit row.

Core's tests. Those that need ee/ are in ee/tests/test_security_events.py.
"""

from __future__ import annotations

import json
import logging

import pytest

from app import security
from app.logging_setup import JsonFormatter
from app.models import AuditEvent, SignInAccount, User, issue_token
from app.platform.services import security_events
from tests.helpers_collector_foundation import _bearer  # noqa: F401
from tests.test_auth_dashboard import csrf_from  # noqa: F401
from tests.test_support_access import _operator, on  # noqa: F401


ADMIN_EMAIL = "admin@example.test"


LOGGER = "assizio.security"


def _events(caplog, event=None):
    out = [r for r in caplog.records if r.name == LOGGER]
    return [r for r in out if event is None or r.event == event]


def _audit(db, action):
    db.rollback()
    return db.query(AuditEvent).filter_by(action=action).order_by(AuditEvent.id).all()


def _everything(db, caplog) -> str:
    """All text a secret could have leaked into: every record (message, fields, the JSON line) and every audit row."""
    formatter = JsonFormatter("org")
    parts = [formatter.format(r) for r in caplog.records if r.name == LOGGER]
    parts += [json.dumps(vars(r), default=str) for r in caplog.records if r.name == LOGGER]
    db.rollback()
    parts += [f"{e.actor}|{e.action}|{e.entity_type}|{e.summary}|{e.changes}" for e in db.query(AuditEvent).all()]
    return "\n".join(parts)


@pytest.fixture(autouse=True)
def _capture(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)


def _admin(db) -> User:
    return db.query(User).filter_by(email=ADMIN_EMAIL).one()


# ------------------------------------------------------------------ the helper
def test_record_logs_a_line_and_audits_only_a_known_object(db, caplog):
    assert security_events.record(db, "x_event", family="api", reason="because") is None
    row = security_events.record(db, "x_event", family="api", reason="because", entity_type="user", entity_id=1)
    assert row is not None and row.entity_type == "user" and row.entity_id == 1
    lines = _events(caplog, "x_event")
    assert len(lines) == 2 and lines[1].subject == "user 1" and lines[0].family == "api"
    assert db.query(AuditEvent).filter_by(action="x_event").count() == 1


def test_the_json_line_carries_the_event_fields(db, caplog):
    security_events.record(None, "x_event", family="mcp", reason="r")
    line = json.loads(JsonFormatter("org").format(_events(caplog)[0]))
    assert line["event"] == "x_event" and line["family"] == "mcp" and line["reason"] == "r"
    assert line["level"] == "warning"


def test_a_security_event_never_carries_the_visitors_address(client, db, caplog):
    """docs/HOSTING-READINESS-SPEC.md call 21: no visitor address reaches a log line, security events included."""
    assert client.get("/api/v1/assets", headers=_bearer("asz_" + "q" * 40)).status_code == 401
    (record,) = _events(caplog, "bearer_refused")
    line = json.loads(JsonFormatter("org").format(record))
    assert "client" not in line and "testclient" not in json.dumps(line)
    assert not any(isinstance(value, str) and value == "testclient" for value in vars(record).values())


# ------------------------------------------------------------------ the API guards
def test_an_unknown_api_token_is_a_log_line_without_an_audit_row(client, db, caplog):
    secret = "asz_" + "q" * 40
    assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 401
    (line,) = _events(caplog, "bearer_refused")
    assert line.family == "api" and not hasattr(line, "client") and not hasattr(line, "subject")
    assert _audit(db, "bearer_refused") == []
    assert secret not in _everything(db, caplog) and "q" * 12 not in _everything(db, caplog)


def test_a_revoked_api_token_is_audited_once_and_never_shown(client, db, caplog):
    row, secret = issue_token(db, "Reporting", _admin(db))
    row.is_active = False
    db.commit()
    for _ in range(3):
        assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 401
    assert len(_events(caplog, "bearer_refused")) == 3  # every attempt is a log line
    (event,) = _audit(db, "bearer_refused")  # one audit row per quarter of an hour
    assert (event.entity_type, event.entity_id) == ("api_token", row.id)
    assert secret not in _everything(db, caplog) and secret[-10:] not in _everything(db, caplog)


def test_a_token_without_the_read_permission_is_audited(client, db, caplog):
    row, secret = issue_token(db, "Writer", _admin(db), scopes=["assets:create"])
    db.commit()
    assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 403
    (event,) = _audit(db, "bearer_refused")
    assert event.entity_id == row.id and "read" in event.summary
    assert secret not in _everything(db, caplog)


def test_the_write_guard_records_a_bad_token_and_a_missing_permission(client, db, caplog):
    unknown = "asz_" + "z" * 40
    assert client.post("/api/v1/assets", json={}, headers=_bearer(unknown)).status_code == 401
    assert client.post("/api/v1/assets", json={}).status_code == 401
    row, secret = issue_token(db, "Reader", _admin(db), scopes=["read"])
    db.commit()
    assert client.post("/api/v1/assets", json={}, headers=_bearer(secret)).status_code == 403
    assert len(_events(caplog, "bearer_refused")) == 3
    (event,) = _audit(db, "bearer_refused")
    assert event.entity_id == row.id
    assert unknown not in _everything(db, caplog) and secret not in _everything(db, caplog)


# ------------------------------------------------------------------ lockouts
def _fail(client, email=ADMIN_EMAIL, password="wrong password 1"):
    token = csrf_from(client.get("/login").text, "/login")
    return client.post("/login", data={"email": email, "password": password, "csrf_token": token})


def test_the_fifth_wrong_password_records_the_lockout_once(client, db, caplog):
    for _ in range(4):
        _fail(client)
    assert _events(caplog, "account_locked") == [] and _audit(db, "account_locked") == []
    _fail(client)
    (line,) = _events(caplog, "account_locked")
    assert line.family == "sign-in" and line.subject.startswith("user ")
    (event,) = _audit(db, "account_locked")
    assert event.entity_type == "user" and event.entity_id == _admin(db).id and event.actor == "system"
    _fail(client)  # locked: nothing more to record
    assert len(_audit(db, "account_locked")) == 1
    assert "wrong password 1" not in _everything(db, caplog)


def test_wrong_codes_that_lock_the_account_are_recorded(app, db, caplog):
    from app.platform.services import local_mfa

    admin = _admin(db)
    for _ in range(security.LOCKOUT_THRESHOLD):
        local_mfa._count_failure(db, admin.id)
    assert len(_audit(db, "account_locked")) == 1
    assert db.query(SignInAccount.locked_until).filter_by(person_id=admin.id).scalar() is not None


def test_the_support_operator_lockout_is_recorded_at_the_threshold(on, db, caplog):
    from app.platform.services import support_access as sa

    op, secret = _operator(db, on)
    for _ in range(sa.LOCKOUT_THRESHOLD - 1):
        assert sa.authenticate(db, on.state.settings, op.email, "wrong password 1234", "000000") is None
    assert _events(caplog, "account_locked") == [] and _audit(db, "account_locked") == []
    assert sa.authenticate(db, on.state.settings, op.email, "wrong password 1234", "000000") is None
    (line,) = _events(caplog, "account_locked")
    assert line.family == "sign-in" and line.subject == f"support_operator {op.id}"
    (event,) = _audit(db, "account_locked")
    assert (event.entity_type, event.entity_id) == ("support_operator", op.id)
    assert "wrong password 1234" not in _everything(db, caplog)


# ------------------------------------------------------------------ the sign-in
def test_the_throttled_sign_in_is_a_log_line_never_an_audit_row(app, client, db, caplog):
    from app.security import LoginThrottle

    app.state.login_throttle = LoginThrottle(max_failures=2)
    for _ in range(2):
        _fail(client, email="nobody@example.test")
    before = db.query(AuditEvent).count()
    assert _fail(client, email="nobody@example.test").status_code == 429
    assert _fail(client, email="nobody@example.test").status_code == 429
    db.rollback()
    assert db.query(AuditEvent).count() == before
    assert len(_events(caplog, "signin_throttled")) == 2


def test_only_an_address_shaped_value_becomes_the_audit_actor(client, db):
    existing = User(email="known@example.test", display_name="Known User", role="viewer", is_active=True)
    db.add(existing)
    db.commit()
    _fail(client, email="Known@Example.test")
    _fail(client, email="Ghost@Example.test")
    email_shaped_pw = "MyP@ssw0rd.Secret"
    _fail(client, email=email_shaped_pw)
    pasted = "correct horse battery staple"
    _fail(client, email=pasted)
    _fail(client, email="a" * 300 + "@example.test")
    db.rollback()
    actors = [e.actor for e in db.query(AuditEvent).filter_by(action="login_failed").order_by(AuditEvent.id)]
    assert actors == ["known@example.test", "unknown sign-in", "unknown sign-in", "unknown sign-in", "unknown sign-in"]
    all_audit = "".join(f"{e.actor}{e.summary}" for e in db.query(AuditEvent).all())
    assert pasted not in all_audit
    assert email_shaped_pw.lower() not in all_audit
    assert "ghost@example.test" not in all_audit


@pytest.mark.parametrize("typed,expected", [
    ("user@example.test", "user@example.test"), ("  User@Example.TEST ", "user@example.test"),
    ("no at sign", "unknown sign-in"), ("two words@example.test", "unknown sign-in"), ("", "unknown sign-in"),
    ("p@ssw0rd", "unknown sign-in")])
def test_typed_actor(typed, expected):
    assert security_events.typed_actor(typed) == expected


def test_typed_actor_with_db_only_logs_existing_users(db):
    db.add(User(email="real@example.test", display_name="Real", role="viewer", is_active=True))
    db.commit()
    assert security_events.typed_actor("Real@Example.Test", db) == "real@example.test"
    assert security_events.typed_actor("ghost@example.test", db) == "unknown sign-in"
    assert security_events.typed_actor("p@ssw0rd.com", db) == "unknown sign-in"
