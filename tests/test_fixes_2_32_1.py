"""2.32.1: the New person form asks for the email (it showed "only an admin can change the email" with no field,
so the first save always failed); the page change animation at a quarter of its time; a stable scrollbar gutter;
Assizio as the default product name."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import product
from app.models import User
from tests.html_query import one, text

CSS = (Path(__file__).resolve().parent.parent / "app" / "static" / "css" / "app.css").read_text()


def _new_email(page):
    form = one(document_fromstring(page).xpath("//form[@method='post'][@action='/people/new']"), "new person form")
    field = one(form.xpath(".//input[@name='email']"), "email field")
    assert field.get("type") == "email" and field.get("id") == "email"
    assert text(one(form.xpath(".//label[@for='email']"), "email label")) == "Email"
    return field


def _signed_in(app, db, role: str) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    user = User(email=f"{role}.2321@example.test", display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_the_new_person_form_has_an_email_field_for_everyone_who_may_create(app, db, role):
    page = _signed_in(app, db, role).get("/people/new").text
    _new_email(page)
    assert "only an admin can change the email" not in page
    assert "Used to look the person up. Only an admin can change it later." in page


def test_an_editor_creates_a_person_from_the_form_and_keeps_the_field_after_an_error(app, db):
    editor = _signed_in(app, db, "editor")
    again = editor.post("/people/new", data={"csrf_token": editor.csrf_token, "email": "new.person@example.test",
                                             "display_name": ""})
    assert again.status_code == 200
    assert _new_email(again.text).get("value") == "new.person@example.test"
    done = editor.post("/people/new", data={"csrf_token": editor.csrf_token, "email": "new.person@example.test",
                                            "display_name": "New Person", "department": "Finance"})
    assert done.status_code == 303 and done.headers["location"] == "/people"
    db.expire_all()
    person = db.query(User).filter_by(email="new.person@example.test").one()
    assert (person.display_name, person.department, person.role, person.password_hash) == (
        "New Person", "Finance", "staff", None)


def test_an_editor_still_cannot_change_an_existing_persons_email(app, db):
    person = User(email="kept@example.test", display_name="Kept", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    page = _signed_in(app, db, "editor").get(f"/people/{person.id}/edit").text
    assert not document_fromstring(page).xpath("//input[@name='email' or @id='email']")
    assert "kept@example.test (only an admin can change the email)" in page


def test_page_changes_do_not_blink_with_view_transitions():
    assert "@view-transition" not in CSS
    assert "::view-transition-" not in CSS
    assert "vt-out" not in CSS and "vt-in" not in CSS


def test_every_page_keeps_room_for_the_scrollbar():
    assert re.search(r"\nhtml \{ scrollbar-gutter: stable;", CSS)


def test_assizio_is_the_default_product_name(client):
    assert product.DEFAULT_PRODUCT_NAME == "Assizio"
    title = one(document_fromstring(client.get("/login").text).xpath("//head/title"), "login title")
    assert text(title) == "Assizio"
