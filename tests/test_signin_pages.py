"""Sign-in and My items pages (2.30.0): the verdict line on My items, its empty states, the sign-in pages' layout
hooks (the shared script, the logo class, the QR code tile) and errors next to the field on the forms that set a
password or take a code. Messages keep their wording; these tests check only where they are shown.
"""
from __future__ import annotations

import re
import time
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app import security
from app.models import User
from app.platform.services import local_mfa, totp
from app.platform.services.form_errors import PASSWORD_OPENINGS, keyed
from app.register.services.verdict import QUIET, my_items_verdict
from tests.html_query import one, text

ADMIN = "admin@example.test"


def _csrf(page: str, action: str = "/login") -> str:
    form = one(document_fromstring(page).xpath("//form[@action=$url]", url=action), action)
    assert form.get("method") == "post"
    field = one(form.xpath(".//input[@name='csrf_token']"), "CSRF token")
    assert field.get("type") == "hidden" and field.get("value")
    return field.get("value")


def _field_error(form: HtmlElement, name: str) -> str:
    field = one(form.xpath(".//input[@name=$name]", name=name), name)
    assert field.get("id") == name and field.get("aria-invalid") == "true"
    assert field.get("aria-describedby") == f"err-{name}"
    label = one(form.xpath(".//label[@for=$name]", name=name), f"{name} label")
    assert text(label)
    error = one(form.xpath(".//*[@id=$ref]", ref=f"err-{name}"), f"{name} error")
    assert "field-error" in error.classes and text(error)
    assert error in field.xpath("following-sibling::*")
    return text(error)


def _user(db, email, role="viewer", password="viewer password 123"):
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True,
                password_hash=security.hash_password(password))
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    c.post(f"/test/sign-in/{user.id}")
    return c


# ------------------------------------------------------------------ the verdict line on My items
def test_my_items_verdict_counts_each_job_with_singular_and_plural():
    assert [s.text for s in my_items_verdict(1, 1, 1)] == [
        "1 device waits for you to accept it.", "1 asset is due for confirmation.", "1 asset is due soon."]
    assert [s.text for s in my_items_verdict(2, 3, 4)] == [
        "2 devices wait for you to accept them.", "3 assets are due for confirmation.", "4 assets are due soon."]


def test_my_items_verdict_is_amber_for_every_job_and_quiet_when_none():
    assert {s.tone for s in my_items_verdict(1, 2, 3)} == {"warn"}
    assert my_items_verdict(0, 0, 0) == [QUIET]
    assert [s.text for s in my_items_verdict(0, 0, 2)] == ["2 assets are due soon."]


def test_my_items_shows_the_verdict_for_a_due_asset(app, db, admin_client, make_asset):
    admin = db.query(User).filter_by(email=ADMIN).one()
    make_asset(name="Due laptop", owner_id=admin.id, lifecycle_stage="in_use",
               next_review=date.today() - timedelta(days=3))
    db.commit()
    body = admin_client.get("/my-assets").text
    items = one(document_fromstring(body).find_class("my-items"), "My items")
    verdict = one(items.find_class("my-todo"), "verdict")
    assert {"verdict", "verdict--warn"} <= verdict.classes
    assert "1 asset is due for confirmation." in text(verdict)
    assert "Assets you own" in [text(heading) for heading in items.iter("h2")]
    assert "Nothing needs you now" not in body


def test_my_items_says_nothing_needs_you_when_all_is_confirmed(app, db, admin_client, make_asset):
    admin = db.query(User).filter_by(email=ADMIN).one()
    make_asset(name="Fine laptop", owner_id=admin.id, lifecycle_stage="in_use",
               next_review=date.today() + timedelta(days=200))
    db.commit()
    body = admin_client.get("/my-assets").text
    empty = one(document_fromstring(body).find_class("empty"), "empty state")
    assert text(one(empty.xpath(".//h2"), "empty state heading")) == "Nothing needs you now"
    assert "my-todo" not in body and "Confirm all due" not in body


def test_my_items_empty_state_has_a_drawing_when_nothing_is_in_your_name(app, db):
    body = _signed_in(app, _user(db, "nobody@example.test")).get("/my-assets").text
    empty = one(document_fromstring(body).find_class("empty"), "empty state")
    assert text(one(empty.xpath(".//h2"), "empty state heading")) == "Nothing in your name yet"
    art = one(empty.find_class("empty__art"), "empty state drawing")
    assert art.get("aria-hidden") == "true" and art.xpath(".//svg")
    assert "You do not own any active assets." in text(empty)


# ------------------------------------------------------------------ sign-in pages
def test_sign_in_pages_load_the_shared_script_and_wrap_the_brand(client):
    page = client.get("/login").text
    doc = document_fromstring(page)
    script = one([s for s in doc.iter("script") if re.fullmatch(
        r"/static/js/app\.js\?v=[0-9a-f]{12}", s.get("src", ""))], "versioned app.js")
    assert "defer" in script.attrib and not text(script)
    lockup = one(doc.find_class("login__lockup"), "sign-in logo")
    assert lockup.xpath(".//img[@src='/static/brand/assizio-lockup-light.svg']")
    assert not doc.find_class("login__wordmark") and not doc.find_class("wordmark")


def test_a_failed_sign_in_shows_the_error_summary_that_takes_focus(client):
    page = client.get("/login").text
    refused = client.post("/login", data={"csrf_token": _csrf(page), "email": ADMIN, "password": "wrong password!"})
    summary = one(document_fromstring(refused.text).xpath("//*[@id='form-errors']"), "error summary")
    assert "errors" in summary.classes and summary.get("role") == "alert" and summary.get("tabindex") == "-1"
    assert 'aria-invalid' not in refused.text  # the error names neither field, so it reveals neither


def _enrol(app, db, user) -> bytes:
    request = SimpleNamespace(app=app, session={})
    shown = local_mfa.begin_enrolment(request, user, "Assizio")
    secret = totp.from_base32(shown.secret_text.replace(" ", ""))
    local_mfa.confirm_enrolment(db, request, user, totp.code_at(secret, totp.step_at(time.time())))
    db.commit()
    return secret


def test_a_wrong_authenticator_code_is_shown_next_to_the_code_field(app, db, local_mfa_off):
    user = _user(db, "coder@example.test", password="coder password 1234")
    _enrol(app, db, user)
    c = TestClient(app, follow_redirects=False)
    page = c.get("/login").text
    assert c.post("/login", data={"csrf_token": _csrf(page), "email": user.email,
                                  "password": "coder password 1234"}).headers["location"] == "/login/code"
    page = c.get("/login/code").text
    refused = c.post("/login/code", data={"csrf_token": _csrf(page, "/login/code"), "code": "000000"}).text
    assert refused.count(local_mfa.INVALID) == 1  # once, under the field, not again in a summary
    doc = document_fromstring(refused)
    form = one(doc.xpath("//form[@action='/login/code']"), "code form")
    assert _field_error(form, "code") == local_mfa.INVALID
    assert not doc.xpath("//*[@id='form-errors']")


def test_the_set_up_qr_code_sits_on_its_own_white_tile(app, db):
    user = db.query(User).filter_by(email=ADMIN).one()
    c = _signed_in(app, user)
    page = c.get("/account/mfa").text
    tile = one(document_fromstring(page).find_class("qr"), "QR tile")
    image = one(tile.xpath("./img"), "QR image")
    assert image.get("src", "").startswith("data:image/svg+xml")
    assert image.get("width") == image.get("height") == "200"


# ------------------------------------------------------------------ errors next to the field
def test_password_messages_are_keyed_to_their_fields():
    assert keyed("Use at least 12 characters.", PASSWORD_OPENINGS).field == "password"
    assert keyed("That password is too common. The two passwords do not match.", PASSWORD_OPENINGS).field == "password"
    assert keyed("The two passwords do not match.", PASSWORD_OPENINGS).field == "confirm_password"
    assert getattr(keyed("This link is not valid.", PASSWORD_OPENINGS), "field", None) is None


def test_account_password_errors_sit_next_to_their_fields(admin_client):
    page = admin_client.post("/account/password", data={
        "csrf_token": admin_client.csrf_token, "current_password": "not it at all",
        "new_password": "short", "confirm_password": "different"}).text
    assert "Your current password is incorrect." in page and "The new passwords do not match." in page
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@action='/account/password']"), "change password form")
    current = one(form.xpath(".//input[@name='current_password']"), "current password")
    assert current.get("autocomplete") == "current-password" and "required" in current.attrib
    assert _field_error(form, "current_password") == "Your current password is incorrect."
    assert _field_error(form, "new_password")
    assert _field_error(form, "confirm_password") == "The new passwords do not match."
    summary = one(doc.xpath("//*[@id='form-errors']"), "error summary")
    link = one(summary.xpath(".//a[@href='#current_password']"), "current password link")
    assert text(link) == "Your current password is incorrect."
