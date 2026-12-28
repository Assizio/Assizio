"""Tests for the authenticator app pages (2.18.0): the Admin, Sign-in and Users additions, the Account
links, the Account, Authenticator app page, the sign-in code and enrolment pages, and the help section.

All black-box through the TestClient: the rendered pages, the forms they post, the role rules on the
requirement form, escaping and the csrf tokens.
"""
from __future__ import annotations

import re
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.models import User, utcnow
from app.platform.services import app_settings, local_mfa, sso, totp
from tests.html_query import one, text
from tests.test_local_mfa_foundation import _assert_qr, _csrf, _form_token, _labelled_input, _post_form, _post_forms

ADMIN = "admin@example.test"
PASSWORD = "correct horse battery staple"
_KEY_RE = re.compile(r"((?:[A-Z2-7]{4} ){7}[A-Z2-7]{4})")
_CODE_RE = re.compile(r"[A-Z2-7]{4}-[A-Z2-7]{5}-[A-Z2-7]{5}")


# ------------------------------------------------------------------ helpers
def _set_mode(app, db, mode):
    raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
    app_settings.set(db, sso.SETTINGS_KEY, {**sso.DEFAULTS, **raw, "local_mfa": mode}, "tests")
    db.commit()
    sso.refresh_policy(app, db)


def _user(db, email="viewer@example.org", role="viewer", password="viewer password 123", **kw):
    user = User(email=email, display_name=kw.pop("display_name", email.split("@")[0]), role=role,
                is_active=True, password_hash=security.hash_password(password), **kw)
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


def _role_client(app, user) -> tuple[TestClient, str]:
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return c, token


def _key(page_text: str) -> bytes:
    return totp.from_base32(_KEY_RE.search(page_text).group(1).replace(" ", ""))


def _fmt(dt) -> str:
    return dt.strftime("%d %b %Y %H:%M UTC").lstrip("0")


def _assert_mode(page: str, selected: str) -> None:
    form = _post_form(page, "/admin/sign-in/local-mfa")
    radios = form.xpath(".//input[@name='local_mfa']")
    assert len(radios) == 3 and radios == form.xpath("//input[@name='local_mfa']")
    for mode, label in [("off", "Off"), ("admins", "Required for admins"), ("everyone", "Required for everyone")]:
        radio = one([r for r in radios if r.get("value") == mode], mode)
        assert radio.get("type") == "radio" and radio.get("id") and "disabled" not in radio.attrib
        assert form.xpath("//*[@id=$id]", id=radio.get("id")) == [radio], mode
        assert text(one(form.xpath(".//label[@for=$id]", id=radio.get("id")), mode)) == label
        checked = form.xpath("//input[@value=$mode and @checked]", mode=mode)
        assert checked == ([radio] if mode == selected else []), mode


def _assert_account_link(page: str, label: str) -> None:
    links = document_fromstring(page).xpath("//a[@href='/account/mfa']")
    assert any(text(link) == label for link in links)


def _badges(doc, label):
    # Include stray spans in the page-wide count even if they lose their badge class.
    badges = [node for node in doc.xpath("//*") if "badge" in node.classes and text(node) == label]
    return badges + [s for s in doc.iter("span") if text(s) == label and s not in badges
                     and not any(parent in badges for parent in s.iterancestors())]


def _user_cell(doc, user_id, heading):
    table = one([t for t in doc.iter("table") if "users" in t.classes], "users table")
    row = one(table.xpath("./tbody/tr[td//a[@href=$url]]", url=f"/people/{user_id}"), "user row")
    headings = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert headings.count(heading) == 1 and len(row.findall("td")) == len(headings)
    return row.findall("td")[headings.index(heading)]


# ------------------------------------------------------------------ Admin, Sign-in section
EDIT = "/admin/sign-in/local-mfa/edit"

def test_sign_in_page_has_the_authenticator_section(admin_client):
    page = admin_client.get("/admin/sign-in")
    assert page.status_code == 200
    assert "Authenticator app for password sign-in" in page.text
    assert "For people who sign in with a password. Microsoft sign-ins keep their own multi-factor check." in page.text


def test_sign_in_page_shows_the_three_modes_with_the_current_one_checked(admin_client):
    page = admin_client.get(EDIT)
    _assert_mode(page.text, "admins")


def test_sign_in_page_saves_a_mode_through_the_form(app, db, admin_client):
    page = admin_client.get(EDIT)
    saved = admin_client.post("/admin/sign-in/local-mfa",
                              data={"csrf_token": _csrf(page.text, "/admin/sign-in/local-mfa"), "local_mfa": "off"})
    assert saved.status_code == 303
    assert sso.current_policy(app).local_mfa == "off"
    again = admin_client.get(EDIT)
    _assert_mode(again.text, "off")


def test_sign_in_page_refuses_to_lock_the_admin_out(app, db, admin_client):
    _set_mode(app, db, "off")
    page = admin_client.get(EDIT)
    refused = admin_client.post("/admin/sign-in/local-mfa",
                                data={"csrf_token": _csrf(page.text, "/admin/sign-in/local-mfa"), "local_mfa": "admins"})
    assert refused.status_code == 200
    assert document_fromstring(refused.text).xpath("//a[@href='/admin/sign-in' and normalize-space()='Cancel']")
    alerts = document_fromstring(refused.text).xpath("//*[@role='alert']")
    assert any("Set up your own authenticator app under Account first" in text(alert) for alert in alerts)
    assert sso.current_policy(app).local_mfa == "off"
    _assert_mode(refused.text, "admins")  # the page keeps the submitted choice


def test_sign_in_page_shows_the_help_line_when_the_admin_has_no_app(admin_client):
    page = admin_client.get("/admin/sign-in")
    assert "Set up your own authenticator app under" in page.text
    assert "before requiring one for admins" in page.text
    _assert_account_link(page.text, "Account")


def test_sign_in_page_hides_the_help_line_when_the_admin_has_an_app(app, db, admin_client):
    admin = _admin(db)
    _enrol(app, db, admin)
    admin_client.post(f"/test/sign-in/{admin.id}")  # the new stamp ended the old session
    page = admin_client.get("/admin/sign-in")
    assert page.status_code == 200
    assert "before requiring one for admins" not in page.text
    assert "Authenticator app for password sign-in" in page.text


def test_sign_in_page_shows_the_encryption_key_notice_only_without_the_key(app, db, admin_client, monkeypatch):
    page = admin_client.get("/admin/sign-in")
    assert "ENCRYPTION_KEY is not set" not in page.text
    blank = app.state.settings.__class__(**{**app.state.settings.__dict__, "encryption_key": ""})
    monkeypatch.setattr(app.state, "settings", blank)
    without = admin_client.get("/admin/sign-in")
    assert "ENCRYPTION_KEY is not set, so authenticator apps cannot be used and the requirement is not applied." \
        in without.text


def test_viewer_cannot_save_the_requirement(app, db):
    c, token = _role_client(app, _user(db))
    response = c.post("/admin/sign-in/local-mfa", data={"csrf_token": token, "local_mfa": "off"})
    assert response.status_code == 403


def test_editor_cannot_save_the_requirement(app, db):
    c, token = _role_client(app, _user(db, "editor@example.org", role="editor"))
    response = c.post("/admin/sign-in/local-mfa", data={"csrf_token": token, "local_mfa": "off"})
    assert response.status_code == 403


def test_anonymous_callers_are_redirected_from_the_requirement_form(client, db):
    token = _csrf(client.get("/login").text, "/login")
    response = client.post("/admin/sign-in/local-mfa", data={"csrf_token": token, "local_mfa": "off"})
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


# ------------------------------------------------------------------ Users edit page
def test_user_form_edit_shows_not_set_up(admin_client, db):
    viewer = _user(db)
    page = admin_client.get(f"/admin/users/{viewer.id}/edit")
    assert page.status_code == 200
    assert "Not set up." in page.text
    assert "Set up on" not in page.text


def test_user_form_new_page_has_no_authenticator_section(admin_client):
    page = admin_client.get("/admin/users/new")
    assert page.status_code == 200
    assert "Authenticator app" not in page.text
    assert "/mfa/remove" not in page.text


def test_user_form_edit_shows_the_set_up_date(app, db, admin_client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    db.refresh(viewer)
    page = admin_client.get(f"/admin/users/{viewer.id}/edit")
    assert f"Set up on {_fmt(viewer.mfa_enabled_at)}." in page.text
    assert "Not set up." not in page.text


def test_user_form_edit_shows_the_remove_form_for_another_person(app, db, admin_client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    page = admin_client.get(f"/admin/users/{viewer.id}/edit")
    form = _post_form(page.text, f"/admin/users/{viewer.id}/mfa/remove")
    assert any(text(button) == "Remove the app" for button in form.iter("button"))
    assert "data-confirm=\"Remove this person's authenticator app?" in page.text
    assert _form_token(form)


def test_user_form_edit_hides_the_remove_form_for_yourself_and_links_to_account(app, db, admin_client):
    admin = _admin(db)
    _enrol(app, db, admin)
    admin_client.post(f"/test/sign-in/{admin.id}")  # the new stamp ended the old session
    page = admin_client.get(f"/admin/users/{admin.id}/edit")
    assert page.status_code == 200
    assert "/mfa/remove" not in page.text
    assert "Manage your own app under" in page.text
    assert "Account, Authenticator app" in page.text
    _assert_account_link(page.text, "Account, Authenticator app")


def test_user_form_edit_shows_the_locked_line_after_100_wrong_codes(app, db, admin_client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    viewer.mfa_failures = local_mfa.MAX_FAILURES
    db.commit()
    page = admin_client.get(f"/admin/users/{viewer.id}/edit")
    assert "Locked after too many wrong codes. Use Unlock on the Users page." in page.text


def test_user_form_edit_shows_no_locked_line_below_100(app, db, admin_client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    viewer.mfa_failures = local_mfa.MAX_FAILURES - 1
    db.commit()
    page = admin_client.get(f"/admin/users/{viewer.id}/edit")
    assert "Locked after too many wrong codes" not in page.text
    assert "Set up on" in page.text


# ------------------------------------------------------------------ Users list
def test_users_list_badges_people_who_have_an_app(app, db, admin_client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    page = admin_client.get("/admin/users?columns=name,local")  # DDR-020: Local sign-in is hidden by default
    doc = document_fromstring(page.text)
    badge = one(_badges(doc, "App"), "App badge on the page")
    assert "badge" in badge.classes and badge in _user_cell(doc, viewer.id, "Local sign-in").iterdescendants()


def test_users_list_shows_unlock_for_a_wrong_code_lock(app, db, admin_client):
    viewer = _user(db)
    viewer.mfa_failures = local_mfa.MAX_FAILURES
    db.commit()
    page = admin_client.get("/admin/users?columns=name,locked,actions")  # DDR-020: Locked is hidden by default
    assert f"/admin/users/{viewer.id}/unlock" in page.text
    cell = _user_cell(document_fromstring(page.text), viewer.id, "Locked")
    assert any("badge" in node.classes and text(node) == "App locked" for node in cell.xpath(".//*"))
    assert cell.xpath(".//form[@method='post' and @action=$url]", url=f"/admin/users/{viewer.id}/unlock")


def test_users_list_shows_unlock_for_a_time_lock_too(admin_client, db):
    viewer = _user(db)
    viewer.locked_until = utcnow() + timedelta(minutes=10)
    db.commit()
    page = admin_client.get("/admin/users?columns=name,locked,actions")  # DDR-020: Locked is hidden by default
    assert f"/admin/users/{viewer.id}/unlock" in page.text
    assert "Locked until" in page.text


def test_users_list_hides_the_badge_and_unlock_without_app_or_failures(admin_client, db):
    viewer = _user(db)
    page = admin_client.get("/admin/users")
    assert not _badges(document_fromstring(page.text), "App")
    assert f"/admin/users/{viewer.id}/unlock" not in page.text


# ------------------------------------------------------------------ Account page and page
def test_account_page_links_to_the_authenticator_app_page(admin_client):
    page = admin_client.get("/account")
    assert page.status_code == 200
    assert "Authenticator app" in page.text
    assert "Use an authenticator app for a second step when you sign in with a password." in page.text
    _assert_account_link(page.text, "Authenticator app")


def test_account_mfa_without_an_app_shows_the_qr_the_key_and_the_setup_form(app, db):
    viewer = _user(db)
    c, _token = _role_client(app, viewer)
    page = c.get("/account/mfa")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    _assert_qr(page.text)
    assert _KEY_RE.search(page.text)
    assert _csrf(page.text, "/account/mfa/setup")
    assert "Authenticator app" in page.text


def test_account_mfa_setup_shows_ten_codes_and_a_download_form(app, db):
    viewer = _user(db)
    c, token = _role_client(app, viewer)
    shown = c.get("/account/mfa")
    secret = _key(shown.text)
    done = c.post("/account/mfa/setup", data={"csrf_token": _csrf(shown.text, "/account/mfa/setup"),
                                              "code": _now_code(secret), "password": "viewer password 123"})
    assert done.status_code == 200
    assert done.headers["cache-control"] == "no-store"
    codes = set(_CODE_RE.findall(done.text))
    assert len(codes) == 10
    form = _post_form(done.text, "/account/mfa/codes.txt")
    fields = form.xpath(".//input[@name='codes']")
    assert fields == form.xpath("//input[@name='codes']") and len(fields) == 10
    assert all(field.get("type") == "hidden" and "disabled" not in field.attrib for field in fields)
    assert all("form" not in field.attrib or field.get("form") == form.get("id") for field in fields)
    posted = [field.get("value") for field in fields]
    assert set(posted) == codes


def test_account_mfa_with_an_app_shows_the_date_the_remaining_count_and_the_two_forms(app, db):
    viewer = _user(db)
    _secret, codes = _enrol(app, db, viewer)
    assert local_mfa.check(db, app, viewer, codes[0]).ok  # one used, so nine remain
    db.refresh(viewer)
    c, _token = _role_client(app, viewer)
    page = c.get("/account/mfa")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "data:image/svg+xml" not in page.text  # the key is never shown again
    assert _fmt(viewer.mfa_enabled_at) in page.text
    assert str(local_mfa.remaining_codes(db, viewer)) in page.text
    _post_form(page.text, "/account/mfa/codes")
    _post_form(page.text, "/account/mfa/remove")


def test_account_mfa_hides_the_remove_form_when_the_requirement_covers_the_person(app, db):
    viewer = _user(db)
    _enrol(app, db, viewer)
    _set_mode(app, db, "everyone")
    c, _token = _role_client(app, viewer)
    page = c.get("/account/mfa")
    assert page.status_code == 200
    assert 'action="/account/mfa/remove"' not in page.text
    assert not document_fromstring(page.text).xpath(
        "//*[@action='/account/mfa/remove' or @formaction='/account/mfa/remove']")
    _post_form(page.text, "/account/mfa/codes")


def test_account_mfa_shows_the_remove_form_when_the_requirement_does_not_cover_them(app, db):
    viewer = _user(db)
    _enrol(app, db, viewer)
    _set_mode(app, db, "off")
    c, _token = _role_client(app, viewer)
    page = c.get("/account/mfa")
    assert page.status_code == 200
    _post_form(page.text, "/account/mfa/remove")


# ------------------------------------------------------------------ the half-signed-in code and enrol pages
def test_login_code_page_renders_for_a_half_signed_in_session(app, db, client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    assert _password_sign_in(client, viewer.email, "viewer password 123").headers["location"] == "/login/code"
    page = client.get("/login/code")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "code" in text(one(document_fromstring(page.text).xpath("//h1"), "heading")).casefold()
    _labelled_input(_post_form(page.text, "/login/code"), "code", "text", "Code")
    assert viewer.email in page.text


def test_login_code_page_redirects_to_login_without_a_pending_session(client, db):
    response = client.get("/login/code")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_enrol_page_renders_for_a_half_signed_in_session(app, db, client):
    assert _password_sign_in(client, ADMIN, PASSWORD).headers["location"] == "/login/enrol"
    page = client.get("/login/enrol")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "authenticator" in text(one(document_fromstring(page.text).xpath("//h1"), "heading")).casefold()
    _assert_qr(page.text)
    assert _KEY_RE.search(page.text)
    _labelled_input(_post_form(page.text, "/login/enrol"), "code", "text", "Code from the app")
    assert ADMIN in page.text


def test_login_enrol_page_redirects_to_login_without_a_pending_session(client, db):
    response = client.get("/login/enrol")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


# ------------------------------------------------------------------ escaping
def test_script_in_a_display_name_is_escaped_on_the_edit_page(admin_client, db):
    person = _user(db, "naughty@example.org", display_name="<script>alert(1)</script>")
    page = admin_client.get(f"/admin/users/{person.id}/edit")
    assert page.status_code == 200
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


def test_script_in_an_email_is_escaped_on_the_code_page(app, db, client):
    tricky = "a<script>b@example.test"
    viewer = _user(db, tricky)
    _enrol(app, db, viewer)
    assert _password_sign_in(client, tricky, "viewer password 123").headers["location"] == "/login/code"
    page = client.get("/login/code")
    assert page.status_code == 200
    assert "a&lt;script&gt;b@example.test" in page.text
    assert "<script>" not in page.text


# ------------------------------------------------------------------ csrf on every POST form
@pytest.mark.parametrize("which", ["sign-in", "user-edit", "account-mfa", "login-code", "login-enrol"])
def test_every_post_form_carries_a_csrf_token(app, db, client, admin_client, which):
    if which == "sign-in":
        page = admin_client.get("/admin/sign-in")
    elif which == "user-edit":
        page = admin_client.get(f"/admin/users/{_user(db).id}/edit")
    elif which == "account-mfa":
        c, _token = _role_client(app, _user(db))
        page = c.get("/account/mfa")
    elif which == "login-code":
        viewer = _user(db, "codeuser@example.org")
        _enrol(app, db, viewer)
        _password_sign_in(client, viewer.email, "viewer password 123")
        page = client.get("/login/code")
    else:
        assert _password_sign_in(client, ADMIN, PASSWORD).headers["location"] == "/login/enrol"
        page = client.get("/login/enrol")
    assert page.status_code == 200
    forms = _post_forms(page.text)
    assert forms, which
    for form in forms:
        assert _form_token(form), which


# ------------------------------------------------------------------ help
def test_help_page_names_the_four_authenticator_apps(admin_client):
    page = admin_client.get("/help/signing-in")
    assert page.status_code == 200
    assert any(text(h) == "Authenticator app" for h in document_fromstring(page.text).iter("h2"))
    for name in ("Microsoft Authenticator", "Google Authenticator", "Keeper", "1Password"):
        assert name in page.text


def test_help_page_explains_the_requirement_the_recovery_codes_and_the_lock(admin_client):
    page = admin_client.get("/help/signing-in")
    assert "recovery codes" in page.text
    assert "100 wrong codes" in page.text
    assert "Unlock" in page.text
    assert "off" in page.text and "everyone" in page.text
    body = text(document_fromstring(page.text).xpath("//main[@id='main']")[0])
    assert "Settings, People and sign-in, Sign-in" in body  # #893: the current menu names
    assert "Account, Authenticator app" in body
    assert "unless your account has to use one" in body  # #891


def test_help_page_sends_a_lost_authenticator_to_support_not_the_cli(admin_client, monkeypatch):
    # 3.12.0 (#179): customers do not reach the server, so the help no longer gives the CLI reset command
    monkeypatch.setenv("HOSTED_MODE", "on")
    page = admin_client.get("/help/signing-in")
    assert "mfa-reset" not in page.text
    assert "contact our support team" in page.text
    monkeypatch.delenv("HOSTED_MODE")  # #1006: without us to host it, whoever runs the server helps
    page = admin_client.get("/help/signing-in")
    assert "mfa-reset" not in page.text and "support team" not in page.text
    assert "ask the person who looks after this register's server" in page.text.replace("&#39;", "'")


# ------------------------------------------------------------------ 3.7.0 (#493): lockout through the code step, password for set-up
def test_a_right_password_does_not_clear_the_count_until_the_code_passes(app, db, client):
    viewer = _user(db)
    secret, _codes = _enrol(app, db, viewer)
    viewer.failed_logins, viewer.mfa_last_step = 3, None  # the set-up code would otherwise count as used
    db.commit()
    assert _password_sign_in(client, viewer.email, "viewer password 123").headers["location"] == "/login/code"
    db.expire_all()
    assert db.get(User, viewer.id).failed_logins == 3  # the password alone did not clear it
    page = client.get("/login/code")
    token = _csrf(page.text, "/login/code")
    done = client.post("/login/code", data={"csrf_token": token, "code": _now_code(secret)})
    assert done.status_code == 303
    db.expire_all()
    assert db.get(User, viewer.id).failed_logins == 0  # the code cleared it


def test_wrong_codes_after_the_password_still_count_and_lock(app, db, client):
    viewer = _user(db)
    _enrol(app, db, viewer)
    assert _password_sign_in(client, viewer.email, "viewer password 123").headers["location"] == "/login/code"
    token = _csrf(client.get("/login/code").text, "/login/code")
    for _ in range(security.LOCKOUT_THRESHOLD):
        client.post("/login/code", data={"csrf_token": token, "code": "000000"})
    db.expire_all()
    assert db.get(User, viewer.id).locked_until is not None
    assert _password_sign_in(client, viewer.email, "viewer password 123").status_code == 200  # refused: locked


def test_an_account_locked_after_the_password_cannot_finish_enrolling(app, db, client):
    assert _password_sign_in(client, ADMIN, PASSWORD).headers["location"] == "/login/enrol"
    token = _csrf(client.get("/login/enrol").text, "/login/enrol")
    admin = _admin(db)
    admin.locked_until = utcnow() + timedelta(minutes=10)
    db.commit()
    response = client.post("/login/enrol", data={"csrf_token": token, "code": "123456"})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    db.expire_all()
    assert _admin(db).locked_until is not None and _admin(db).mfa_enabled_at is None


def _setup_post(app, db, password):
    viewer = _user(db)
    c, _token = _role_client(app, viewer)
    shown = c.get("/account/mfa")
    secret = _key(shown.text)
    form = _post_form(shown.text, "/account/mfa/setup")
    _labelled_input(form, "password", "password", "Your password")
    data = {"csrf_token": _form_token(form), "code": _now_code(secret)}
    if password is not None:
        data["password"] = password
    return viewer, c.post("/account/mfa/setup", data=data)


@pytest.mark.parametrize("password", [None, "", "not the password"])
def test_setting_up_an_app_needs_the_account_password(app, db, password):
    viewer, done = _setup_post(app, db, password)
    assert done.status_code == 200 and "Your password is not right." in done.text
    db.expire_all()
    assert db.get(User, viewer.id).mfa_enabled_at is None


def test_a_wrong_password_at_set_up_counts_towards_the_lockout(app, db):
    viewer = _user(db)
    c, _token = _role_client(app, viewer)
    shown = c.get("/account/mfa")
    data = {"csrf_token": _csrf(shown.text, "/account/mfa/setup"),
            "code": _now_code(_key(shown.text)), "password": "wrong password"}
    for _ in range(security.LOCKOUT_THRESHOLD):
        c.post("/account/mfa/setup", data=data)
    db.expire_all()
    assert db.get(User, viewer.id).locked_until is not None


def test_an_account_with_no_password_sets_up_without_a_prompt(app, db):
    viewer = _user(db, "nopass@example.org")
    viewer.password_hash = None
    db.commit()
    c, _token = _role_client(app, viewer)
    shown = c.get("/account/mfa")
    assert 'name="password"' not in shown.text
    assert not document_fromstring(shown.text).xpath("//*[@name='password']")
    done = c.post("/account/mfa/setup", data={"csrf_token": _csrf(shown.text, "/account/mfa/setup"),
                                              "code": _now_code(_key(shown.text))})
    assert done.status_code == 200 and len(set(_CODE_RE.findall(done.text))) == 10


def test_sign_in_summary_shows_the_mode_and_the_edit_page_has_one_form(admin_client):
    page = admin_client.get("/admin/sign-in")
    doc = document_fromstring(page.text)
    assert not doc.xpath("//form[@action='/admin/sign-in/local-mfa']")
    rows = {text(r.find("dt")): text(r.find("dd")) for r in doc.find_class("settings-row")}
    assert rows["Who must use one"] == "Required for admins"
    change = one(doc.xpath("//a[@href=$url]", url=EDIT), "change link")
    assert text(change).startswith("Change authenticator app setting")
    edit = document_fromstring(admin_client.get(EDIT).text)
    forms = edit.xpath("//main//form")
    assert len(forms) == 1 and forms[0].get("action") == "/admin/sign-in/local-mfa"
    assert [text(b) for b in forms[0].xpath(".//button[@type='submit']")] == ["Save changes"]
    assert text(one(forms[0].xpath(".//a[@href='/admin/sign-in']"), "cancel")) == "Cancel"
