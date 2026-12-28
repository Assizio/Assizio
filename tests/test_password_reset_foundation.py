"""Self-service password reset (2.19.0): the foundation rules in app/platform/services/password_reset.py and
app/platform/routes/password_reset.py (FINAL).

Pins: the switch and what it needs, the same answer for known and unknown addresses, who may reset (admins only
with an app, and then with its code), links on the stored register address whatever the Host header, one use,
expiry, cancellation by a new request and by any other password change, the hourly limit, the network limit,
the reset never signing in and ending other sessions, the 100-wrong-code lock surviving, notices, the audit and
logs never holding the token, and migration 0021.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.models import AuditEvent, EmailLog, PasswordReset, User, utcnow
from app.platform.services import app_settings, local_mfa, mail, site, sso, totp
from app.platform.services import password_reset as pr
from tests.html_query import one, text
from tests.test_local_mfa_foundation import _csrf, _labelled_input, _post_form

ADMIN = "admin@example.test"
VIEWER_PW = "viewer password 123"
NEW_PW = "a brand new password 77"
_LINK_RE = re.compile(r"https?://[^\s]+/password/reset/([A-Za-z0-9_-]+)")


class Outbox:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []
        self.refuse: set[str] = set()

    def factory(self, config, context):
        outbox = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def ehlo(self):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                import smtplib

                if to_addrs[0] in outbox.refuse:
                    raise smtplib.SMTPRecipientsRefused({to_addrs[0]: (550, b"no")})
                outbox.sent.append((to_addrs[0], str(msg["Subject"]), msg.get_body(("plain",)).get_content()))

        return Conn()

    def links(self, to: str) -> list[str]:
        return [m.group(0) for addr, _s, body in self.sent if addr == to for m in _LINK_RE.finditer(body)]

    def tokens(self, to: str) -> list[str]:
        return [m.group(1) for addr, _s, body in self.sent if addr == to for m in _LINK_RE.finditer(body)]


@pytest.fixture
def outbox(monkeypatch, db, settings):
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    form = {"transport": "smtp", "from_address": "assets@example.org", "smtp_host": "relay.example.org",
            "smtp_security": "none", "smtp_port": "25"}
    assert mail.save(db, settings.encryption_key, form, ADMIN) == []
    db.commit()
    return box


@pytest.fixture
def ready(app, db, outbox):
    """Email set up, the register address set and the feature switched on."""
    assert site.save_register_address(db, "https://assets.example.org", False, ADMIN) == []
    assert pr.save_enabled(db, app, True, ADMIN) == []
    db.commit()
    sso.refresh_policy(app, db)
    return outbox


def _user(db, email="viewer@example.org", role="viewer", password=VIEWER_PW, is_active=True, **kw):
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=is_active,
                password_hash=security.hash_password(password) if password else None, **kw)
    db.add(user)
    db.commit()
    return user


def _enrol(app, db, user) -> bytes:
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, user, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    local_mfa.confirm_enrolment(db, request, user, totp.code_at(secret, totp.step_at(time.time())))
    db.commit()
    return secret


def _assert_reset_code(page: str, token: str) -> None:
    form = _post_form(page, f"/password/reset/{token}")
    field = _labelled_input(form, "code", "text", "Code from your authenticator app")
    assert "required" in field.attrib


def _ask(client: TestClient, email: str, headers: dict | None = None):
    page = client.get("/password/forgot")
    assert page.status_code == 200, page.status_code
    data = {"csrf_token": _csrf(page.text, "/password/forgot"), "email": email}
    return client.post("/password/forgot", data=data, headers=headers or {})


def _use(client: TestClient, token: str, password: str = NEW_PW, confirm: str | None = None, code: str = ""):
    page = client.get(f"/password/reset/{token}")
    data = {"csrf_token": _csrf(page.text, f"/password/reset/{token}"), "password": password,
            "confirm_password": confirm or password, "code": code}
    return client.post(f"/password/reset/{token}", data=data)


def _sign_in(app, email, password):
    c = TestClient(app, follow_redirects=False)
    page = c.get("/login").text
    return c, c.post("/login", data={"csrf_token": _csrf(page, "/login"), "email": email, "password": password})


# ------------------------------------------------------------------ the switch
def test_off_by_default_and_the_pages_do_not_exist(app, db, client):
    assert not pr.setting_on(db) and not sso.current_policy(app).password_reset
    assert client.get("/password/forgot").status_code == 404


def test_it_can_be_switched_on_only_when_it_can_work(app, db, outbox, settings):
    assert "address is not set" in pr.save_enabled(db, app, True, ADMIN)[0]
    assert site.save_register_address(db, "http://assets.example.org", False, ADMIN) == []
    app.state.settings = settings.__class__(**{**settings.__dict__, "session_https_only": True})
    assert "must start with https://" in pr.save_enabled(db, app, True, ADMIN)[0]
    app.state.settings = settings
    assert pr.save_enabled(db, app, True, ADMIN) == []
    db.commit()
    assert pr.enabled(db, app)
    assert db.query(AuditEvent).filter_by(summary="Password reset by email switched on").count() == 1


def test_it_needs_email(app, db):
    assert site.save_register_address(db, "https://assets.example.org", False, ADMIN) == []
    assert "Email sending is not set up" in pr.save_enabled(db, app, True, ADMIN)[0]


def test_saving_other_sign_in_settings_keeps_the_switch(app, db, ready, settings):
    assert sso.save(db, settings.encryption_key, {"_checkboxes": "1", "password_sign_in": "on"}, ADMIN) == []
    db.commit()
    assert sso.load(db).password_reset is True


# ------------------------------------------------------------------ asking for a link
def test_the_same_answer_for_known_and_unknown_addresses(app, db, ready, client):
    _user(db)
    known = _ask(client, "viewer@example.org")
    unknown = _ask(TestClient(app, follow_redirects=False), "nobody@example.org")
    strip = lambda t: re.sub(r'value="[^"]+"', "", t)  # noqa: E731 - the CSRF token differs
    assert known.status_code == unknown.status_code == 200
    assert strip(known.text) == strip(unknown.text) and pr.REQUEST_ANSWER in known.text.replace("&#39;", "'")
    assert known.headers["cache-control"] == "no-store" and known.headers["referrer-policy"] == "no-referrer"
    assert len(ready.tokens("viewer@example.org")) == 1 and ready.sent[0][0] == "viewer@example.org"
    assert not any(addr == "nobody@example.org" for addr, _s, _b in ready.sent)


def test_who_may_reset(app, db, ready):
    viewer = _user(db)
    no_password = _user(db, "nopw@example.org", password=None)
    inactive = _user(db, "gone@example.org", is_active=False)
    admin = db.query(User).filter_by(email=ADMIN).one()
    assert pr.eligible(db, app, viewer)
    assert not pr.eligible(db, app, no_password) and not pr.eligible(db, app, inactive)
    assert not pr.eligible(db, app, admin)  # an admin without an authenticator app
    _enrol(app, db, admin)
    db.refresh(admin)
    assert pr.eligible(db, app, admin)
    app.state.sign_in_policy = sso.SignInPolicy(sso_enabled=True, password_sign_in=False)
    assert not pr.eligible(db, app, viewer)  # password sign-in switched off for them
    for email in ("nopw@example.org", "gone@example.org"):
        assert pr.request(db, app, email) is None


def test_an_admin_without_an_app_gets_nothing(app, db, ready, client):
    _ask(client, ADMIN)
    assert ready.sent == [] and db.query(PasswordReset).count() == 0


def test_the_link_uses_the_register_address_not_the_host_header(app, db, ready, client):
    _user(db)
    _ask(client, "viewer@example.org", headers={"host": "evil.example", "x-forwarded-host": "evil.example"})
    links = ready.links("viewer@example.org")
    assert len(links) == 1 and links[0].startswith("https://assets.example.org/password/reset/")
    assert "evil" not in ready.sent[0][2]


def test_only_the_hash_is_stored_and_the_token_is_logged_nowhere(app, db, ready, client, caplog):
    _user(db)
    with caplog.at_level(logging.INFO):
        _ask(client, "viewer@example.org")
    token = ready.tokens("viewer@example.org")[0]
    row = db.query(PasswordReset).one()
    assert row.token_sha256 == pr.token_hash(token) and token not in row.token_sha256
    assert row.expires_at - row.created_at == timedelta(minutes=30)
    texts = [e.summary + str(e.changes or "") for e in db.query(AuditEvent).all()]
    texts += [r.subject + (r.error or "") for r in db.query(EmailLog).all()]
    assert not any(token in t for t in texts) and token not in caplog.text
    assert db.query(AuditEvent).filter_by(summary="Password reset email sent to viewer@example.org").count() == 1


def test_the_access_log_hides_reset_tokens():
    from app.main import MaskInvitationLinks

    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1", "GET", "/password/reset/abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG", "1.1", 200), None)
    MaskInvitationLinks().filter(record)
    assert record.args[2] == "/password/reset/<hidden>"


def test_at_most_three_emails_an_hour(app, db, ready):
    _user(db)
    now = utcnow()
    for n in range(pr.MAX_PER_HOUR):
        assert pr.request(db, app, "viewer@example.org", now + timedelta(minutes=n)) is not None
    assert pr.request(db, app, "viewer@example.org", now + timedelta(minutes=5)) is None
    assert pr.request(db, app, "viewer@example.org", now + timedelta(minutes=61)) is not None


def test_a_new_request_cancels_the_old_link(app, db, ready):
    _user(db)
    first = pr.request(db, app, "viewer@example.org")
    second = pr.request(db, app, "viewer@example.org")
    assert pr.find(db, app, first[1]) is None and pr.find(db, app, second[1]) is not None


def test_requests_never_change_the_account(app, db, ready):
    viewer = _user(db)
    before = (viewer.password_hash, viewer.failed_logins, viewer.locked_until, viewer.mfa_failures)
    for _ in range(3):
        pr.request(db, app, "viewer@example.org")
    db.refresh(viewer)
    assert (viewer.password_hash, viewer.failed_logins, viewer.locked_until, viewer.mfa_failures) == before


def test_the_network_limit_on_requests_and_links(app, db, ready, client):
    app.state.reset_throttle = security.LoginThrottle(max_failures=2)
    _ask(client, "a@example.org")
    _ask(client, "b@example.org")
    page = client.get("/password/forgot")
    data = {"csrf_token": _csrf(page.text, "/password/forgot"), "email": "c@example.org"}
    assert client.post("/password/forgot", data=data).status_code == 429
    assert client.get("/password/reset/" + "x" * 43).status_code == 429


def test_a_failed_send_cancels_the_link(app, db, ready, client):
    _user(db)
    ready.refuse = {"viewer@example.org"}
    _ask(client, "viewer@example.org")
    assert db.query(PasswordReset).one().cancelled_at is not None


# ------------------------------------------------------------------ using a link
def test_a_reset_sets_the_password_and_never_signs_in(app, db, ready, client):
    viewer = _user(db)
    old_session, r = _sign_in(app, viewer.email, VIEWER_PW)
    assert old_session.get("/assets").status_code == 200
    _ask(client, viewer.email)
    token = ready.tokens(viewer.email)[0]
    page = client.get(f"/password/reset/{token}")
    assert page.status_code == 200 and viewer.email in page.text
    assert page.headers["referrer-policy"] == "no-referrer" and page.headers["cache-control"] == "no-store"
    done = _use(client, token)
    assert done.status_code == 303 and done.headers["location"] == "/login"
    assert client.get("/assets").status_code == 303  # not signed in by the link
    assert old_session.get("/assets").status_code == 303  # the other session ended (the stamp)
    _c, r = _sign_in(app, viewer.email, NEW_PW)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert any(s == "Your Assizio password was changed" or "password was changed" in b
               for addr, s, b in ready.sent if addr == viewer.email)
    assert db.query(AuditEvent).filter_by(summary=f"{viewer.email} reset their password by email").count() == 1


def test_a_link_works_once(app, db, ready, client):
    viewer = _user(db)
    _ask(client, viewer.email)
    token = ready.tokens(viewer.email)[0]
    assert _use(client, token).status_code == 303
    again = TestClient(app, follow_redirects=False).get(f"/password/reset/{token}")
    assert again.status_code == 404 and pr.INVALID in again.text


def test_an_expired_link_is_refused(app, db, ready):
    _user(db)
    _uid, token = pr.request(db, app, "viewer@example.org")
    assert pr.find(db, app, token, utcnow() + timedelta(minutes=31)) is None
    assert pr.find(db, app, token, utcnow() + timedelta(minutes=29)) is not None


def test_every_refusal_gets_the_same_message(app, db, ready, client):
    viewer = _user(db)
    _uid, token = pr.request(db, app, viewer.email)
    for bad in ("short", "x" * 43, "<script>" + "a" * 40, token[:-1] + ("A" if token[-1] != "A" else "B")):
        page = client.get(f"/password/reset/{bad}")
        assert page.status_code == 404 and pr.INVALID in page.text and "viewer@example.org" not in page.text
    viewer.is_active = False
    db.commit()
    assert pr.find(db, app, token) is None


def test_other_password_changes_cancel_open_links(app, db, ready, admin_client):
    viewer = _user(db)
    _uid, token = pr.request(db, app, viewer.email)
    r = admin_client.post(f"/admin/users/{viewer.id}/password", data={
        "csrf_token": admin_client.csrf_token, "new_password": "set by admin 1234", "confirm_password": "set by admin 1234"})
    assert r.status_code == 303
    assert pr.find(db, app, token) is None
    _uid, token = pr.request(db, app, viewer.email)
    own = TestClient(app, follow_redirects=False)
    csrf = own.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    own.post("/account/password", data={"csrf_token": csrf, "current_password": "set by admin 1234",
                                        "new_password": "my own choice 4321", "confirm_password": "my own choice 4321"})
    db.expire_all()
    assert pr.find(db, app, token) is None


def test_a_bad_new_password_keeps_the_link(app, db, ready, client):
    viewer = _user(db)
    _ask(client, viewer.email)
    token = ready.tokens(viewer.email)[0]
    refused = _use(client, token, password="short")
    assert refused.status_code == 200 and pr.find(db, app, token) is not None
    mismatch = _use(client, token, password=NEW_PW, confirm=NEW_PW + "x")
    assert "do not match" in mismatch.text and pr.find(db, app, token) is not None
    assert db.query(AuditEvent).filter_by(action="password_reset_failed").count() == 2


def test_an_admin_reset_asks_for_the_app_code(app, db, ready, client, monkeypatch):
    admin = db.query(User).filter_by(email=ADMIN).one()
    secret = _enrol(app, db, admin)
    _ask(client, ADMIN)
    token = ready.tokens(ADMIN)[0]
    page = client.get(f"/password/reset/{token}")
    _assert_reset_code(page.text, token)
    wrong = _use(client, token, code="000000x")
    assert wrong.status_code == 200 and pr.find(db, app, token) is not None
    db.expire_all()
    assert db.get(User, admin.id).mfa_failures == 1  # wrong codes count, as at sign-in
    later = time.time() + totp.STEP_SECONDS
    monkeypatch.setattr(local_mfa.time, "time", lambda: later)
    done = _use(client, token, code=totp.code_at(secret, totp.step_at(later)))
    assert done.status_code == 303
    db.expire_all()
    assert security.verify_password(NEW_PW, db.get(User, admin.id).password_hash)


def test_a_viewer_with_an_app_is_asked_too_and_a_recovery_code_works(app, db, ready, client):
    viewer = _user(db)
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, viewer, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    codes = local_mfa.confirm_enrolment(db, request, viewer, totp.code_at(secret, totp.step_at(time.time())))
    db.commit()
    _ask(client, viewer.email)
    token = ready.tokens(viewer.email)[0]
    assert _use(client, token, code="").status_code == 200
    assert _use(client, token, code=codes[0]).status_code == 303


def test_the_reset_clears_the_password_lock_but_not_the_wrong_code_lock(app, db, ready, client, monkeypatch):
    admin = db.query(User).filter_by(email=ADMIN).one()
    secret = _enrol(app, db, admin)
    admin.failed_logins = 3
    db.commit()
    _ask(client, ADMIN)
    token = ready.tokens(ADMIN)[0]
    later = time.time() + totp.STEP_SECONDS
    monkeypatch.setattr(local_mfa.time, "time", lambda: later)
    admin = db.get(User, admin.id)
    admin.mfa_failures = 7
    db.commit()
    assert _use(client, token, code=totp.code_at(secret, totp.step_at(later))).status_code == 303
    db.expire_all()
    admin = db.get(User, admin.id)
    assert admin.failed_logins == 0 and admin.locked_until is None
    assert admin.mfa_failures == 0  # a right code resets it, as at sign-in
    admin.mfa_failures = local_mfa.MAX_FAILURES
    db.commit()
    _uid, token = pr.request(db, app, ADMIN, utcnow() + timedelta(hours=2))
    blocked = _use(client, token, code=totp.code_at(secret, totp.step_at(later)))
    assert blocked.status_code == 200 and local_mfa.LOCKED.replace("'", "&#39;") in blocked.text
    links = document_fromstring(blocked.text).xpath("//*[@role='alert']//a[@href='#code']")
    assert text(one(links, "code error link")) == local_mfa.LOCKED
    db.expire_all()
    assert db.get(User, admin.id).mfa_failures == local_mfa.MAX_FAILURES  # only an admin's Unlock clears it


def test_two_submits_of_one_link_change_the_password_once(app, db, ready, monkeypatch):
    viewer = _user(db)
    _uid, token = pr.request(db, app, viewer.email)
    real_find = pr.find
    found = real_find(db, app, token)
    pr.complete(db, app, token, NEW_PW, NEW_PW, "")
    # A second request that found the link before the first one used it: only the conditional UPDATE stops it.
    monkeypatch.setattr(pr, "find", lambda *a, **k: found)
    with pytest.raises(pr.ResetError):
        pr.complete(db, app, token, "another password 999", "another password 999", "")
    db.expire_all()
    assert security.verify_password(NEW_PW, db.get(User, viewer.id).password_hash)


def test_the_two_emails_are_built_in_templates():
    assert mail.TEMPLATES["password_reset"].placeholders == ("name", "reset_link", "expires")
    assert mail.TEMPLATES["password_changed"].placeholders == ("name", "when")
    for key in ("password_reset", "password_changed"):
        assert set(mail.allowed_placeholders(mail.TEMPLATES[key])) <= set(mail.PLACEHOLDER_HELP)


def test_the_switch_route_is_admin_only(app, db, ready, client, admin_client):
    viewer = _user(db)
    c = TestClient(app, follow_redirects=False)
    csrf = c.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    assert c.post("/admin/sign-in/password-reset", data={"csrf_token": csrf}).status_code == 403
    r = admin_client.post("/admin/sign-in/password-reset", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303 and not sso.current_policy(app).password_reset
    r = admin_client.post("/admin/sign-in/password-reset", data={"csrf_token": admin_client.csrf_token,
                                                                 "password_reset": "on"})
    assert r.status_code == 303 and sso.current_policy(app).password_reset


def test_the_forms_need_the_csrf_token(app, db, ready, client):
    client.get("/password/forgot")
    assert client.post("/password/forgot", data={"email": "viewer@example.org"}).status_code == 403


def test_a_reset_clears_the_password_lock(app, db, ready, client):
    viewer = _user(db, failed_logins=5, locked_until=utcnow() + timedelta(minutes=10))
    _uid, token = pr.request(db, app, viewer.email)
    assert _use(client, token).status_code == 303
    db.expire_all()
    viewer = db.get(User, viewer.id)
    assert viewer.failed_logins == 0 and viewer.locked_until is None
    _c, r = _sign_in(app, viewer.email, NEW_PW)
    assert r.headers["location"] == "/"


@pytest.mark.parametrize("bad", ["\u00e9" * 43, "a" * 2000, "a" * 39])
def test_odd_tokens_are_refused_without_an_error(app, db, ready, client, bad):
    from urllib.parse import quote

    page = client.get("/password/reset/" + quote(bad))
    assert page.status_code == 404 and pr.INVALID in page.text
    assert pr.find(db, app, bad) is None
