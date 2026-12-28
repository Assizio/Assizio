"""Self-service password reset (2.19.0): the pages, black-box through the TestClient.

Pins: the sign-in page link only when the switch and password sign-in are both on; the Admin, Sign-in section
with its checkbox state, its notice and reason, and saving through the form; the access rules on the switch
route; the request page (form with csrf, private headers, the fixed answer, 404 while off); the reset page
(the account and its two password fields, the code field only with an app, refused submissions keeping the
link, the redirect with the flash, the invalid link, escaping); a csrf_token on every POST form; the help
section; and the two emails.
"""
from __future__ import annotations

import re
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.models import User
from app.platform.services import local_mfa, mail, site, sso, totp
from app.platform.services import password_reset as pr
from tests.html_query import one, text
from tests.test_local_mfa_foundation import _csrf, _form_token, _labelled_input, _post_form, _post_forms
from tests.test_password_reset_foundation import _assert_reset_code

ADMIN = "admin@example.test"
VIEWER_PW = "viewer password 123"
NEW_PW = "a brand new password 77"
_ADDRESS = "https://assets.example.org"
_FLASH = "Your password is changed. Sign in with it now."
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
    assert site.save_register_address(db, _ADDRESS, False, ADMIN) == []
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


def _plain(html: str) -> str:
    return html.replace("&#39;", "'")  # Jinja escapes apostrophes in text


def _checkbox_checked(html: str) -> bool:
    form = _post_form(html, "/admin/sign-in/password-reset")
    box = _labelled_input(form, "password_reset", "checkbox", "Allow password reset by email")
    assert box.get("value") == "on"
    return "checked" in box.attrib


def _email_ready(db) -> None:
    """Email set up and the register address stored; the switch itself untouched."""
    assert site.save_register_address(db, _ADDRESS, False, ADMIN) == []
    db.commit()


def _link_for(client, db, ready, email="viewer@example.org") -> str:
    """A viewer account with that address (created if needed) and a fresh emailed link for it."""
    if db.query(User).filter_by(email=email).one_or_none() is None:
        _user(db, email)
    assert _ask(client, email).status_code == 200
    return ready.tokens(email)[-1]


# ------------------------------------------------------------------ the sign-in page link
@pytest.mark.parametrize("reset_on,password_on,shown",
                         [(True, True, True), (True, False, False), (False, True, False)])
def test_sign_in_page_shows_the_link_only_with_the_switch_and_password_sign_in(app, client, reset_on, password_on,
                                                                               shown):
    app.state.sign_in_policy = sso.SignInPolicy(sso_enabled=False, password_sign_in=password_on,
                                                password_reset=reset_on)
    page = client.get("/login")
    assert page.status_code == 200
    assert ("Forgotten your password?" in page.text) is shown
    links = document_fromstring(page.text).xpath("//*[@href='/password/forgot']")
    if shown:
        link = one(links, "forgotten password link")
        assert link.tag == "a" and text(link) == "Forgotten your password?"
    else:
        assert not links and 'href="/password/forgot"' not in page.text


# ------------------------------------------------------------------ Admin, Sign-in
EDIT = "/admin/sign-in/password-reset/edit"


def test_admin_sign_in_shows_the_section_with_an_empty_checkbox(admin_client):
    summary = admin_client.get("/admin/sign-in")
    assert summary.status_code == 200
    assert "Password reset by email" in summary.text
    assert not _post_forms_for(summary.text, "/admin/sign-in/password-reset")
    rows = {text(r.find("dt")): text(r.find("dd")) for r in document_fromstring(summary.text).find_class("settings-row")}
    assert rows["Allow password reset by email"] == "Off"
    page = admin_client.get(EDIT)
    assert page.status_code == 200
    assert not _checkbox_checked(page.text)
    forms = document_fromstring(page.text).xpath("//main//form")
    assert len(forms) == 1
    assert [text(b) for b in forms[0].xpath(".//button[@type='submit']")] == ["Save changes"]
    assert text(one(forms[0].xpath(".//a[@href='/admin/sign-in']"), "cancel link")) == "Cancel"


def _post_forms_for(html: str, action: str):
    return document_fromstring(html).xpath("//form[@action=$a]", a=action)


def test_admin_sign_in_shows_the_checkbox_checked_when_on(admin_client, ready):
    page = admin_client.get(EDIT)
    assert _checkbox_checked(page.text)


@pytest.mark.parametrize("path", ["/admin/sign-in", EDIT])
def test_admin_sign_in_notice_names_the_missing_email(admin_client, path):
    page = admin_client.get(path)
    assert "It cannot be switched on yet: Email sending is not set up" in _plain(page.text)
    notices = document_fromstring(page.text).xpath("//*[self::p or self::dd][.//a[@href='/admin/email']]")
    assert any("Email sending is not set up" in text(notice) and text(link) == "Settings, Email and notifications"
               for notice in notices for link in notice.xpath(".//a[@href='/admin/email']"))


def test_admin_sign_in_notice_names_the_missing_register_address(admin_client, outbox):
    page = admin_client.get("/admin/sign-in")
    assert "It cannot be switched on yet: The register's address is not set" in _plain(page.text)


def test_admin_switches_the_feature_on_through_the_form(admin_client, app, db, outbox):
    _email_ready(db)
    r = admin_client.post("/admin/sign-in/password-reset",
                          data={"csrf_token": admin_client.csrf_token, "password_reset": "on"})
    assert r.status_code == 303 and r.headers["location"] == "/admin/sign-in"
    assert sso.current_policy(app).password_reset
    assert "Password reset by email is on." in admin_client.get("/admin/sign-in").text


def test_admin_switches_the_feature_off_through_the_form(admin_client, app, ready):
    assert sso.current_policy(app).password_reset
    r = admin_client.post("/admin/sign-in/password-reset", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303
    assert not sso.current_policy(app).password_reset


def test_switching_on_before_email_is_refused_and_the_reason_is_flashed(admin_client, app):
    r = admin_client.post("/admin/sign-in/password-reset",
                          data={"csrf_token": admin_client.csrf_token, "password_reset": "on"})
    assert r.status_code == 303
    assert not sso.current_policy(app).password_reset
    page = admin_client.get("/admin/sign-in")
    assert "cannot be switched on: Email sending is not set up" in _plain(page.text)


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_viewers_and_editors_get_403_on_the_switch_route(app, db, ready, role):
    user = _user(db, f"{role}@example.org", role=role)
    c = TestClient(app, follow_redirects=False)
    csrf = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    r = c.post("/admin/sign-in/password-reset", data={"csrf_token": csrf, "password_reset": "off"})
    assert r.status_code == 403
    assert pr.setting_on(db)  # the switch was already on; the refused attempt changed nothing


def test_anonymous_callers_are_redirected_from_the_switch_route(app):
    c = TestClient(app, follow_redirects=False)
    csrf = _csrf(c.get("/login").text, "/login")
    r = c.post("/admin/sign-in/password-reset", data={"csrf_token": csrf, "password_reset": "on"})
    assert r.status_code in (302, 303)
    assert "/login" in r.headers["location"]


# ------------------------------------------------------------------ the request page
def test_the_request_page_is_404_while_the_switch_is_off(client):
    assert client.get("/password/forgot").status_code == 404


def test_the_request_page_shows_the_form_with_private_headers(client, ready):
    page = client.get("/password/forgot")
    assert page.status_code == 200
    form = _post_form(page.text, "/password/forgot")
    assert _form_token(form)
    _labelled_input(form, "email", "email", "Email")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"


def test_posting_the_request_shows_the_answer_and_hides_the_form(client, ready):
    r = _ask(client, "viewer@example.org")
    assert r.status_code == 200
    assert pr.REQUEST_ANSWER in _plain(r.text)
    assert 'name="email"' not in r.text
    assert not document_fromstring(r.text).xpath("//*[@name='email']")


def test_switching_off_hides_the_request_page_and_the_link(client, admin_client, ready):
    assert client.get("/password/forgot").status_code == 200
    r = admin_client.post("/admin/sign-in/password-reset", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303
    assert client.get("/password/forgot").status_code == 404
    assert "Forgotten your password?" not in client.get("/login").text


# ------------------------------------------------------------------ the reset page
def test_the_reset_page_shows_the_account_and_two_password_fields(client, db, ready):
    token = _link_for(client, db, ready)
    page = client.get(f"/password/reset/{token}")
    assert page.status_code == 200
    assert "viewer@example.org" in page.text
    form = _post_form(page.text, f"/password/reset/{token}")
    _labelled_input(form, "password", "password", "New password")
    _labelled_input(form, "confirm_password", "password", "New password again")
    assert 'name="code"' not in page.text
    assert not form.xpath("//*[@name='code']")
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"


def test_the_reset_page_asks_an_admin_with_an_app_for_a_code(client, app, db, ready):
    admin = db.query(User).filter_by(email=ADMIN).one()
    _enrol(app, db, admin)
    assert _ask(client, ADMIN).status_code == 200
    token = ready.tokens(ADMIN)[0]
    _assert_reset_code(client.get(f"/password/reset/{token}").text, token)


def test_the_reset_page_asks_a_viewer_with_an_app_for_a_code_too(client, app, db, ready):
    viewer = _user(db)
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, viewer, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    local_mfa.confirm_enrolment(db, request, viewer, totp.code_at(secret, totp.step_at(time.time())))
    db.commit()
    assert _ask(client, viewer.email).status_code == 200
    token = ready.tokens(viewer.email)[0]
    _assert_reset_code(client.get(f"/password/reset/{token}").text, token)


def test_a_rejected_password_keeps_the_link_usable(client, app, db, ready):
    token = _link_for(client, db, ready)
    refused = _use(client, token, password="short")
    assert refused.status_code == 200
    assert pr.find(db, app, token) is not None
    assert client.get(f"/password/reset/{token}").status_code == 200


def test_the_two_passwords_not_matching_is_shown(client, app, db, ready):
    token = _link_for(client, db, ready)
    page = _use(client, token, password=NEW_PW, confirm=NEW_PW + "x")
    assert page.status_code == 200
    assert "do not match" in page.text
    assert pr.find(db, app, token) is not None


def test_a_good_reset_redirects_to_the_login_page_with_the_flash(client, db, ready):
    token = _link_for(client, db, ready)
    done = _use(client, token)
    assert done.status_code == 303 and done.headers["location"] == "/login"
    assert _FLASH in client.get("/login").text


def test_an_invalid_link_shows_the_answer_with_404_and_no_form(client, ready):
    page = client.get("/password/reset/" + "x" * 43)
    assert page.status_code == 404
    assert pr.INVALID in page.text
    assert 'name="password"' not in page.text
    assert not document_fromstring(page.text).xpath("//*[@name='password']")


def test_a_script_in_the_name_or_address_is_escaped_on_the_reset_page(client, app, db, ready):
    user = User(email="who<script>@example.org", display_name="Who <script>you", role="viewer", is_active=True,
                password_hash=security.hash_password(VIEWER_PW))
    db.add(user)
    db.commit()
    _uid, token = pr.request(db, app, "who<script>@example.org")
    assert token
    page = client.get(f"/password/reset/{token}")
    assert page.status_code == 200
    assert "&lt;script&gt;" in page.text
    assert "Who <script>you" not in page.text
    assert "who<script>" not in page.text


# ------------------------------------------------------------------ csrf on every form
@pytest.mark.parametrize("which", ["request", "reset", "admin"])
def test_every_post_form_carries_a_csrf_token(client, admin_client, db, ready, which):
    if which == "request":
        html = client.get("/password/forgot").text
    elif which == "reset":
        html = client.get(f"/password/reset/{_link_for(client, db, ready)}").text
    else:
        html = admin_client.get(EDIT).text
    forms = _post_forms(html)
    assert forms, which
    for form in forms:
        assert _form_token(form), which


# ------------------------------------------------------------------ the help page
@pytest.mark.parametrize("phrase", ["30 minutes", "three emails an hour", "authenticator app", '<a href="/admin/sign-in">Sign-in</a>'])
def test_the_help_page_explains_the_forgotten_password(admin_client, phrase):
    page = admin_client.get("/help/signing-in")
    assert page.status_code == 200
    assert "Forgotten password" in page.text
    assert phrase in _plain(page.text)


# ------------------------------------------------------------------ the two emails
def test_the_reset_email_has_the_subject_and_a_link_from_the_register_address(client, db, ready):
    _link_for(client, db, ready)
    assert len(ready.sent) == 1
    to, subject, body = ready.sent[0]
    assert to == "viewer@example.org"
    assert re.fullmatch(r"Reset your .+ password", subject)
    assert f"{_ADDRESS}/password/reset/" in body


def test_the_changed_notice_email_arrives_after_the_reset(client, db, ready):
    token = _link_for(client, db, ready)
    assert _use(client, token).status_code == 303
    assert any(to == "viewer@example.org" and "password was changed" in subject + body
               for to, subject, body in ready.sent)
