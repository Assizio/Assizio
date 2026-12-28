"""Microsoft Entra ID sign-in foundation (2.2.0): app/platform/services/sso.py, app/platform/routes/sso.py, the session rules.

MSAL is replaced by a stand-in (``FakeMsal``) that behaves like the real client at its edges:
``initiate_auth_code_flow`` returns a flow with state, nonce and PKCE verifier, and
``acquire_token_by_auth_code_flow`` raises ValueError on a state mismatch and otherwise returns the
claims the test chose. Everything this app decides itself is tested for real: settings, the flow
cookie, tenant, issuer and MFA checks, account matching, linking, the session rules and the audit log.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.models import AppSetting, AuditEvent, SignInAccount, User
from app.product import SESSION_COOKIE, SSO_FLOW_COOKIE
from app.platform.services import sso
from tests.html_query import one, text
from tests import paid_rows

# These tests cover password sign-in as it was before 2.18.0; the authenticator app requirement has its own
# tests (tests/test_local_mfa_foundation.py), so it is switched off here.
pytestmark = pytest.mark.usefixtures("local_mfa_off")

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
OID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
OTHER_OID = "cccccccc-dddd-eeee-ffff-000000000000"
SECRET = "client~secret~value~0123456789"
ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct horse battery staple"


class FakeMsal:
    """Stand-in for msal.ConfidentialClientApplication; ``claims`` and ``result`` steer the outcome."""

    claims: dict = {}
    result: dict | None = None
    nonce_error: bool = False
    made: list[dict] = []

    def __init__(self, client_id, authority, client_credential):
        FakeMsal.made.append({"client_id": client_id, "authority": authority, "secret": client_credential})

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, response_mode=None, **kw):
        FakeMsal.made[-1].update(scopes=scopes, redirect_uri=redirect_uri, response_mode=response_mode)
        state = secrets.token_urlsafe(8)
        return {"auth_uri": f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize?state={state}",
                "state": state, "nonce": secrets.token_urlsafe(8), "code_verifier": "VERIFIER-" + state,
                "redirect_uri": redirect_uri, "scope": ["openid", "profile", "offline_access"]}

    def acquire_token_by_auth_code_flow(self, flow, response):
        if flow.get("state") != response.get("state"):
            raise ValueError("state mismatch")
        if FakeMsal.nonce_error:
            raise RuntimeError('The nonce in id token ("x") should match our nonce ("y")')
        if FakeMsal.result is not None:
            return FakeMsal.result
        return {"id_token_claims": dict(FakeMsal.claims), "access_token": "not-used"}


def claims(**overrides) -> dict:
    base = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "tid": TENANT, "oid": OID,
            "aud": CLIENT, "preferred_username": "jane.doe@example.org", "name": "Jane Doe",
            "amr": ["pwd", "mfa"], "exp": int(time.time()) + 3600}  # 2.47.0: the app checks aud and exp itself
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not None}


@pytest.fixture(autouse=True)
def fake_msal(monkeypatch):
    FakeMsal.claims, FakeMsal.result, FakeMsal.made, FakeMsal.nonce_error = claims(), None, [], False
    monkeypatch.setattr(sso, "msal_factory", FakeMsal)
    return FakeMsal


def configure(app, db, **overrides) -> list[str]:
    form = {"tenant_id": TENANT, "client_id": CLIENT, "redirect_base": "https://assets.example.org",
            "client_secret": SECRET, "enabled": "on", "require_mfa": "on", "auto_create": "on",
            "password_sign_in": "on", "_checkboxes": "1"}
    form.update({k: v for k, v in overrides.items() if v is not None})
    for k in [k for k, v in overrides.items() if v is None]:
        form.pop(k, None)
    errors = sso.save(db, app.state.settings.encryption_key, form, ADMIN_EMAIL)
    db.commit()
    sso.refresh_policy(app, db)
    return errors


@pytest.fixture
def https_client(app) -> TestClient:
    """Secure cookies (the flow cookie) are only sent over https, as in a browser."""
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def start(c: TestClient, next_url: str = "/") -> tuple[str, str]:
    r = c.get("/auth/entra/start", params={"next": next_url})
    assert r.status_code == 303, r.text
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    return state, r.headers["location"]


LAST: dict[str, object] = {}


def callback(c: TestClient, state: str, **extra):
    r = c.post("/auth/entra/callback", data={"code": "the-code", "state": state, **extra})
    LAST["response"] = r
    return r


def sso_error(c: TestClient) -> str:
    """The message on the page the last callback (or start) redirected to."""
    r = LAST.pop("response", None)
    location = r.headers["location"] if r is not None else "/login"
    if "sso_error=" not in location:
        return ""
    page = c.get(location)
    errors = document_fromstring(page.text).find_class("errors")
    return text(one(errors, "SSO error")) if errors else ""


def audit_actions(db) -> list[str]:
    db.expire_all()
    return [e.action for e in db.query(AuditEvent).order_by(AuditEvent.id).all()]


# --------------------------------------------------------------------------- settings
def test_save_validates_ids_and_address(app, db):
    errors = configure(app, db, tenant_id="contoso.onmicrosoft.com", client_id="nope",
                       redirect_base="http://assets.example.org/app")
    assert any("tenant" in e for e in errors) and any("client" in e.lower() for e in errors)
    assert any("address" in e for e in errors)
    assert sso.load(db).enabled is False  # nothing stored


@pytest.mark.parametrize("address, stored", [
    ("https://Assets.Example.org/", "https://assets.example.org"),
    ("https://assets.example.org:8443", "https://assets.example.org:8443"),
    ("http://localhost:8000", "http://localhost:8000"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
])
def test_save_normalises_the_address(app, db, address, stored):
    assert configure(app, db, redirect_base=address) == []
    config = sso.load(db)
    assert config.redirect_base == stored
    assert config.redirect_uri == stored + "/auth/entra/callback"


@pytest.mark.parametrize("address", ["http://assets.example.org", "https://a.example.org/x", "https://u@a.example.org",
                                     "https://a.example.org:0", "https://a.example.org?x=1", "ftp://a.example.org"])
def test_save_refuses_unusable_addresses(app, db, address):
    assert configure(app, db, redirect_base=address)


def test_secret_is_encrypted_and_never_audited(app, db):
    assert configure(app, db) == []
    row = db.get(AppSetting, sso.SECRET_KEY)
    assert SECRET not in json.dumps(row.value)
    assert sso.client_secret(db, app.state.settings.encryption_key) == SECRET
    settings_row = db.get(AppSetting, sso.SETTINGS_KEY)
    assert SECRET not in json.dumps(settings_row.value)
    for event in db.query(AuditEvent).all():
        assert SECRET not in json.dumps([event.summary, event.changes]), event.summary
        assert str(row.value) not in json.dumps(event.changes or {})
    assert "Changed the Microsoft sign-in client secret" in [e.summary for e in db.query(AuditEvent).all()]


def test_blank_secret_keeps_the_stored_one(app, db):
    assert configure(app, db) == []
    assert configure(app, db, client_secret="") == []
    assert sso.client_secret(db, app.state.settings.encryption_key) == SECRET


def test_switching_on_needs_every_field(app, db):
    errors = configure(app, db, client_secret="")
    assert any("switch Microsoft sign-in on" in e for e in errors)
    assert sso.current_policy(app).sso_enabled is False


def test_unticked_boxes_read_as_off(app, db):
    assert configure(app, db) == []
    assert configure(app, db, require_mfa=None, auto_create=None, client_secret="") == []
    config = sso.load(db)
    assert (config.require_mfa, config.auto_create, config.enabled) == (False, False, True)


def test_password_sign_in_off_needs_microsoft_sign_in_and_a_break_glass_admin(app, db):
    assert any("only be switched off while Microsoft sign-in is on" in e
               for e in configure(app, db, enabled=None, password_sign_in=None))
    assert any("break-glass" in e for e in configure(app, db, password_sign_in=None))
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    assert sso.set_break_glass(db, admin, True, ADMIN_EMAIL, sso.current_policy(app)) is None
    db.commit()
    assert configure(app, db, password_sign_in=None) == []
    assert sso.current_policy(app).password_sign_in is False


def test_policy_counts_incomplete_settings_as_off():
    p = sso.policy_from(sso.SsoConfig(enabled=True, tenant_id=TENANT, password_sign_in=False))
    assert p.sso_enabled is False and p.password_sign_in is True


def test_load_ignores_malformed_stored_values(app, db):
    row = db.get(AppSetting, sso.SETTINGS_KEY) or AppSetting(key=sso.SETTINGS_KEY)
    row.value = {"enabled": "yes", "tenant_id": 5, "require_mfa": None, "local_mfa": "sometimes"}
    db.add(row)
    db.commit()
    config = sso.load(db)
    assert (config.enabled, config.tenant_id, config.require_mfa) == (False, "", True)
    assert config.local_mfa == "admins"  # 2.18.0: an unknown value falls back to the default


# --------------------------------------------------------------------------- the flow
def test_start_refuses_while_switched_off(https_client):
    r = https_client.get("/auth/entra/start")
    assert r.status_code == 303 and r.headers["location"] == "/login?sso_error=disabled"
    LAST["response"] = r
    assert sso_error(https_client) == sso.MSG_DISABLED


def test_unknown_error_codes_are_not_echoed(client):
    page = client.get("/login", params={"sso_error": "<script>alert(1)</script>"})
    assert not document_fromstring(page.text).find_class("errors")
    assert "alert(1)" not in page.text


def test_a_failed_callback_never_writes_the_session(app, db, https_client):
    """Entra's POST comes without the session cookie; a session write would replace it."""
    configure(app, db)
    _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    state, _ = start(https_client)
    r = callback(https_client, "wrong-" + state)
    assert r.headers["location"] == "/login?sso_error=retry"
    assert not any(h.startswith(SESSION_COOKIE + "=") for h in r.headers.get_list("set-cookie"))
    assert https_client.get("/account").status_code == 200  # still signed in


def test_start_sets_a_locked_down_encrypted_flow_cookie(app, db, https_client, fake_msal):
    configure(app, db)
    r = https_client.get("/auth/entra/start")
    assert r.headers["location"].startswith(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize")
    cookie = next(h for h in r.headers.get_list("set-cookie") if h.startswith(SSO_FLOW_COOKIE + "="))
    attributes = {part.strip().split("=")[0].lower(): part.strip() for part in cookie.split(";")[1:]}
    assert {"secure", "httponly", "path", "samesite", "max-age"} <= attributes.keys()
    assert attributes["path"] == "Path=/auth/entra"
    assert attributes["samesite"].lower() == "samesite=none"
    assert attributes["max-age"] == "Max-Age=600"
    assert "VERIFIER" not in cookie and "code_verifier" not in cookie  # encrypted, not just signed
    made = fake_msal.made[-1]
    assert made["authority"] == f"https://login.microsoftonline.com/{TENANT}"
    assert made["secret"] == SECRET and made["client_id"] == CLIENT
    assert made["response_mode"] == "form_post"
    assert made["redirect_uri"] == "https://assets.example.org/auth/entra/callback"


def test_first_sign_in_creates_a_staff_account_with_a_microsoft_session(app, db, https_client):
    configure(app, db)
    state, _ = start(https_client, "/assets?q=x")
    r = callback(https_client, state)
    assert r.status_code == 303 and r.headers["location"] == "/assets?q=x"
    user = db.query(User).filter_by(email="jane.doe@example.org").one()
    assert (user.role, user.password_hash, user.entra_tenant_id, user.entra_object_id) == ("staff", None, TENANT, OID)
    assert user.display_name == "Jane Doe" and user.last_sign_in_at is not None
    assert https_client.get("/my-assets").status_code == 200
    assert https_client.get("/assets").status_code == 403  # 2.20.0: a new account gets the staff level
    assert {"create", "login"} <= set(audit_actions(db))
    assert any(SSO_FLOW_COOKIE in h and "Max-Age=0" in h for h in r.headers.get_list("set-cookie"))


def test_unsafe_next_falls_back_to_the_dashboard(app, db, https_client):
    configure(app, db)
    state, _ = start(https_client, "//evil.example/")
    assert callback(https_client, state).headers["location"] == "/"


def test_returning_user_is_found_by_tenant_and_object_id_not_email(app, db, https_client, fake_msal):
    configure(app, db)
    state, _ = start(https_client)
    callback(https_client, state)
    fake_msal.claims = claims(preferred_username="jane.renamed@example.org")
    fresh = TestClient(app, base_url="https://testserver", follow_redirects=False)
    state, _ = start(fresh)
    assert callback(fresh, state).status_code == 303
    assert db.query(SignInAccount).filter(SignInAccount.entra_object_id == OID).count() == 1
    assert fresh.get("/my-assets").status_code == 200


def test_existing_account_with_the_same_email_is_linked(app, db, https_client):
    db.add(User(email="jane.doe@example.org", display_name="Jane", role="editor", password_hash=None))
    db.commit()
    configure(app, db)
    state, _ = start(https_client)
    callback(https_client, state)
    db.expire_all()
    user = db.query(User).filter_by(email="jane.doe@example.org").one()
    assert (user.role, user.entra_object_id) == ("editor", OID)
    assert "entra_link" in audit_actions(db)


def test_admin_accounts_are_never_linked_by_email(app, db, https_client, fake_msal):
    configure(app, db)
    fake_msal.claims = claims(preferred_username=ADMIN_EMAIL)
    state, _ = start(https_client)
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_ADMIN_LINK
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().entra_object_id is None
    assert https_client.get("/assets").status_code == 303


def test_no_automatic_account_when_switched_off(app, db, https_client):
    configure(app, db, auto_create=None)
    state, _ = start(https_client)
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_NO_ACCOUNT
    assert db.query(User).filter_by(email="jane.doe@example.org").count() == 0


@pytest.mark.parametrize("bad, message", [
    ({"tid": "99999999-2222-3333-4444-555555555555"}, sso.MSG_WRONG_TENANT),
    ({"iss": "https://login.microsoftonline.com/99999999-2222-3333-4444-555555555555/v2.0"}, sso.MSG_WRONG_TENANT),
    ({"iss": f"https://sts.windows.net/{TENANT}/"}, sso.MSG_WRONG_TENANT),
    ({"oid": None}, sso.MSG_RETRY),
    ({"oid": "not-a-guid"}, sso.MSG_RETRY),
    ({"amr": ["pwd"]}, sso.MSG_NO_MFA),
    ({"amr": None}, sso.MSG_NO_AMR),
    ({"amr": "mfa"}, sso.MSG_NO_AMR),
    ({"preferred_username": "no-at-sign", "email": None}, sso.MSG_NO_USERNAME),
])
def test_tokens_that_fail_the_apps_own_checks_are_refused(app, db, https_client, fake_msal, bad, message):
    configure(app, db)
    fake_msal.claims = claims(**bad)
    state, _ = start(https_client)
    callback(https_client, state)
    assert sso_error(https_client) == message
    assert db.query(User).filter_by(email="jane.doe@example.org").count() == 0
    assert https_client.get("/assets").status_code == 303
    assert "login_failed" in audit_actions(db)


def test_mfa_check_can_be_switched_off(app, db, https_client, fake_msal):
    configure(app, db, require_mfa=None)
    fake_msal.claims = claims(amr=None)
    state, _ = start(https_client)
    assert callback(https_client, state).headers["location"] == "/"
    assert https_client.get("/my-assets").status_code == 200


def test_deactivated_account_cannot_sign_in(app, db, https_client):
    db.add(User(email="x@example.org", display_name="X", role="viewer", is_active=False,
                entra_tenant_id=TENANT, entra_object_id=OID))
    db.commit()
    configure(app, db)
    state, _ = start(https_client)
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_DEACTIVATED


def test_callback_without_the_flow_cookie_does_nothing(app, db, client):
    configure(app, db)
    r = client.post("/auth/entra/callback", data={"code": "c", "state": "s"})
    assert r.status_code == 303 and r.headers["location"] == "/login?sso_error=expired"
    LAST["response"] = r
    assert sso_error(client) == sso.MSG_EXPIRED
    assert client.get("/assets").status_code == 303


def test_altered_or_expired_flow_cookie_is_refused(app, db, https_client):
    configure(app, db)
    state, _ = start(https_client)
    jar_cookie = next(c for c in https_client.cookies.jar if c.name == SSO_FLOW_COOKIE)
    domain, good = jar_cookie.domain, jar_cookie.value
    https_client.cookies.set(SSO_FLOW_COOKIE, good[:-4] + "AAAA", domain=domain, path="/auth/entra")
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_EXPIRED
    payload = {"v": 1, "flow": {"state": state}, "intent": "sign_in", "next": "/", "uid": None, "stamp": ""}
    old = Fernet(app.state.settings.encryption_key.encode()).encrypt_at_time(
        json.dumps(payload).encode(), int(time.time()) - sso.FLOW_TTL_SECONDS - 5).decode()
    https_client.cookies.set(SSO_FLOW_COOKIE, old, domain=domain, path="/auth/entra")
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_EXPIRED


def test_state_mismatch_is_refused(app, db, https_client):
    configure(app, db)
    start(https_client)
    callback(https_client, "someone-elses-state")
    assert sso_error(https_client) == sso.MSG_RETRY
    assert https_client.get("/assets").status_code == 303


def test_a_nonce_mismatch_is_refused_with_the_retry_message(app, db, https_client, fake_msal):
    """#274: MSAL raises RuntimeError, not ValueError, when the ID token's nonce does not match; that is a refusal."""
    configure(app, db)
    state, _ = start(https_client)
    fake_msal.nonce_error = True
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_RETRY
    assert https_client.get("/assets").status_code == 303


def test_error_from_entra_and_failed_token_request_are_refused(app, db, https_client, fake_msal):
    configure(app, db)
    state, _ = start(https_client)
    callback(https_client, state, error="access_denied", error_description="the user cancelled")
    assert sso_error(https_client) == sso.MSG_RETRY
    fake_msal.result = {"error": "invalid_grant", "error_description": "AADSTS54005: code already redeemed"}
    state, _ = start(https_client)
    callback(https_client, state)
    assert sso_error(https_client) == sso.MSG_RETRY
    summaries = [e.summary for e in db.query(AuditEvent).filter_by(action="login_failed").all()]
    assert summaries and all("AADSTS" not in s and "cancelled" not in s for s in summaries)


def test_callback_failures_count_towards_the_sign_in_throttle(app, db, https_client):
    configure(app, db)
    app.state.login_throttle = security.LoginThrottle(max_failures=2)
    for _ in range(2):
        https_client.post("/auth/entra/callback", data={"state": "x"})
    state, _ = start(https_client)
    callback(https_client, state)
    assert "Too many sign-in attempts" in sso_error(https_client)
    assert db.query(User).filter_by(email="jane.doe@example.org").count() == 0


# --------------------------------------------------------------------------- linking
def _csrf(html: str, action: str) -> str:
    form = one(document_fromstring(html).xpath("//form[@action=$url]", url=action), action)
    assert form.get("method") == "post"
    field = one(form.xpath(".//input[@name='csrf_token']"), "CSRF token")
    assert field.get("type") == "hidden" and field.get("value")
    return field.get("value")


def _password_session(app, c: TestClient, email: str, password: str) -> str:
    page = c.get("/login")
    token = _csrf(page.text, "/login")
    r = c.post("/login", data={"csrf_token": token, "email": email, "password": password, "next": "/"})
    assert r.status_code == 303 and r.headers["location"] == "/", r.text
    return _csrf(c.get("/account").text, "/account/password")


def test_admin_links_from_the_account_page_and_other_sessions_end(app, db, https_client, fake_msal):
    configure(app, db)
    fake_msal.claims = claims(preferred_username="someone.else@example.org")  # the link ignores the email
    other = TestClient(app, base_url="https://testserver", follow_redirects=False)
    _password_session(app, other, ADMIN_EMAIL, ADMIN_PASSWORD)
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    r = https_client.post("/auth/entra/link", data={"csrf_token": token, "password": ADMIN_PASSWORD})
    assert r.status_code == 303 and r.headers["location"].startswith("https://login.microsoftonline.com/")
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    r = callback(https_client, state)
    assert r.headers["location"] == "/account"
    db.expire_all()
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    assert (admin.entra_tenant_id, admin.entra_object_id) == (TENANT, OID)
    assert https_client.get("/account").status_code == 200
    assert other.get("/account").status_code == 303  # the stamp changed, so the other session ended
    assert "entra_link" in audit_actions(db)


def test_link_needs_the_csrf_token(app, db, admin_client):
    configure(app, db)
    assert admin_client.post("/auth/entra/link", data={}).status_code == 403


def test_link_is_refused_when_the_password_changed_meanwhile(app, db, https_client):
    configure(app, db)
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    state = re.search(r"state=([^&]+)", https_client.post("/auth/entra/link", data={"csrf_token": token, "password": ADMIN_PASSWORD}).headers["location"]).group(1)
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    admin.password_hash = security.hash_password("a completely new password")
    db.commit()
    r = callback(https_client, state)
    # Back to the Account page with the code; that session has ended, so the page asks for sign-in.
    assert r.headers["location"] == "/account?sso_error=expired"
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().entra_object_id is None


def test_link_is_refused_when_the_microsoft_account_belongs_to_someone_else(app, db, https_client):
    db.add(User(email="taken@example.org", display_name="T", role="viewer", entra_tenant_id=TENANT, entra_object_id=OID))
    db.commit()
    configure(app, db)
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    state = re.search(r"state=([^&]+)", https_client.post("/auth/entra/link", data={"csrf_token": token, "password": ADMIN_PASSWORD}).headers["location"]).group(1)
    r = callback(https_client, state)
    assert r.headers["location"] == "/account?sso_error=taken"
    assert sso.error_message("taken") == sso.MSG_TAKEN


def test_unlink_needs_a_password_that_may_still_be_used(app, db, https_client):
    configure(app, db)
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    admin.entra_tenant_id, admin.entra_object_id = TENANT, OID
    db.commit()
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    r = https_client.post("/account/entra/unlink", data={"csrf_token": token})
    assert r.status_code == 303
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().entra_object_id is None
    assert https_client.get("/account").status_code == 200
    assert "entra_unlink" in audit_actions(db)
    nopass = User(email="np@example.org", display_name="N", role="viewer", password_hash=None,
                  entra_tenant_id=TENANT, entra_object_id=OTHER_OID)
    assert sso.unlink_problem(db, nopass, sso.current_policy(app)).startswith("This account has no password")


# --------------------------------------------------------------------------- session rules
def test_stamp_is_unchanged_for_accounts_without_a_microsoft_account(app, db):
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    key = app.state.settings.secret_key
    raw = hmac.new(key.encode(), admin.password_hash.encode(), hashlib.sha256).hexdigest()[:32]
    derived = hmac.new(security._credential_stamp_key(key), admin.password_hash.encode(), hashlib.sha256).hexdigest()[:32]
    assert security.credential_stamp(admin, key) == derived
    assert security.credential_stamp(admin, key) != raw  # #142: purpose-specific derived key, not raw SECRET_KEY
    admin.entra_tenant_id, admin.entra_object_id = TENANT, OID
    assert security.credential_stamp(admin, key) != derived


def test_password_sign_in_off_keeps_only_break_glass_admins(app, db, https_client):
    editor = User(email="ed@example.org", display_name="Ed", role="editor",
                  password_hash=security.hash_password("editor password 123"))
    db.add(editor)
    db.commit()
    configure(app, db)
    ed_client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    _password_session(app, ed_client, "ed@example.org", "editor password 123")
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    sso.set_break_glass(db, admin, True, ADMIN_EMAIL, sso.current_policy(app))
    db.commit()
    assert configure(app, db, password_sign_in=None, client_secret="") == []

    assert ed_client.get("/assets").status_code == 303  # existing password session ended
    fresh = TestClient(app, base_url="https://testserver", follow_redirects=False)
    token = _csrf(fresh.get("/login").text, "/login")
    r = fresh.post("/login", data={"csrf_token": token, "email": "ed@example.org", "password": "editor password 123"})
    assert r.status_code == 200 and "Incorrect email or password." in r.text
    _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)  # break-glass admin still may
    assert https_client.get("/admin/users").status_code == 200


def test_microsoft_sessions_end_when_microsoft_sign_in_is_switched_off(app, db, https_client):
    configure(app, db)
    state, _ = start(https_client)
    callback(https_client, state)
    assert https_client.get("/my-assets").status_code == 200
    assert configure(app, db, enabled=None, client_secret="") == []
    assert https_client.get("/my-assets").status_code == 303


def test_sessions_from_before_2_2_count_as_password_sessions(app, db):
    # A 2.1.0 session has uid and cred but no "via"; current_user must treat it as a password one.
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    request = type("R", (), {})()
    request.app = app
    request.session = {"uid": admin.id}
    assert security.session_allowed(request, admin) is True
    app.state.sign_in_policy = sso.SignInPolicy(sso_enabled=True, password_sign_in=False)
    assert security.session_allowed(request, admin) is False  # not break-glass


def test_break_glass_rules(app, db):
    policy = sso.current_policy(app)
    viewer = User(email="v@example.org", display_name="V", role="viewer", password_hash="x")
    db.add(viewer)
    db.commit()
    assert sso.set_break_glass(db, viewer, True, ADMIN_EMAIL, policy) == "Only active admins can be break-glass accounts."
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    assert sso.set_break_glass(db, admin, True, ADMIN_EMAIL, policy) is None
    db.commit()
    configure(app, db, password_sign_in=None)
    off = sso.current_policy(app)
    assert off.password_sign_in is False
    assert "last break-glass admin" in sso.set_break_glass(db, admin, False, ADMIN_EMAIL, off)
    assert "last break-glass admin" in sso.break_glass_problem(db, admin, "editor", True, False, off)
    assert "last break-glass admin" in sso.break_glass_problem(db, admin, "admin", False, False, off)
    events = [e for e in db.query(AuditEvent).filter_by(entity_type="user", action="update").all()
              if "break-glass" in e.summary]
    assert len(events) == 1


# --------------------------------------------------------------------------- 3.7.0 (#493, AUTH-006, AUTH-009)
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"


def _entra_client(app, db, tenant, email="tenant.person@example.org"):
    user = User(email=email, display_name="T", role="viewer", password_hash=None,
                entra_tenant_id=tenant, entra_object_id=secrets.token_hex(16)[:8] + OID[8:])
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    assert c.post(f"/test/sign-in/{user.id}", params={"via": "entra"}).status_code == 200
    return c, user


def _list_tenant(app, db, tenant):
    from app.platform.services import companies

    row = paid_rows.add_tenant(db, companies.first_company(db), tenant, "tests")
    db.commit()
    sso.refresh_policy(app, db)
    return row


def test_the_policy_carries_the_allowed_tenants(app, db):
    configure(app, db)
    _list_tenant(app, db, OTHER_TENANT)
    assert sso.current_policy(app).tenants == (TENANT, OTHER_TENANT)


def test_removing_a_tenant_ends_its_microsoft_sessions_only(app, db):
    from app.platform.services import companies

    configure(app, db)
    row = _list_tenant(app, db, OTHER_TENANT)
    gone, _ = _entra_client(app, db, OTHER_TENANT, "gone@example.org")
    kept, _ = _entra_client(app, db, TENANT, "kept@example.org")
    assert gone.get("/account").status_code == 200 and kept.get("/account").status_code == 200
    db.delete(row)
    db.commit()
    sso.refresh_policy(app, db)
    assert gone.get("/account").status_code == 303  # signed out
    assert kept.get("/account").status_code == 200  # the sign-in tenant is untouched


def test_a_microsoft_session_for_a_person_with_no_tenant_is_refused(app, db):
    configure(app, db)
    user = User(email="local@example.org", display_name="L", role="viewer", password_hash="x")
    db.add(user)
    db.commit()
    policy = sso.current_policy(app)
    assert not sso.entra_session_allowed(policy, user)
    request = type("R", (), {})()
    request.app, request.session = app, {"uid": user.id, "via": "entra"}
    assert security.session_allowed(request, user) is False


def test_password_sessions_do_not_depend_on_the_tenant_list(app, db):
    configure(app, db)
    user = User(email="pw.linked@example.org", display_name="P", role="viewer", password_hash="x",
                entra_tenant_id=OTHER_TENANT, entra_object_id=OID[:-1] + "0")  # linked to a tenant that is not listed
    db.add(user)
    db.commit()
    request = type("R", (), {})()
    request.app, request.session = app, {"uid": user.id, "via": "password", "mfa": True}
    assert security.session_allowed(request, user) is True


def test_link_needs_the_account_password(app, db, https_client):
    configure(app, db)
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    for data in ({"csrf_token": token}, {"csrf_token": token, "password": "not the password"}):
        r = https_client.post("/auth/entra/link", data=data)
        assert r.status_code == 303 and r.headers["location"] == "/account"
    assert "Your password is not right." in https_client.get("/account").text
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().failed_logins == 2  # counted like a sign-in


def test_wrong_passwords_at_link_lock_the_account(app, db, https_client):
    configure(app, db)
    token = _password_session(app, https_client, ADMIN_EMAIL, ADMIN_PASSWORD)
    for _ in range(security.LOCKOUT_THRESHOLD):
        https_client.post("/auth/entra/link", data={"csrf_token": token, "password": "nope nope nope"})
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().locked_until is not None
    r = https_client.post("/auth/entra/link", data={"csrf_token": token, "password": ADMIN_PASSWORD})
    assert r.headers["location"] == "/account"  # locked: even the right password is not tried


def test_an_account_with_no_password_links_without_a_prompt(app, db):
    configure(app, db)
    user = User(email="nopass@example.org", display_name="N", role="viewer", password_hash=None)
    db.add(user)
    db.commit()
    c = TestClient(app, base_url="https://testserver", follow_redirects=False)
    token = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    r = c.post("/auth/entra/link", data={"csrf_token": token})
    assert r.status_code == 303 and r.headers["location"].startswith("https://login.microsoftonline.com/")
