"""Saved filters per person (2.22.0, S1): the "Saved filters" card on the asset list and the help page.

The service and the routes are tested in tests/test_saved_filters_foundation.py (FINAL); these tests only
check what the pages show.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.models import User
from app.register.routes.assets import SORT_FIELDS
from app.register.services import saved_filters as sf
from tests.html_query import one, text


def _user(db, email="viewer@example.test", role="viewer") -> User:
    user = User(email=email, display_name=email.split("@")[0], role=role, is_active=True,
                password_hash=security.hash_password("viewer password 123"))
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


def _saved_card(page):
    cards = [node for node in document_fromstring(page).xpath("//*[@class]") if "saved-filters" in node.classes]
    card = one(cards, "saved filters card")
    assert text(one(card.xpath(".//h2"), "card heading")) == "Saved filters"
    return card


def _saved_row(page, name, href):
    links = _saved_card(page).xpath(".//li//a[@href=$href]", href=href)
    link = one([a for a in links if text(a) == name], name)
    return one(link.xpath("ancestor::li[1]"), "saved filter row")


# --------------------------------------------------------------------------- the card, empty
def test_the_card_shows_an_empty_list_and_the_hints(app, db):
    page = _client(app, _user(db)).get("/assets")
    assert page.status_code == 200
    _saved_card(page.text)
    assert "You have no saved filters yet." in page.text
    assert "Use Save view above the list to keep filters and columns together. You can share a view if you have permission." in page.text
    assert "The filters listed here are private. Saving another private filter with the same name replaces it." in page.text


# --------------------------------------------------------------------------- the save form
def test_the_save_form_shows_only_when_the_list_is_filtered(app, db, make_asset):
    make_asset(name="laptop-1")  # DDR-019: an empty register shows no toolbar, so there is nothing to save
    c = _client(app, _user(db))
    assert "Save this filter" not in c.get("/assets").text
    unfiltered = c.get("/assets").text
    assert 'action="/assets/saved-filters"' not in unfiltered
    assert not document_fromstring(unfiltered).xpath("//*[@action='/assets/saved-filters']")
    assert 'data-save-view' in c.get("/assets").text
    page = c.get("/assets?stage=in_use&sort=name&dir=desc")
    assert page.status_code == 200
    assert "Save this filter" in page.text
    doc = document_fromstring(page.text)
    form = one(doc.xpath("//form[@method='post' and @action='/assets/saved-filters']"), "save filter")
    query = one(form.xpath(".//input[@name='query']"), "saved query")
    assert query.get("type") == "hidden" and query.get("value") == "stage=in_use&sort=name&dir=desc"
    copies = doc.xpath("//input[@value=$query]", query=query.get("value"))
    assert page.text.count('value="stage=in_use&amp;sort=name&amp;dir=desc"') == len(copies)
    label = one(form.xpath(".//label[@for='saved-filter-name']"), "filter name label")
    assert text(label) == "Name"
    field = one(form.xpath(".//input[@name='name' and @type='text']"), "filter name")
    assert doc.xpath("//*[@id=$id]", id=label.get("for")) == [field]
    assert field.get("maxlength") == "100" and "required" in field.attrib


# --------------------------------------------------------------------------- the filled list
def test_a_saved_filter_shows_as_a_link_beside_its_delete_form(app, db):
    user = _user(db)
    saved, _ = sf.save(db, user, "In use", "stage=in_use", SORT_FIELDS)
    db.commit()
    page = _client(app, user).get("/assets").text
    row = _saved_row(page, "In use", "/assets?stage=in_use")
    url = f"/assets/saved-filters/{saved.id}/delete"
    form = one(row.xpath(".//form[@method='post' and @action=$url]", url=url), "delete this filter")
    button = one(form.xpath(".//button[@type='submit']"), "delete button")
    assert button.get("aria-label") == "Delete saved filter In use"
    assert text(button) == "Delete"
    assert "You have no saved filters yet." not in page


def test_a_name_with_markup_is_escaped(app, db):
    user = _user(db)
    sf.save(db, user, "<b>Sharp</b>", "stage=in_use", SORT_FIELDS)
    db.commit()
    page = _client(app, user).get("/assets").text
    assert "&lt;b&gt;Sharp&lt;/b&gt;" in page
    assert "<b>Sharp</b>" not in page


def test_sort_and_direction_travel_in_the_saved_link(app, db):
    user = _user(db)
    sf.save(db, user, "Newest", "stage=in_use&sort=name&dir=desc", SORT_FIELDS)
    db.commit()
    page = _client(app, user).get("/assets").text
    href = "/assets?stage=in_use&sort=name&dir=desc"
    row = _saved_row(page, "Newest", href)
    # The views navigation repeats this URL. Its escaped copy must not mask a raw link on the card.
    links = row.xpath("//a[@href=$url]", url=href)
    assert page.count('href="/assets?stage=in_use&amp;sort=name&amp;dir=desc"') == len(links)


# --------------------------------------------------------------------------- who sees the card
@pytest.mark.parametrize("role,email", [("editor", "editor@example.test"), ("admin", "boss@example.test")])
def test_editor_and_admin_see_the_same_card(app, db, role, email):
    page = _client(app, _user(db, email, role)).get("/assets")
    assert page.status_code == 200
    _saved_card(page.text)
    assert "You have no saved filters yet." in page.text


def test_another_persons_filter_is_not_shown(app, db):
    a, b = _user(db, "a@example.test"), _user(db, "b@example.test")
    theirs, _ = sf.save(db, b, "Theirs", "stage=retired", SORT_FIELDS)
    db.commit()
    page = _client(app, a).get("/assets").text
    assert "Theirs" not in page
    assert f"/assets/saved-filters/{theirs.id}/delete" not in page
    assert "You have no saved filters yet." in page


# --------------------------------------------------------------------------- the help page
def test_the_help_page_mentions_saved_filters(app, db):
    page = _client(app, _user(db)).get("/help/getting-started")
    assert page.status_code == 200
    assert "Saved filters" in page.text
    assert "Each person sees only their own saved filters" in page.text
