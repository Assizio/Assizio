"""Regression tests for the findings of code review pass 5 (templates, JavaScript, CSS, accessibility)."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from lxml.html import document_fromstring

from tests.html_query import one, text
from tests.template_files import TemplateTree

ROOT = Path(__file__).resolve().parent.parent / "app"
TEMPLATES = TemplateTree()
JS = ROOT / "static" / "js"
CSS = ROOT / "static" / "css" / "app.css"

DESTRUCTIVE_ACTION = re.compile(r'action="[^"]*/(delete|retire|revoke|deactivate)"')


def _forms(html: str):
    for match in re.finditer(r"<form\b[^>]*>.*?</form>", html, re.IGNORECASE | re.DOTALL):
        yield match.group(0)


# ------------------------------------------------ high: every POST form carries the CSRF token
def test_every_post_form_in_every_template_has_a_csrf_field():
    """Whole-app guard: the API token form shipped without one and every submission was refused."""
    checked = 0
    for path in sorted(TEMPLATES.glob("*.html")):
        for form in _forms(path.read_text(encoding="utf-8")):
            opening = form.split(">", 1)[0]
            if 'method="post"' not in opening.lower():
                continue
            checked += 1
            assert 'name="csrf_token"' in form, f"{path.name}: POST form without csrf_token: {opening}>"
    assert checked >= 36  # 36 POST forms in 1.1.1 (grep 'method="post"'); guards against matching nothing


def test_api_token_can_be_created_by_submitting_the_rendered_form(admin_client):
    page = admin_client.get("/admin/tokens").text
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@action='/admin/tokens/new']"), "new token form")
    assert form.get("method") == "post"
    hidden = form.xpath(".//input[@type='hidden'][@name][@value]")
    fields = {field.name: field.get("value") for field in hidden}
    assert len(fields) == len(hidden)
    assert fields.get("csrf_token")
    # The form needs a permission. Submit the ticked default alongside the hidden fields.
    ticked = one(form.xpath(".//input[@type='checkbox'][@checked]"), "default permission")
    assert ticked.name == "scope_read" and ticked.get("value") == "on" and "disabled" not in ticked.attrib
    fields[ticked.name] = ticked.get("value")
    fields["name"] = "Reporting job"
    r = admin_client.post("/admin/tokens/new", data=fields)
    assert r.status_code in (200, 303), r.status_code
    assert "Reporting job" in admin_client.get("/admin/tokens").text


# ------------------------------------------------ medium: hidden attribute always hides
def test_hidden_attribute_beats_display_rules():
    css = CSS.read_text(encoding="utf-8")
    assert re.search(r"\[hidden\]\s*\{\s*display:\s*none\s*!important;\s*\}", css)


# ------------------------------------------------ medium: destructive actions ask first
def test_destructive_forms_ask_for_confirmation():
    found = 0
    for path in sorted(TEMPLATES.glob("*.html")):
        for form in _forms(path.read_text(encoding="utf-8")):
            opening = form.split(">", 1)[0]
            if DESTRUCTIVE_ACTION.search(opening):
                found += 1
                assert "data-confirm=" in opening, f"{path.name}: {opening}>"
    assert found >= 11
    app_js = (JS / "app.js").read_text(encoding="utf-8")
    assert 'getAttribute("data-confirm")' in app_js and "window.confirm" in app_js


def test_confirmation_text_is_escaped(admin_client, db):
    from app.models import Location

    db.add(Location(name='O"Brien <b>site</b>'))
    db.commit()
    page = admin_client.get("/locations").text
    assert 'data-confirm="Delete the location O&#34;Brien &lt;b&gt;site&lt;/b&gt;?"' in page


# ------------------------------------------------ medium: vendor suggestions (keyboard and race)
def test_vendor_suggestions_survive_tabbing_and_ignore_stale_replies():
    src = (JS / "quick-add.js").read_text(encoding="utf-8")
    assert 'addEventListener("blur"' not in src
    assert "relatedTarget" in src and 'addEventListener("focusout", leaving)' in src
    assert "const mine = ++latest" in src and src.count("mine !== latest") >= 2


def test_every_way_of_closing_a_dialog_returns_focus():
    src = (JS / "quick-add.js").read_text(encoding="utf-8")
    assert 'dialog.addEventListener("close"' in src


# ------------------------------------------------ medium: tooltips reachable and on screen
def test_tooltips_are_hoverable_and_heading_tips_open_downwards():
    css = CSS.read_text(encoding="utf-8")
    assert ".tip-text::after" in css
    assert re.search(r"\.topbar \.tip-text \{[^}]*top: calc\(100% \+ 8px\)", css)


# ------------------------------------------------ medium/low: accessibility attributes
def test_sign_in_fields_declare_their_purpose(client):
    page = client.get("/login").text
    form = one(document_fromstring(page).xpath("//form[@action='/login']"), "sign-in form")
    email = one(form.xpath(".//input[@name='email']"), "sign-in email")
    password = one(form.xpath(".//input[@name='password']"), "sign-in password")
    assert email.get("type") == "email" and email.get("autocomplete") == "username"
    assert password.get("type") == "password" and password.get("autocomplete") == "current-password"


def test_account_current_password_declares_its_purpose(admin_client):
    doc = document_fromstring(admin_client.get("/account").text)
    form = one(doc.xpath("//form[@action='/account/password']"), "change password form")
    field = one(form.xpath(".//input[@name='current_password']"), "current password")
    assert field.get("id") == "current_password" and field.get("type") == "password"
    assert field.get("autocomplete") == "current-password"


def test_quick_add_dialogs_are_named_and_announce_errors(admin_client):
    doc = document_fromstring(admin_client.get("/assets/new").text)
    errors = [ul for ul in doc.xpath("//ul[@role='alert'][@hidden]") if "errors" in ul.classes]
    assert len(errors) == 3
    for key in ("supplier", "location", "person"):
        dialog = one(doc.xpath("//dialog[@id=$id]", id=f"quick-{key}"), f"{key} dialog")
        title_id = f"quick-{key}-title"
        assert dialog.get("aria-labelledby") == title_id
        title = one(doc.xpath("//*[@id=$id]", id=title_id), title_id)
        assert dialog in title.iterancestors() and text(title) == f"New {key}"
        one([ul for ul in errors if ul.xpath("ancestor::dialog[1]") == [dialog]], f"{key} error list")


# ------------------------------------------------ low: register shows unset dates
def test_register_says_not_set_for_missing_next_review(admin_client, make_asset):
    make_asset(name="No review date", next_review=None)
    make_asset(name="Has review date", next_review=date(2027, 1, 5))
    page = admin_client.get("/export/register").text
    assert "Not set" in page and "5 Jan 2027" in page
