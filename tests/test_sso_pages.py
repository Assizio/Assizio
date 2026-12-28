"""Task S2 (docs/SSO-SPEC.md): the sign-in page and the Account page.

Black-box tests over the two templates: which sign-in buttons the policy shows, the URL-encoded
``next`` carried by the Microsoft link, the break-glass details block, the Microsoft card on the
Account page in each state, the link error message, and — per the review notes — real
render-then-submit of every form the pages render. The service and route rules themselves are
FINAL and tested in tests/test_sso_foundation.py; here we check only that the pages drive them.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AuditEvent, User
from app.platform.services import sso
from app.templating import fmt_datetime
from tests.html_query import one, text

# These tests cover password sign-in as it was before 2.18.0; the authenticator app requirement has its own
# tests (tests/test_local_mfa_foundation.py), so it is switched off here.
pytestmark = pytest.mark.usefixtures("local_mfa_off")

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
SECRET = "client~secret~value~0123456789"
OID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct horse battery staple"
BUTTON = "Sign in with Microsoft"
BREAK_GLASS_SUMMARY = "Break-glass administrator sign-in"
NO_PASSWORD_TEXT = "This account signs in with Microsoft and has no password."


def configure(app, db, **overrides) -> list[str]:
    """Save the Microsoft sign-in settings through the FINAL service, then refresh the policy."""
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


def mark_break_glass(app, db) -> User:
    """Mark the bootstrap admin break-glass (the Users page is task S3; use the service)."""
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    assert sso.set_break_glass(db, admin, True, ADMIN_EMAIL, sso.current_policy(app)) is None
    db.commit()
    return admin


def sign_in_as(client: TestClient, db, via: str = "password", **fields) -> TestClient:
    """Create a user and sign the anonymous client in as them (test-only sign-in endpoint)."""
    fields.setdefault("display_name", "Test user")
    fields.setdefault("role", "viewer")
    user = User(**fields)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}", params={"via": via})
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client


def re_sign_in(client: TestClient, db, email: str = ADMIN_EMAIL) -> str:
    """Start a fresh session for ``email``; needed after a test changes entra ids or the password,
    because the session's credential stamp then no longer matches the account."""
    user = db.query(User).filter_by(email=email).one()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client.csrf_token


def link_microsoft(db, email: str = ADMIN_EMAIL) -> User:
    """Connect the account to the test tenant and object id, as a completed link would."""
    user = db.query(User).filter_by(email=email).one()
    user.entra_tenant_id, user.entra_object_id = TENANT, OID
    db.commit()
    return user


def hidden_fields(form: HtmlElement) -> dict[str, str]:
    """Read the submitted values from this form, decoding HTML entities once."""
    inputs = form.xpath(".//input[@type='hidden' and @name and @value]")
    fields = {field.get("name"): field.get("value") for field in inputs}
    assert len(fields) == len(inputs)
    assert fields.get("csrf_token")
    return fields


def form_for(html: str | HtmlElement, action: str) -> HtmlElement:
    """Require a single form posting to this destination."""
    doc = document_fromstring(html) if isinstance(html, str) else html
    form = one(doc.xpath("//form[@action=$url]", url=action), action)
    assert form.get("method") == "post"
    return form


def _microsoft_button(doc: HtmlElement) -> HtmlElement:
    button = one(doc.xpath("//a[starts-with(@href, '/auth/entra/start')]"), "Microsoft sign-in link")
    assert "btn" in button.classes and "secondary" not in button.classes
    assert text(button) == BUTTON
    return button


def microsoft_href(html: str) -> str:
    href = _microsoft_button(document_fromstring(html)).get("href")
    assert href in html  # Keep the exact URL encoding, including the forwarded query.
    return href


def _break_glass_form(doc: HtmlElement) -> HtmlElement:
    form = form_for(doc, "/login")
    details = one(form.xpath("ancestor::details"), "break-glass disclosure")
    assert "open" not in details.attrib
    summary = one(details.xpath("./summary"), "break-glass summary")
    assert text(summary) == BREAK_GLASS_SUMMARY and form in summary.xpath("following::form")
    return form


def _microsoft_card(doc: HtmlElement) -> HtmlElement:
    return one([card for card in doc.find_class("card")
                if any(text(h) == "Microsoft account" for h in card.iter("h2"))], "Microsoft account card")


def _connected_form(doc: HtmlElement) -> HtmlElement:
    card = _microsoft_card(doc)
    badge = one(card.find_class("badge"), "Microsoft status")
    assert "ok" in badge.classes and text(badge) == "Connected"
    form = form_for(doc, "/account/entra/unlink")
    assert form in card.iter("form")
    return form


def login_with_rendered_form(client: TestClient, email: str, password: str, params: dict | None = None):
    """Render /login, submit the form it rendered, and return the response."""
    page = client.get("/login", params=params or None)
    assert page.status_code == 200
    fields = hidden_fields(form_for(page.text, "/login"))
    assert {"csrf_token", "next"} <= set(fields)
    return client.post("/login", data={**fields, "email": email, "password": password})


# ------------------------------------------------------------------ the sign-in page
def test_microsoft_button_follows_the_policy(client, app, db):
    page = client.get("/login").text
    assert BUTTON not in page and "/auth/entra/start" not in page
    assert configure(app, db) == []
    page = client.get("/login").text
    assert microsoft_href(page) == "/auth/entra/start"
    assert configure(app, db, enabled=None, client_secret="") == []
    assert BUTTON not in client.get("/login").text


def test_next_is_url_encoded_into_the_button(app, db, client):
    assert configure(app, db) == []
    page = client.get("/login", params={"next": "/assets?q=x&q=2"}).text
    assert microsoft_href(page) == "/auth/entra/start?next=/assets%3Fq%3Dx%26q%3D2"


def test_the_button_carries_no_next_query_when_there_is_none(app, db, client):
    assert configure(app, db) == []
    assert microsoft_href(client.get("/login").text) == "/auth/entra/start"


def test_the_button_is_a_link_not_a_post_form(app, db, client):
    assert configure(app, db) == []
    page = client.get("/login").text
    assert microsoft_href(page) == "/auth/entra/start"
    assert not document_fromstring(page).xpath("//*[@action='/auth/entra/start' or @formaction='/auth/entra/start']")


def test_both_methods_show_with_the_microsoft_button_first(app, db, client):
    assert configure(app, db) == []
    page = client.get("/login").text
    doc = document_fromstring(page)
    button = _microsoft_button(doc)
    separator = one(doc.find_class("login-or"), "sign-in separator")
    form = form_for(doc, "/login")
    assert text(separator) == "or"
    assert separator in button.xpath("following::*") and form in separator.xpath("following::form")
    assert not doc.xpath("//details")
    assert "csrf_token" in hidden_fields(form)


def test_password_form_moves_into_a_details_block_when_switched_off(app, db, client):
    mark_break_glass(app, db)
    assert configure(app, db, password_sign_in=None) == []
    page = client.get("/login").text
    doc = document_fromstring(page)
    _break_glass_form(doc)
    assert not doc.xpath("//text()[normalize-space(.)='or']")


def test_only_the_microsoft_button_shows_when_password_sign_in_is_off(app, db, client):
    mark_break_glass(app, db)
    assert configure(app, db, password_sign_in=None) == []
    page = client.get("/login").text
    doc = document_fromstring(page)
    assert _microsoft_button(doc).get("href") == "/auth/entra/start"
    assert doc.xpath("//*[@action='/login']") == [_break_glass_form(doc)]


def test_password_form_still_submits_when_password_sign_in_is_on(client):
    response = login_with_rendered_form(client, ADMIN_EMAIL, ADMIN_PASSWORD, {"next": "/assets"})
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/assets"


def test_password_form_still_submits_inside_the_details_block(app, db, client):
    mark_break_glass(app, db)
    assert configure(app, db, password_sign_in=None) == []
    page = client.get("/login").text
    _break_glass_form(document_fromstring(page))
    response = login_with_rendered_form(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"


def test_a_failed_sign_in_keeps_the_next_value_in_the_button(app, db, client):
    assert configure(app, db) == []
    fields = hidden_fields(form_for(client.get("/login").text, "/login"))
    page = client.post("/login", data={"csrf_token": fields["csrf_token"],
                                       "email": ADMIN_EMAIL, "password": "wrong password here",
                                       "next": "/assets?tag=HW-000001"}).text
    assert "Incorrect email or password." in page
    assert microsoft_href(page) == "/auth/entra/start?next=/assets%3Ftag%3DHW-000001"


# ------------------------------------------------------------------ the Account page
def test_account_card_shows_connected_and_a_disconnect_form(app, db, admin_client):
    configure(app, db)
    link_microsoft(db)
    re_sign_in(admin_client, db)  # the entra ids changed the credential stamp
    page = admin_client.get("/account").text
    doc = document_fromstring(page)
    form = _connected_form(doc)
    assert "csrf_token" in hidden_fields(form)
    assert form.get("data-confirm") == "Disconnect your Microsoft account?"
    assert text(one(form.xpath(".//button[@type='submit']"), "disconnect button")) == "Disconnect"
    assert not doc.xpath("//*[@action='/auth/entra/link' or @formaction='/auth/entra/link']")


def test_account_card_offers_to_connect_when_microsoft_sign_in_is_on(app, db, admin_client):
    assert configure(app, db) == []
    page = admin_client.get("/account").text
    doc = document_fromstring(page)
    card = _microsoft_card(doc)
    assert text(one(card.find_class("badge"), "Microsoft status")) == "Not connected"
    assert not any(text(node).endswith("Connected") for node in doc.iter("span"))
    assert not any(text(badge) == "Connected" for badge in doc.find_class("badge"))
    form = form_for(doc, "/auth/entra/link")
    assert form in card.iter("form") and "csrf_token" in hidden_fields(form)
    assert text(one(form.xpath(".//button[@type='submit']"), "connect button")) == "Connect Microsoft account"
    assert not doc.xpath("//*[@action='/account/entra/unlink' or @formaction='/account/entra/unlink']")


def test_account_card_says_microsoft_sign_in_is_off(admin_client):
    page = admin_client.get("/account").text
    assert "Microsoft sign-in is not switched on." in page
    assert "/auth/entra" not in page


def test_the_link_error_from_a_failed_connection_is_shown(admin_client):
    page = admin_client.get("/account", params={"sso_error": "taken"}).text
    card = _microsoft_card(document_fromstring(page))
    assert text(one(card.find_class("errors"), "link error")) == sso.ERROR_CODES["taken"]


def test_an_unknown_link_error_code_shows_nothing(admin_client):
    page = admin_client.get("/account", params={"sso_error": "who-knows"}).text
    assert not document_fromstring(page).find_class("errors")
    nasty = admin_client.get("/account", params={"sso_error": "<script>alert(1)</script>"}).text
    assert not document_fromstring(nasty).find_class("errors") and "alert(1)" not in nasty


def test_the_connect_form_carries_the_session_csrf_token(app, db, admin_client):
    assert configure(app, db) == []
    page = admin_client.get("/account").text
    assert hidden_fields(form_for(page, "/auth/entra/link"))["csrf_token"] == admin_client.csrf_token


def test_the_disconnect_form_carries_the_session_csrf_token(app, db, admin_client):
    configure(app, db)
    link_microsoft(db)
    re_sign_in(admin_client, db)
    page = admin_client.get("/account").text
    assert hidden_fields(form_for(page, "/account/entra/unlink"))["csrf_token"] == admin_client.csrf_token


def test_disconnecting_from_the_rendered_form_disconnects_the_account(app, db, admin_client):
    configure(app, db)
    link_microsoft(db)
    re_sign_in(admin_client, db)
    page = admin_client.get("/account")
    assert page.status_code == 200
    response = admin_client.post("/account/entra/unlink",
                                 data=hidden_fields(form_for(page.text, "/account/entra/unlink")))
    assert response.status_code == 303 and response.headers["location"] == "/account"
    db.expire_all()
    assert db.query(User).filter_by(email=ADMIN_EMAIL).one().entra_object_id is None
    assert "entra_unlink" in [e.action for e in db.query(AuditEvent).all()]
    assert "Your Microsoft account is disconnected." in admin_client.get("/account").text


def test_the_change_password_form_is_hidden_for_an_account_with_no_password(app, db, client):
    """An account created by a first Microsoft sign-in has no password to change."""
    assert configure(app, db) == []
    viewer = sign_in_as(client, db, via="entra", email="entra.viewer@example.org", password_hash=None,
                        entra_tenant_id=TENANT, entra_object_id=OID)
    page = viewer.get("/account")
    assert page.status_code == 200, page.text
    html = page.text
    doc = document_fromstring(html)
    assert NO_PASSWORD_TEXT in html
    assert not doc.xpath("//*[@action='/account/password' or @formaction='/account/password']")
    _connected_form(doc)


def test_the_change_password_form_stays_for_an_account_with_a_password(admin_client):
    page = admin_client.get("/account").text
    form = form_for(page, "/account/password")
    current = one(form.xpath(".//input[@name='current_password']"), "current password")
    assert current.get("id") == "current_password" and current.get("autocomplete") == "current-password"
    assert NO_PASSWORD_TEXT not in page


def test_last_sign_in_shows_only_when_it_is_set(app, db, admin_client):
    page = admin_client.get("/account").text
    assert "Last sign-in" not in page
    from datetime import datetime

    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    admin.last_sign_in_at = datetime(2026, 11, 18, 9, 30)
    db.commit()
    page = admin_client.get("/account").text
    assert "Last sign-in" in page and fmt_datetime(admin.last_sign_in_at) in page
    assert "18 Nov 2026 09:30 UTC" in page


def test_an_entra_account_with_no_password_still_shows_the_disconnect_form(app, db, client):
    assert configure(app, db) == []
    user = User(email="entra.admin@example.org", display_name="Entra", role="viewer",
                password_hash=None, entra_tenant_id=TENANT, entra_object_id=OID)
    db.add(user)
    db.commit()
    r = client.post(f"/test/sign-in/{user.id}", params={"via": "entra"})
    assert r.status_code == 200
    page = client.get("/account").text
    assert NO_PASSWORD_TEXT in page
    _connected_form(document_fromstring(page))
