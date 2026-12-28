"""Multi-factor authentication for local accounts (2.18.0): the foundation rules in app/platform/services/totp.py,
app/platform/services/local_mfa.py, app/security.py and app/platform/routes/mfa.py (FINAL).

Pins: the RFC 6238 vectors, the window (now and one step back only), a code working once even when two
requests race, recovery codes working once, the half-signed-in session reaching nothing, the 5-minute limit,
the requirement (admins by default, break-glass included, everyone, off), the stamp covering the app, wrong
codes counting towards both locks, Unlock, the secret never shown again and never stored before confirmation,
removal rules, notices, the CLI and migration 0020.
"""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app import cli, security
from app.models import AuditEvent, EmailLog, User, UserRecoveryCode
from app.platform.services import app_settings, local_mfa, mail, sso, totp
from tests.html_query import one, text

ADMIN = "admin@example.test"
PASSWORD = "correct horse battery staple"
RFC_SECRET = b"12345678901234567890"
_KEY_RE = re.compile(r"((?:[A-Z2-7]{4} ){7}[A-Z2-7]{4})")


# ------------------------------------------------------------------ helpers
class Outbox:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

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
                outbox.sent.append((to_addrs[0], str(msg["Subject"]), msg.get_body(("plain",)).get_content()))

        return Conn()


@pytest.fixture
def outbox(monkeypatch, db, settings):
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    form = {"transport": "smtp", "from_address": "assets@example.org", "smtp_host": "relay.example.org",
            "smtp_security": "none", "smtp_port": "25"}
    assert mail.save(db, settings.encryption_key, form, ADMIN) == []
    db.commit()
    return box


def _set_mode(app, db, mode):
    raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
    app_settings.set(db, sso.SETTINGS_KEY, {**sso.DEFAULTS, **raw, "local_mfa": mode}, "tests")
    db.commit()
    sso.refresh_policy(app, db)


def _user(db, email="viewer@example.org", role="viewer", password="viewer password 123", **kw):
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True,
                password_hash=security.hash_password(password), **kw)
    db.add(user)
    db.commit()
    return user


def _admin(db):
    return db.query(User).filter_by(email=ADMIN).one()


def _enrol(app, db, user) -> tuple[bytes, list[str]]:
    """Set up an app through the service; returns (secret, recovery codes)."""
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, user, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    codes = local_mfa.confirm_enrolment(db, request, user, totp.code_at(secret, totp.step_at(time.time())))
    db.commit()
    return secret, codes


def _now_code(secret: bytes, offset_steps: int = 0) -> str:
    return totp.code_at(secret, totp.step_at(time.time()) + offset_steps)


def _password_sign_in(client: TestClient, email: str, password: str, next_url: str = "/"):
    page = client.get("/login").text
    token = _csrf(page, "/login")
    return client.post("/login", data={"csrf_token": token, "email": email, "password": password, "next": next_url})


def _post_forms(page: str) -> list[HtmlElement]:
    return [form for form in document_fromstring(page).iter("form") if form.get("method", "").lower() == "post"]


def _post_form(page: str, action: str) -> HtmlElement:
    return one([form for form in _post_forms(page) if form.get("action") == action], "matching POST form")


def _form_token(form: HtmlElement) -> str:
    field = one(form.xpath(".//input[@name='csrf_token']"), "CSRF token")
    assert field.get("type") == "hidden" and "disabled" not in field.attrib
    assert "form" not in field.attrib or field.get("form") == form.get("id")
    value = field.get("value")
    assert value, "Empty CSRF token"
    return value


def _csrf(page: str, action: str = "/login/code") -> str:
    return _form_token(_post_form(page, action))


def _labelled_input(form: HtmlElement, name: str, kind: str, label: str) -> HtmlElement:
    field = one(form.xpath(".//input[@name=$name]", name=name), name)
    assert field.get("type") == kind and "disabled" not in field.attrib, name
    assert "form" not in field.attrib or field.get("form") == form.get("id"), name
    assert field.get("id") and form.xpath("//*[@id=$id]", id=field.get("id")) == [field], name
    assert text(one(form.xpath(".//label[@for=$id]", id=field.get("id")), name)) == label
    return field


def _assert_qr(page: str) -> None:
    image = one(document_fromstring(page).xpath("//img[@alt='QR code for your authenticator app']"), "QR image")
    assert image.get("src", "").startswith("data:image/svg+xml")


# ------------------------------------------------------------------ TOTP
@pytest.mark.parametrize("unix_time, expected", [
    (59, "287082"), (1111111109, "081804"), (1111111111, "050471"), (1234567890, "005924"),
    (2000000000, "279037"), (20000000000, "353130"),
])
def test_rfc_6238_sha1_vectors(unix_time, expected):
    # RFC 6238 appendix B, SHA1 rows: the 8-digit values cut to their last 6 digits.
    assert totp.code_at(RFC_SECRET, totp.step_at(unix_time)) == expected


def test_verify_accepts_now_and_one_step_back_only():
    now = 1_700_000_000.0
    step = totp.step_at(now)
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step), now, None) == step
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step - 1), now, None) == step - 1
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step - 2), now, None) is None
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step + 1), now, None) is None
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step), now, step) is None  # used already
    assert totp.verify(RFC_SECRET, totp.code_at(RFC_SECRET, step - 1), now, step - 1) is None
    assert totp.verify(RFC_SECRET, "12345", now, None) is None and totp.verify(RFC_SECRET, "١٢٣٤٥٦", now, None) is None


def test_secret_uri_and_qr():
    secret = totp.new_secret()
    assert len(secret) == totp.SECRET_BYTES == 20
    assert totp.from_base32(totp.to_base32(secret)) == secret
    uri = totp.provisioning_uri("Assizio", "ann@example.org", secret)
    assert uri == f"otpauth://totp/Assizio:ann@example.org?secret={totp.to_base32(secret)}&issuer=Assizio"
    assert totp.provisioning_uri("My: Register", "a b@example.org", secret).startswith(
        "otpauth://totp/My%20Register:a%20b@example.org?secret=")
    qr = totp.qr_data_uri(uri)
    assert qr.startswith("data:image/svg+xml")
    assert "fill%3D%27%23fff%27" in qr or "fill='#fff'" in qr  # a white background, readable on the dark theme
    with pytest.raises(ValueError):
        totp.from_base32("not base32!")


# ------------------------------------------------------------------ who must use it
def test_requirement_modes(app, db):
    admin, viewer = _admin(db), _user(db)
    breakglass = _user(db, "bg@example.org", role="admin", is_break_glass=True)
    policy = sso.current_policy(app)
    assert policy.local_mfa == local_mfa.DEFAULT_MODE == "admins"
    assert local_mfa.required_for(policy, admin) and local_mfa.required_for(policy, breakglass)
    assert not local_mfa.required_for(policy, viewer)
    assert local_mfa.required_for(sso.SignInPolicy(local_mfa="everyone"), viewer)
    assert not local_mfa.required_for(sso.SignInPolicy(local_mfa="off"), admin)


def test_save_mode_refuses_locking_yourself_out(app, db):
    admin = _admin(db)
    _set_mode(app, db, "off")
    assert "Set up your own authenticator app" in local_mfa.save_mode(db, app, "admins", admin)[0]
    assert local_mfa.save_mode(db, app, "nonsense", admin)
    _enrol(app, db, admin)
    assert local_mfa.save_mode(db, app, "everyone", admin) == []
    db.commit()
    assert sso.load(db).local_mfa == "everyone"
    assert db.query(AuditEvent).filter(AuditEvent.summary.like("Authenticator app for password sign-in%")).count() == 1


def test_save_mode_needs_the_encryption_key(app, db):
    admin = _admin(db)
    app.state.settings = app.state.settings.__class__(**{**app.state.settings.__dict__, "encryption_key": ""})
    assert local_mfa.save_mode(db, app, "everyone", admin) == [local_mfa.NO_KEY]
    assert not local_mfa.enforced_for(app, admin)  # never enforced without a key, so nobody is locked out


def test_saving_microsoft_settings_keeps_the_mode(app, db, settings):
    _set_mode(app, db, "everyone")
    assert sso.save(db, settings.encryption_key, {"_checkboxes": "1", "password_sign_in": "on"}, ADMIN) == []
    db.commit()
    assert sso.load(db).local_mfa == "everyone"


# ------------------------------------------------------------------ enrolment
def test_nothing_is_stored_before_the_code_is_right(app, db):
    user = _user(db)
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, user, "Assizio")
    db.commit()  # whatever the request would save
    db.refresh(user)
    assert user.mfa_secret is None and user.mfa_enabled_at is None and user.mfa_counter == 0
    assert shown.secret_text.replace(" ", "") not in str(request.session)  # encrypted in the session
    with pytest.raises(local_mfa.MfaError):
        local_mfa.confirm_enrolment(db, request, user, "000000" if _now_code(totp.from_base32(
            shown.secret_text.replace(" ", ""))) != "000000" else "111111")
    db.refresh(user)
    assert user.mfa_secret is None and db.query(UserRecoveryCode).count() == 0
    again = local_mfa.begin_enrolment(request, user, "Assizio")
    assert again.secret_text == shown.secret_text  # the same pending secret while it is fresh


def test_the_pending_secret_expires(app, db, monkeypatch):
    user = _user(db)
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, user, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    monkeypatch.setattr(local_mfa, "ENROL_SECONDS", -1)
    with pytest.raises(local_mfa.MfaError, match="took too long"):
        local_mfa.confirm_enrolment(db, request, user, _now_code(secret))
    other = SimpleNamespace(app=app, session=dict(request.session))
    assert local_mfa.enrolment_secret(other, _user(db, "x@example.org")) is None


def test_confirming_stores_the_secret_encrypted_and_makes_codes(app, db):
    user = _user(db)
    secret, codes = _enrol(app, db, user)
    db.refresh(user)
    assert local_mfa.has_app(user) and user.mfa_counter == 1 and user.mfa_last_step is not None
    assert totp.to_base32(secret) not in user.mfa_secret
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(re.fullmatch(r"[A-Z2-7]{4}-[A-Z2-7]{5}-[A-Z2-7]{5}", c) for c in codes)
    rows = db.query(UserRecoveryCode).filter_by(user_id=user.id).all()
    assert len(rows) == 10 and all(r.code_hash.startswith("scrypt$") for r in rows)
    assert not any(c.replace("-", "")[4:] in r.code_hash for c in codes for r in rows)
    assert db.query(AuditEvent).filter_by(action="mfa_setup", entity_id=user.id).count() == 1


# ------------------------------------------------------------------ checking
def test_a_code_works_once(app, db):
    user = _user(db)
    secret, _ = _enrol(app, db, user)
    db.refresh(user)
    # Times come from the step the enrolment used, never the wall clock: a step boundary passing between the
    # enrolment and the check made this test fail once under load.
    used = user.mfa_last_step
    same = used * totp.STEP_SECONDS + 1
    first = local_mfa.check(db, app, user, totp.code_at(secret, used), now=same)
    # The enrolment used that step already, so the same step is refused; the next one is not.
    assert not first.ok
    later = (used + 1) * totp.STEP_SECONDS + 1
    assert local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later).ok
    assert not local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later).ok


def test_two_requests_with_the_same_code_cannot_both_pass(app, db, monkeypatch):
    user = _user(db)
    secret, _ = _enrol(app, db, user)
    later = time.time() + totp.STEP_SECONDS
    code = totp.code_at(secret, totp.step_at(later))
    assert local_mfa.check(db, app, user, code, now=later).ok
    # A second request that read the account before the first one wrote it: its window check passes, so only
    # the conditional UPDATE stands between it and a second sign-in with the same code.
    real_verify = totp.verify
    monkeypatch.setattr(local_mfa.totp, "verify", lambda s, c, n, last: real_verify(s, c, n, None))
    assert not local_mfa.check(db, app, user, code, now=later).ok


def test_recovery_codes_work_once(app, db):
    user = _user(db)
    _secret, codes = _enrol(app, db, user)
    result = local_mfa.check(db, app, user, codes[0].lower().replace("-", " "))
    assert result.ok and result.method == "recovery"
    assert not local_mfa.check(db, app, user, codes[0]).ok
    assert local_mfa.remaining_codes(db, user) == 9
    assert not local_mfa.check(db, app, user, codes[1][:4] + "-AAAAA-AAAAA").ok  # right index, wrong secret


def test_wrong_codes_count_towards_both_locks_and_unlock_clears_them(app, db, admin_client):
    user = _user(db)
    secret, _ = _enrol(app, db, user)
    for _ in range(security.LOCKOUT_THRESHOLD):
        assert not local_mfa.check(db, app, user, "000000" if _now_code(secret) != "000000" else "111111").ok
    db.refresh(user)
    assert user.locked_until is not None and user.mfa_failures == security.LOCKOUT_THRESHOLD
    later = time.time() + totp.STEP_SECONDS
    assert not local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later).ok  # locked
    user.locked_until = None
    user.mfa_failures = local_mfa.MAX_FAILURES
    db.commit()
    result = local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later)
    assert not result.ok and result.message == local_mfa.LOCKED
    response = admin_client.post(f"/admin/users/{user.id}/unlock", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(User, user.id).mfa_failures == 0
    assert local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later).ok


def test_a_right_code_resets_the_count_but_a_password_reset_does_not(app, db, admin_client):
    user = _user(db)
    secret, _ = _enrol(app, db, user)
    user.mfa_failures = 7
    db.commit()
    later = time.time() + totp.STEP_SECONDS
    assert local_mfa.check(db, app, user, totp.code_at(secret, totp.step_at(later)), now=later).ok
    db.refresh(user)
    assert user.mfa_failures == 0
    user.mfa_failures = local_mfa.MAX_FAILURES
    db.commit()
    response = admin_client.post(f"/admin/users/{user.id}/password", data={
        "csrf_token": admin_client.csrf_token, "new_password": "a new password 456", "confirm_password": "a new password 456"})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(User, user.id).mfa_failures == local_mfa.MAX_FAILURES


# ------------------------------------------------------------------ the stamp and sessions
def test_the_stamp_covers_the_app(app, db):
    key = app.state.settings.secret_key
    user = _user(db)
    before = security.credential_stamp(user, key)
    _enrol(app, db, user)
    db.refresh(user)
    enrolled = security.credential_stamp(user, key)
    assert enrolled != before
    local_mfa.remove(db, user, ADMIN, "test")
    db.commit()
    db.refresh(user)
    removed = security.credential_stamp(user, key)
    assert removed not in (before, enrolled)  # removing never brings back a session from before the set-up


def test_an_account_that_never_had_an_app_keeps_its_stamp(app, db):
    user = _user(db)
    assert user.mfa_counter == 0
    import hashlib
    import hmac as _hmac

    derived_key = security._credential_stamp_key(app.state.settings.secret_key)
    expected = _hmac.new(derived_key, user.password_hash.encode(), hashlib.sha256).hexdigest()[:32]
    assert security.credential_stamp(user, app.state.settings.secret_key) == expected


def test_password_sessions_without_the_code_step_end_when_it_is_required(app, db, client):
    admin = _admin(db)
    assert client.post(f"/test/sign-in/{admin.id}", params={"mfa": "false"}).status_code == 200
    assert client.get("/assets").status_code == 303  # the default requires it for admins
    viewer = _user(db)
    other = TestClient(app, follow_redirects=False)
    assert other.post(f"/test/sign-in/{viewer.id}", params={"mfa": "false"}).status_code == 200
    assert other.get("/assets").status_code == 200
    _set_mode(app, db, "everyone")
    assert other.get("/assets").status_code == 303
    _set_mode(app, db, "off")
    third = TestClient(app, follow_redirects=False)
    third.post(f"/test/sign-in/{admin.id}", params={"mfa": "false"})
    assert third.get("/assets").status_code == 200


def test_microsoft_sessions_are_not_affected(app, db):
    admin = _admin(db)
    admin.entra_tenant_id = "11111111-2222-3333-4444-555555555555"  # 3.7.0 (#493): a Microsoft session needs a listed tenant
    app.state.sign_in_policy = sso.SignInPolicy(sso_enabled=True, local_mfa="everyone",
                                                tenants=("11111111-2222-3333-4444-555555555555",))
    entra = SimpleNamespace(app=app, session={"uid": admin.id, "via": "entra"}, state=SimpleNamespace(db=db))
    assert security.session_allowed(entra, admin)
    password = SimpleNamespace(app=app, session={"uid": admin.id, "via": "password"}, state=SimpleNamespace(db=db))
    assert not security.session_allowed(password, admin)


def test_a_user_with_an_app_needs_the_mark_even_when_not_required(app, db, client):
    _set_mode(app, db, "off")
    viewer = _user(db)
    _enrol(app, db, viewer)
    c = TestClient(app, follow_redirects=False)
    c.post(f"/test/sign-in/{viewer.id}", params={"mfa": "false"})
    assert c.get("/assets").status_code == 303


# ------------------------------------------------------------------ sign-in through the pages
def test_sign_in_with_an_app(app, db, client, monkeypatch):
    viewer = _user(db)
    secret, _ = _enrol(app, db, viewer)
    response = _password_sign_in(client, viewer.email, "viewer password 123", "/assets?category=hardware")
    assert response.status_code == 303 and response.headers["location"] == "/login/code"
    for path in ("/", "/assets", "/account", "/admin/users", "/account/mfa", "/api/v1/assets"):
        assert client.get(path).status_code in (303, 401), path  # half signed in reaches nothing
    page = client.get("/login/code")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    wrong = client.post("/login/code", data={"csrf_token": _csrf(page.text), "code": "12345x"})
    assert wrong.status_code == 200 and local_mfa.INVALID in wrong.text.replace("&#39;", "'")
    later = time.time() + totp.STEP_SECONDS  # the enrolment used the current step
    monkeypatch.setattr(local_mfa.time, "time", lambda: later)
    done = client.post("/login/code", data={"csrf_token": _csrf(page.text), "code": totp.code_at(secret, totp.step_at(later))})
    assert done.status_code == 303 and done.headers["location"] == "/assets?category=hardware"
    assert client.get("/assets").status_code == 200
    assert db.query(AuditEvent).filter_by(action="login", entity_id=viewer.id).one().summary == \
        "Signed in with a password and an authenticator app"


def test_the_code_step_expires_after_five_minutes(app, db, client, monkeypatch):
    viewer = _user(db)
    _enrol(app, db, viewer)
    _password_sign_in(client, viewer.email, "viewer password 123")
    monkeypatch.setattr(security, "PENDING_SECONDS", -1)
    response = client.get("/login/code")
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_the_pending_session_dies_with_a_password_change(app, db, client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    _password_sign_in(client, viewer.email, "viewer password 123")
    viewer.password_hash = security.hash_password("another password 789")
    db.commit()
    assert client.get("/login/code").status_code == 303


def test_an_admin_without_an_app_sets_one_up_before_signing_in(app, db, client, outbox):
    response = _password_sign_in(client, ADMIN, PASSWORD)
    assert response.headers["location"] == "/login/enrol"
    assert client.get("/admin/users").status_code == 303
    page = client.get("/login/enrol")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    key = _KEY_RE.search(page.text).group(1).replace(" ", "")
    _assert_qr(page.text)
    admin = _admin(db)
    db.refresh(admin)
    assert admin.mfa_secret is None
    secret = totp.from_base32(key)
    done = client.post("/login/enrol", data={"csrf_token": _csrf(page.text, "/login/enrol"), "code": _now_code(secret)})
    assert done.status_code == 200 and done.headers["cache-control"] == "no-store"
    assert len(re.findall(r"[A-Z2-7]{4}-[A-Z2-7]{5}-[A-Z2-7]{5}", done.text)) >= 10
    assert client.get("/admin/users").status_code == 200
    db.expire_all()
    assert local_mfa.has_app(_admin(db))
    assert any("authenticator app was set up" in body for _to, _s, body in outbox.sent)
    account = client.get("/account/mfa")
    assert key not in account.text.replace(" ", "") and "data:image/svg+xml" not in account.text  # never shown again


def test_break_glass_admins_are_covered(app, db, client):
    _user(db, "bg@example.org", role="admin", password="break glass pass 12", is_break_glass=True)
    assert _password_sign_in(client, "bg@example.org", "break glass pass 12").headers["location"] == "/login/enrol"


def test_no_code_step_when_not_required_and_no_app(app, db, client):
    viewer = _user(db)
    response = _password_sign_in(client, viewer.email, "viewer password 123")
    assert response.headers["location"] == "/" and client.get("/assets").status_code == 200


def test_a_recovery_code_signs_in_and_sends_a_notice(app, db, client, outbox):
    viewer = _user(db)
    _secret, codes = _enrol(app, db, viewer)
    _password_sign_in(client, viewer.email, "viewer password 123")
    page = client.get("/login/code")
    done = client.post("/login/code", data={"csrf_token": _csrf(page.text), "code": codes[3]})
    assert done.status_code == 303 and client.get("/assets").status_code == 200
    assert any("recovery code was used" in body for _to, _s, body in outbox.sent)
    assert not any(c in body for c in codes for _to, _s, body in outbox.sent)


def test_wrong_codes_on_the_page_count_and_are_throttled(app, db, client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    app.state.login_throttle = security.LoginThrottle(max_failures=2)
    _password_sign_in(client, viewer.email, "viewer password 123")
    page = client.get("/login/code")
    for _ in range(2):
        client.post("/login/code", data={"csrf_token": _csrf(page.text), "code": "999999x"})
    assert client.post("/login/code", data={"csrf_token": _csrf(page.text), "code": "123456"}).status_code == 429
    db.expire_all()
    assert db.get(User, viewer.id).mfa_failures == 2


def test_the_code_pages_need_the_csrf_token(app, db, client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    _password_sign_in(client, viewer.email, "viewer password 123")
    client.get("/login/code")
    assert client.post("/login/code", data={"code": "123456"}).status_code == 403


# ------------------------------------------------------------------ Account and Admin
def test_removing_your_own_app(app, db, outbox, monkeypatch):
    _set_mode(app, db, "off")
    viewer = _user(db)
    secret, _ = _enrol(app, db, viewer)
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    bad = c.post("/account/mfa/remove", data={"csrf_token": token, "password": "wrong", "code": "000000"})
    assert bad.status_code == 200 and "password is not right" in bad.text.replace("&#39;", "'")
    later = time.time() + totp.STEP_SECONDS
    monkeypatch.setattr(local_mfa.time, "time", lambda: later)
    done = c.post("/account/mfa/remove", data={"csrf_token": token, "password": "viewer password 123",
                                                "code": totp.code_at(secret, totp.step_at(later))})
    assert done.status_code == 303
    db.expire_all()
    assert not local_mfa.has_app(db.get(User, viewer.id)) and db.query(UserRecoveryCode).count() == 0
    assert c.get("/account/mfa").status_code == 200  # this session was re-stamped
    assert any("was removed" in body for _to, _s, body in outbox.sent)


def test_removing_your_own_app_is_refused_while_required(app, db, admin_client):
    admin = _admin(db)
    _enrol(app, db, admin)
    token = admin_client.post(f"/test/sign-in/{admin.id}").json()["csrf"]  # a new session after the new stamp
    page = admin_client.post("/account/mfa/remove", data={"csrf_token": token, "password": PASSWORD, "code": "123456"})
    assert page.status_code == 200 and "cannot be removed" in page.text
    db.expire_all()
    assert local_mfa.has_app(_admin(db))


def test_an_admin_removes_another_persons_app_but_not_their_own(app, db, admin_client, outbox):
    viewer = _user(db)
    _enrol(app, db, viewer)
    admin = _admin(db)
    _enrol(app, db, admin)
    token = admin_client.post(f"/test/sign-in/{admin.id}").json()["csrf"]
    own = admin_client.post(f"/admin/users/{admin.id}/mfa/remove", data={"csrf_token": token})
    assert own.status_code == 303
    db.expire_all()
    assert local_mfa.has_app(_admin(db))
    other = admin_client.post(f"/admin/users/{viewer.id}/mfa/remove", data={"csrf_token": token})
    assert other.status_code == 303
    db.expire_all()
    assert not local_mfa.has_app(db.get(User, viewer.id))
    assert db.query(AuditEvent).filter_by(action="mfa_remove", entity_id=viewer.id).count() == 1
    assert admin_client.post("/admin/users/99999999999/mfa/remove", data={"csrf_token": token}).status_code == 404


def test_viewers_cannot_remove_apps(app, db):
    viewer = _user(db)
    target = _user(db, "t@example.org")
    _enrol(app, db, target)
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    assert c.post(f"/admin/users/{target.id}/mfa/remove", data={"csrf_token": token}).status_code == 403


def test_new_recovery_codes_need_a_current_code_and_void_the_old(app, db):
    viewer = _user(db)
    secret, old = _enrol(app, db, viewer)
    later = time.time() + totp.STEP_SECONDS
    with pytest.raises(local_mfa.MfaError):
        local_mfa.make_new_codes(db, app, viewer, "000000x")
    new = local_mfa.make_new_codes(db, app, viewer, totp.code_at(secret, totp.step_at(later)), now=later)
    assert set(new).isdisjoint(old) and len(new) == 10
    assert not local_mfa.check(db, app, viewer, old[0]).ok
    assert local_mfa.check(db, app, viewer, new[0]).ok


def test_the_codes_download_is_a_text_attachment(app, db):
    viewer = _user(db)
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    codes = ["ABCD-EFGHI-JKLMN", "QRST-UVWXY-Z2345"]
    response = c.post("/account/mfa/codes.txt", data={"csrf_token": token, "codes": codes})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-disposition"] == 'attachment; filename="recovery-codes.txt"'
    assert response.headers["cache-control"] == "no-store" and all(code in response.text for code in codes)
    assert c.post("/account/mfa/codes.txt", data={"csrf_token": token, "codes": ["<script>"]}).status_code == 400
    assert c.get("/account/mfa/codes.txt").status_code == 405


def test_the_settings_route(app, db, admin_client):
    page = admin_client.post("/admin/sign-in/local-mfa", data={"csrf_token": admin_client.csrf_token, "local_mfa": "off"})
    assert page.status_code == 303
    assert sso.current_policy(app).local_mfa == "off"
    refused = admin_client.post("/admin/sign-in/local-mfa", data={"csrf_token": admin_client.csrf_token, "local_mfa": "admins"})
    assert refused.status_code == 200 and sso.current_policy(app).local_mfa == "off"


def test_cli_mfa_reset(app, db, capsys):
    admin = _admin(db)
    _enrol(app, db, admin)
    assert cli.main(["mfa-reset", "nobody@example.org"], app=app) == 1
    assert cli.main(["mfa-reset", ADMIN.upper()], app=app) == 0
    assert "mfa-reset: ok" in capsys.readouterr().out
    db.expire_all()
    assert not local_mfa.has_app(_admin(db))
    assert db.query(AuditEvent).filter_by(action="mfa_remove", actor="cli").count() == 1
    assert cli.main(["mfa-reset", ADMIN], app=app) == 1


def test_the_notice_email_is_a_built_in_template():
    template = mail.TEMPLATES["mfa_notice"]
    assert template.placeholders == ("name", "event", "when")
    assert set(mail.allowed_placeholders(template)) <= set(mail.PLACEHOLDER_HELP)


def test_a_failed_notice_never_blocks(app, db, monkeypatch, settings):
    viewer = _user(db)
    monkeypatch.setattr(mail, "load", lambda _db: (_ for _ in ()).throw(RuntimeError("boom")))
    assert local_mfa.notify(db, settings.encryption_key, viewer, "x", None) is False
    assert db.query(EmailLog).count() == 0


def test_the_admin_form_limit_matches_the_service():
    from app.platform.routes import admin

    assert admin.MFA_MAX_FAILURES == local_mfa.MAX_FAILURES


def test_changing_your_own_password_keeps_the_code_step(app, db):
    viewer = _user(db)
    _enrol(app, db, viewer)
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{viewer.id}").json()["csrf"]
    assert c.get("/assets").status_code == 200
    changed = c.post("/account/password", data={"csrf_token": token, "current_password": "viewer password 123",
                                                "new_password": "a new password 456", "confirm_password": "a new password 456"})
    assert changed.status_code == 303
    assert c.get("/assets").status_code == 200  # re-stamped, and still past the code step
