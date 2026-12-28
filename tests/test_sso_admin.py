"""Task S1 (docs/SSO-SPEC.md): the /admin/sign-in settings page.

Black-box tests over the admin page: role and CSRF enforcement, what the form shows
(status, redirect URI, break-glass admins, the Entra setup steps), and — most importantly —
that the client secret can be entered but never read back, from a saved page or from a
validation error re-render. The service rules themselves are FINAL and tested in
tests/test_sso_foundation.py; here we check only that the page drives them correctly.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AppSetting, User
from app.platform.services import sso
from tests.html_query import one, text

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"
SECRET= "client~secret~value~0123456789"
ADMIN_EMAIL = "admin@example.test"
PAGE = "/admin/sign-in"
EDIT = "/admin/sign-in/edit"


def _settings(doc: HtmlElement) -> HtmlElement:
    settings = one(doc.xpath("//form[@action=$url]", url=PAGE), "sign-in settings form")
    assert settings.get("method") == "post"
    return settings


def _input(settings: HtmlElement, name: str) -> HtmlElement:
    return one(settings.xpath(".//input[@name=$name]", name=name), name)


def _secret_input(page: str) -> HtmlElement:
    doc = document_fromstring(page)
    field = _input(_settings(doc), "client_secret")
    assert doc.xpath("//input[@name='client_secret']") == [field]
    assert field.get("type") == "password"
    # Keep the original exclusion of value=, including data-value on this input.
    assert not any(key.endswith("value") or "value=" in value for key, value in field.items())
    return field


def _facts(page: str) -> dict[str, str]:
    """Every settings row on the summary page as label -> value."""
    return {text(row.find("dt")): text(row.find("dd"))
            for row in document_fromstring(page).find_class("settings-row")}


def form(**overrides) -> dict[str, str]:
    """A complete valid submission; pass None for a checkbox to leave that box unticked."""
    data = {"tenant_id": TENANT, "client_id": CLIENT, "redirect_base": "https://assets.example.org",
            "client_secret": SECRET, "enabled": "on", "require_mfa": "on", "auto_create": "on",
            "password_sign_in": "on", "_checkboxes": "1"}
    data.update({k: v for k, v in overrides.items() if v is not None})
    for k in [k for k, v in overrides.items() if v is None]:
        data.pop(k, None)
    return data


def post(admin_client: TestClient, **overrides):
    """POST the settings form, with a CSRF token, as the signed-in admin."""
    return admin_client.post(PAGE, data={**form(**overrides), "csrf_token": admin_client.csrf_token})


def as_role(client: TestClient, db, role: str) -> TestClient:
    """Sign the anonymous client in as a fresh viewer/editor of that role."""
    user = User(email=f"{role}@example.test", display_name=role.capitalize(), role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def stored(db) -> sso.SsoConfig:
    """The stored settings, read fresh (the page's session committed them, not this one)."""
    db.expire_all()
    return sso.load(db)


def stored_secret(db) -> str:
    """The encrypted secret row, for checking it never reaches a page."""
    db.expire_all()
    return str(db.get(AppSetting, sso.SECRET_KEY).value)


def mark_break_glass(app, db) -> User:
    """Mark the bootstrap admin break-glass (the Users page is task S3; use the service)."""
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    assert sso.set_break_glass(db, admin, True, ADMIN_EMAIL, sso.current_policy(app)) is None
    db.commit()
    return admin


# ---------------------------------------------------------------- access control
def test_anonymous_caller_is_redirected_to_login(client):
    response = client.get(PAGE)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_only_admins_may_open_the_page(app, db, client, role):
    c = as_role(client, db, role)
    assert c.get(PAGE).status_code == 403
    assert c.get(EDIT).status_code == 403
    assert c.post(PAGE, data={**form(), "csrf_token": c.csrf_token}).status_code == 403


def test_post_needs_the_csrf_token(admin_client):
    assert admin_client.post(PAGE, data=form()).status_code == 403


# ---------------------------------------------------------------- saving
def test_save_stores_the_settings_and_refreshes_the_policy(app, db, admin_client):
    response = post(admin_client)
    assert response.status_code == 303 and response.headers["location"] == PAGE
    config = stored(db)
    assert (config.enabled, config.tenant_id, config.client_id, config.redirect_base) == (
        True, TENANT, CLIENT, "https://assets.example.org")
    assert config.has_secret is True
    assert sso.client_secret(db, app.state.settings.encryption_key) == SECRET
    assert sso.current_policy(app).sso_enabled is True


def test_success_redirects_once_and_flashes(admin_client):
    assert post(admin_client).status_code == 303
    page = admin_client.get(PAGE)
    assert page.status_code == 200
    assert "Sign-in settings saved." in page.text
    assert "Sign-in settings saved." not in admin_client.get(PAGE).text


def test_blank_secret_keeps_the_stored_one(app, db, admin_client):
    assert post(admin_client).status_code == 303
    assert post(admin_client, client_secret="").status_code == 303
    assert sso.client_secret(db, app.state.settings.encryption_key) == SECRET


def test_unticked_boxes_switch_settings_off(app, db, admin_client):
    assert post(admin_client).status_code == 303
    assert post(admin_client, require_mfa=None, auto_create=None, client_secret="").status_code == 303
    config = stored(db)
    assert (config.require_mfa, config.auto_create, config.enabled) == (False, False, True)
    assert post(admin_client, enabled=None, client_secret="").status_code == 303
    assert stored(db).enabled is False
    assert sso.current_policy(app).sso_enabled is False


def test_password_sign_in_off_without_a_break_glass_admin_is_refused(app, db, admin_client):
    assert post(admin_client).status_code == 303
    response = post(admin_client, password_sign_in=None, client_secret="")
    assert response.status_code == 200
    alert = one(document_fromstring(response.text).find_class("errors"), "settings error")
    assert alert.get("role") == "alert" and "break-glass" in text(alert)
    assert "break-glass" in response.text
    assert stored(db).password_sign_in is True


def test_password_sign_in_off_works_once_an_admin_is_break_glass(app, db, admin_client):
    mark_break_glass(app, db)
    assert post(admin_client).status_code == 303
    assert post(admin_client, password_sign_in=None, client_secret="").status_code == 303
    assert stored(db).password_sign_in is False
    assert sso.current_policy(app).password_sign_in is False


# ---------------------------------------------------------------- the secret is write-only
def test_the_secret_never_appears_in_a_response_body(app, db, admin_client):
    assert post(admin_client).status_code == 303
    assert SECRET not in admin_client.get(PAGE).text
    assert stored_secret(db) not in admin_client.get(PAGE).text


def test_the_secret_never_appears_in_an_error_rerender(admin_client):
    response = post(admin_client, client_id="not-a-guid")
    assert response.status_code == 200
    assert SECRET not in response.text
    assert "gAAAAA" not in response.text  # Fernet token prefix, in case an encrypted value leaked


def test_the_error_rerender_shows_the_submitted_values_but_not_the_secret(admin_client):
    response = post(admin_client, client_id="not-a-guid",
                    redirect_base="https://other.example.org")
    assert response.status_code == 200
    settings = _settings(document_fromstring(response.text))
    assert _input(settings, "tenant_id").get("value") == TENANT
    assert _input(settings, "redirect_base").get("value") == "https://other.example.org"
    assert "must be a GUID" in response.text
    _secret_input(response.text)


def test_the_error_rerender_keeps_unticked_boxes_unticked(admin_client):
    assert post(admin_client).status_code == 303
    response = post(admin_client, client_id="not-a-guid", require_mfa=None)
    assert response.status_code == 200
    settings = _settings(document_fromstring(response.text))
    mfa = _input(settings, "require_mfa")
    enabled = _input(settings, "enabled")
    assert mfa.get("type") == enabled.get("type") == "checkbox"
    assert "checked" not in mfa.attrib and "checked" in enabled.attrib


# ---------------------------------------------------------------- what the page shows
def test_status_lines_reflect_the_saved_settings(app, db, admin_client):
    page = admin_client.get(PAGE)
    assert _facts(page.text)["Microsoft sign-in"] == "Off"
    assert _facts(page.text)["Password sign-in"] == "On for everyone"
    assert post(admin_client).status_code == 303
    page = admin_client.get(PAGE)
    assert _facts(page.text)["Microsoft sign-in"] == "On"
    assert _facts(page.text)["Password sign-in"] == "On for everyone"
    mark_break_glass(app, db)
    assert post(admin_client, password_sign_in=None, client_secret="").status_code == 303
    assert _facts(admin_client.get(PAGE).text)["Password sign-in"] == "On only for break-glass admins"


def test_redirect_uri_is_shown_after_save(admin_client):
    assert "Fill in the register's address first" in admin_client.get(PAGE).text
    assert post(admin_client).status_code == 303
    assert "https://assets.example.org/auth/entra/callback" in admin_client.get(PAGE).text
    assert "Fill in the register's address first" not in admin_client.get(PAGE).text


def test_break_glass_admins_are_listed(app, db, admin_client):
    empty = document_fromstring(admin_client.get(PAGE).text)
    links = empty.xpath("//a[@href='/admin/users']")
    assert any("None. Mark one under" in text(link.getparent()) for link in links)
    admin = mark_break_glass(app, db)
    page = admin_client.get(PAGE).text
    assert admin.email in page and admin.display_name in page
    assert "None. Mark one under" not in page


def test_the_stored_secret_is_not_repeated_but_the_help_says_it_is_there(admin_client):
    assert post(admin_client).status_code == 303
    page = admin_client.get(EDIT).text
    assert "A secret is stored. Leave blank to keep it." in page
    assert _secret_input(page).get("autocomplete") == "new-password"


def test_the_form_carries_every_field_and_the_entra_setup_steps(admin_client):
    page = admin_client.get(EDIT).text
    doc = document_fromstring(page)
    settings = _settings(doc)
    labels = {
        "tenant_id": "Directory (tenant) ID",
        "client_id": "Application (client) ID",
        "client_secret": "Client secret",
        "redirect_base": "The register's address",
        "enabled": "Switch on Microsoft sign-in",
        "require_mfa": "Require multi-factor authentication",
        "auto_create": "Create an account (Staff: own items only) on a first Microsoft sign-in",
        "password_sign_in": "Allow password sign-in for everyone",
    }
    for name, caption in labels.items():
        field = _input(settings, name)
        assert field.get("id") == name
        label = one(settings.xpath(".//label[@for=$name]", name=name), f"{name} label")
        assert text(label) == caption
    marker = _input(settings, "_checkboxes")
    assert marker.get("type") == "hidden" and marker.get("value") == "1"
    assert "When off, only admins marked break-glass under Users can use a password." in text(settings)
    assert "The address people use, such as https://assets.example.org" in text(settings)
    summary = document_fromstring(admin_client.get(PAGE).text)
    heading = one([n for n in summary.find_class("page-intro__name")
                   if text(n) == "Setting up the app registration in Entra"], "Entra setup heading")
    steps = one(heading.xpath("ancestor::details//ol"), "Entra setup steps")
    assert "single-tenant" in text(steps) and "amr" in text(steps)
    assert "Assignment required" in text(steps)


def test_the_nav_highlights_sign_in(admin_client):
    doc = document_fromstring(admin_client.get(PAGE).text)
    tab = one([a for a in doc.xpath("//nav//a[@href=$url]", url=PAGE) if "active" in a.classes],
              "active Sign-in tab")
    assert tab.get("aria-current") == "page"


# ---------------------------------------------------------------- render then submit
def test_a_real_submit_of_the_rendered_form_saves(app, db, admin_client):
    """The review rule: render the page, submit the form it rendered, check the effect."""
    page = admin_client.get(EDIT)
    assert page.status_code == 200
    settings = _settings(document_fromstring(page.text))
    fields = settings.xpath(".//input[@type='hidden' and @name and @value]")
    hidden = {field.get("name"): field.get("value") for field in fields}
    assert len(hidden) == len(fields)
    assert {"csrf_token", "_checkboxes"} <= set(hidden)
    data = {**hidden, "tenant_id": TENANT, "client_id": CLIENT, "client_secret": SECRET,
            "redirect_base": "https://assets.example.org", "enabled": "on",
            "require_mfa": "on", "auto_create": "on", "password_sign_in": "on"}
    response = admin_client.post(PAGE, data=data)
    assert response.status_code == 303, response.text
    assert stored(db).tenant_id == TENANT and stored(db).enabled is True
    assert sso.current_policy(app).sso_enabled is True


# ---------------------------------------------------------------- DDR-017: read first, change on an edit page
def test_the_summary_shows_saved_values_with_not_set_and_the_secret_only_as_set(admin_client):
    page = admin_client.get(PAGE)
    facts = _facts(page.text)
    assert facts["Directory (tenant) ID"] == facts["Application (client) ID"] == "Not set"
    assert facts["Client secret"] == "Not set"
    assert not document_fromstring(page.text).xpath("//form[@action=$url]", url=PAGE)
    assert post(admin_client).status_code == 303
    page = admin_client.get(PAGE)
    facts = _facts(page.text)
    assert facts["Directory (tenant) ID"] == TENANT and facts["Client secret"] == "Set"
    assert facts["Require multi-factor authentication"] == "On"
    assert SECRET not in page.text
    change = one(document_fromstring(page.text).xpath("//a[@href=$url]", url=EDIT), "change link")
    assert text(change).startswith("Change Microsoft sign-in settings")


def test_the_edit_page_has_one_form_with_save_changes_and_a_cancel_link(admin_client):
    doc = document_fromstring(admin_client.get(EDIT).text)
    forms = doc.xpath("//main//form")
    assert len(forms) == 1 and forms[0].get("action") == PAGE
    assert [text(b) for b in forms[0].xpath(".//button[@type='submit']")] == ["Save changes"]
    cancel = one(forms[0].xpath(".//a[@href=$url]", url=PAGE), "cancel link")
    assert text(cancel) == "Cancel"


def test_a_refused_post_rerenders_the_edit_page(admin_client):
    response = post(admin_client, client_id="not-a-guid")
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    assert doc.xpath("//a[@class='btn secondary' and @href=$url and normalize-space()='Cancel']", url=PAGE)
    assert [text(b) for b in doc.xpath("//main//form//button[@type='submit']")] == ["Save changes"]
