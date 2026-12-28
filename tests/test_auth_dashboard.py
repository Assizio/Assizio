"""Route tests: sign in/out, the account page, the dashboard and response headers."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AuditEvent, SignInAccount, User
from app.security import verify_password
from tests.html_query import one

# These tests cover password sign-in as it was before 2.18.0; the authenticator app requirement has its own
# tests (tests/test_local_mfa_foundation.py), so it is switched off here.
pytestmark = pytest.mark.usefixtures("local_mfa_off")

ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct horse battery staple"
NEW_PASSWORD = "fresh password 9x"  # 17 characters, not in the common list
LOGIN_ERROR = "Incorrect email or password."


def post_input(html: str, action: str, name: str) -> HtmlElement:
    """Find a single enabled input belonging to the intended POST form."""
    doc = document_fromstring(html)
    forms = doc.xpath("//form[@action=$action]", action=action)
    form = one([f for f in forms if f.get("method", "").lower() == "post"], "POST form")
    field = one(form.xpath(".//input[@name=$name]", name=name), f"{name} input")
    assert "form" not in field.attrib or field.get("form") == form.get("id")
    assert not field.xpath("ancestor-or-self::*[@disabled]")
    return field


def csrf_from(html: str, action: str) -> str:
    field = post_input(html, action, "csrf_token")
    assert field.get("type") == "hidden"
    value = field.get("value")
    assert value and value.strip() and '"' not in value
    return value


def login_form(client: TestClient, **params: str) -> str:
    """Open /login and return the CSRF token of the rendered form."""
    return csrf_from(client.get("/login", params=params or None).text, "/login")


def do_login(client: TestClient, token: str, email: str, password: str, next_url: str = ""):
    """POST the sign-in form."""
    return client.post(
        "/login",
        data={"email": email, "password": password, "next": next_url, "csrf_token": token},
    )


def change_password(client: TestClient, token: str, current: str, new: str, confirm: str):
    """POST the change-password form."""
    return client.post(
        "/account/password",
        data={
            "csrf_token": token,
            "current_password": current,
            "new_password": new,
            "confirm_password": confirm,
        },
    )


@pytest.fixture()
def viewer_client(client: TestClient, db) -> TestClient:
    """A signed-in viewer-role user (no local password)."""
    viewer = User(email="viewer@example.test", display_name="Vera Viewer", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    response = client.post(f"/test/sign-in/{viewer.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]  # type: ignore[attr-defined]
    return client


# ------------------------------------------------------------------- login

def test_login_success_redirects_to_next(client, db):
    token = login_form(client, **{"next": "/assets"})
    response = do_login(client, token, ADMIN_EMAIL, ADMIN_PASSWORD, next_url="/assets")
    assert response.status_code == 303
    assert response.headers["location"] == "/assets"
    # the session is signed in now
    assert client.get("/").status_code == 200
    events = db.query(AuditEvent).filter_by(action="login").all()
    assert [event.actor for event in events] == [ADMIN_EMAIL]
    assert events[0].entity_type == "user"
    assert events[0].entity_id is not None


def test_login_failure_shows_generic_message_for_every_failure(client, db):
    token = login_form(client)
    wrong_password = do_login(client, token, ADMIN_EMAIL, "nope nope nope")
    assert wrong_password.status_code == 200
    assert LOGIN_ERROR in wrong_password.text
    unknown_user = do_login(client, token, "ghost@example.test", "nope nope nope")
    assert unknown_user.status_code == 200
    assert LOGIN_ERROR in unknown_user.text
    failed = db.query(AuditEvent).filter_by(action="login_failed").order_by(AuditEvent.id).all()
    assert [event.actor for event in failed] == [ADMIN_EMAIL, "ghost@example.test"]
    assert db.query(AuditEvent).filter_by(action="login").count() == 0
    # no session was started
    assert client.get("/").status_code == 303


def test_lockout_after_five_failures_rejects_the_correct_password(client, db):
    token = login_form(client)
    for _ in range(5):
        response = do_login(client, token, ADMIN_EMAIL, "wrong password 1")
        assert response.status_code == 200
        assert LOGIN_ERROR in response.text
    locked_until = db.query(SignInAccount.locked_until).join(User, User.id == SignInAccount.person_id).filter(
        User.email == ADMIN_EMAIL).scalar()
    assert locked_until is not None
    correct = do_login(client, token, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert correct.status_code == 200
    assert LOGIN_ERROR in correct.text
    assert db.query(AuditEvent).filter_by(action="login").count() == 0


@pytest.mark.parametrize(
    "next_url",
    ["//evil.example", "https://evil.example", "/\\evil.example", "javascript:alert(1)"],
)
def test_open_redirect_rejected(client, next_url):
    token = login_form(client)
    response = do_login(client, token, ADMIN_EMAIL, ADMIN_PASSWORD, next_url=next_url)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


# ------------------------------------------------------------------ logout

def test_logout_without_csrf_is_rejected(admin_client):
    response = admin_client.post("/logout")
    assert response.status_code == 403


def test_logout_with_csrf_clears_the_session(admin_client):
    token = csrf_from(admin_client.get("/account").text, "/logout")
    response = admin_client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    # the session is gone: the dashboard redirects to sign-in again
    assert admin_client.get("/").status_code == 303


# ----------------------------------------------------------- access control

def test_unauthenticated_dashboard_redirects_to_login(client):
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_unauthenticated_redirect_keeps_path_and_query(client):
    response = client.get("/account", params={"tab": "a b"})
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Faccount%3Ftab%3Da%2Bb"


def test_error_pages_keep_their_status_code(admin_client):
    forbidden = admin_client.post("/logout")
    assert forbidden.status_code == 403
    assert "Invalid or missing CSRF token" in forbidden.text
    missing = admin_client.get("/no-such-page")
    assert missing.status_code == 404
    assert "/static/brand/assizio-lockup-light.svg" in missing.text
    assert "branding.css?v=" in missing.text
    assert "Content-Security-Policy" in missing.headers


def test_viewer_can_get_the_dashboard(viewer_client):
    response = viewer_client.get("/")
    assert response.status_code == 200


# ----------------------------------------------------------- password change

def test_password_change_requires_current_password(admin_client, db):
    token = csrf_from(admin_client.get("/account").text, "/account/password")
    response = change_password(admin_client, token, "not the current one", NEW_PASSWORD, NEW_PASSWORD)
    assert response.status_code == 200
    assert "current password is incorrect" in response.text
    stored = db.query(SignInAccount.password_hash).join(User, User.id == SignInAccount.person_id).filter(
        User.email == ADMIN_EMAIL).scalar()
    assert verify_password(ADMIN_PASSWORD, stored)


def test_password_change_requires_twelve_characters(admin_client):
    token = csrf_from(admin_client.get("/account").text, "/account/password")
    response = change_password(admin_client, token, ADMIN_PASSWORD, "short", "short")
    assert response.status_code == 200
    assert "at least 12 characters" in response.text.lower()


def test_password_change_must_match_confirmation(admin_client):
    token = csrf_from(admin_client.get("/account").text, "/account/password")
    response = change_password(admin_client, token, ADMIN_PASSWORD, NEW_PASSWORD, NEW_PASSWORD + "x")
    assert response.status_code == 200
    assert "do not match" in response.text


def test_password_change_success_allows_relogin(admin_client, client, db):
    token = csrf_from(admin_client.get("/account").text, "/account/password")
    response = change_password(admin_client, token, ADMIN_PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
    assert response.status_code == 303
    assert response.headers["location"] == "/account"
    assert "Your password has been changed." in admin_client.get("/account").text
    event = db.query(AuditEvent).filter_by(action="password_change").one()
    assert event.actor == ADMIN_EMAIL
    assert event.entity_type == "user"
    # the old password no longer works; the new one does
    fresh_token = login_form(client)
    old = do_login(client, fresh_token, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert LOGIN_ERROR in old.text
    new = do_login(client, fresh_token, ADMIN_EMAIL, NEW_PASSWORD)
    assert new.status_code == 303
    assert new.headers["location"] == "/"


# ---------------------------------------------------------------- dashboard

def test_dashboard_page_for_admin(admin_client):
    response = admin_client.get("/")
    assert response.status_code == 200
    assert "/static/brand/assizio-lockup-light.svg" in response.text
    assert "branding.css?v=" in response.text
    assert "Assizio" in response.text
    assert "Version " in response.text


def test_dashboard_tiles_link_to_filtered_asset_lists(admin_client, make_asset):
    make_asset(name="Tile check")
    response = admin_client.get("/")
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    stats = doc.find_class("stat")
    assert all("bad" not in tile.classes for tile in stats)  # expired and overdue are warnings (2.24.0)

    def tile(href: str) -> HtmlElement:
        return one([node for node in stats if node.tag == "a" and node.get("href") == href], href)

    tile("/assets?filter=no_owner")
    assert "warn" in tile("/assets?filter=warranty_expired").classes
    assert "warn" in tile("/assets?filter=eol_due").classes


# --------------------------------------------------------------- security

def test_every_response_has_content_security_policy(admin_client, client):
    responses = [
        client.get("/login"),
        client.get("/"),  # anonymous: 303 redirect to sign-in
        admin_client.get("/"),
        admin_client.get("/account"),
        admin_client.post("/logout"),  # 403 error page (no CSRF token)
    ]
    for response in responses:
        assert "Content-Security-Policy" in response.headers
