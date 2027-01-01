"""2.32.2: row actions as icons side by side (edit, delete, move up and down, deactivate), the tool pairs grid on
coverage gap alerts, and one name, "Connectors", for the tools the register reads from.

Core's tests. Those that need ee/ are in ee/tests/test_row_actions_2_32_2.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import User
from tests.html_query import one, text  # noqa: F401


APP = Path(__file__).resolve().parents[1] / "app"


SPRITE = (APP / "static" / "icons" / "sprite.svg").read_text()


CSS = (APP / "static" / "css" / "app.css").read_text()


@pytest.fixture()
def editor_client(app, db) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    editor = User(email="row.editor@example.test", display_name="Row Editor", role="editor", is_active=True)
    db.add(editor)
    db.commit()
    assert client.post(f"/test/sign-in/{editor.id}").status_code == 200
    return client


def test_the_sprite_has_the_row_action_icons_drawn_like_the_others():
    for name in ("edit", "trash", "arrow-up", "arrow-down", "user-off"):
        symbol = re.search(rf'<symbol [^>]*id="i-{name}"[^>]*>', SPRITE)
        assert symbol, name
        assert 'stroke="currentColor"' in symbol.group(0) and 'stroke-width="1.6"' in symbol.group(0)


def test_row_actions_stay_on_one_line():
    assert ".row-actions { display: flex; flex-wrap: nowrap;" in CSS
    assert ".btn.icon-action { width: 32px; height: 32px;" in CSS


def _assert_icon(action, title, icon, name):
    assert {"btn", "small", "icon-action"} <= set(action.classes)
    assert action.get("title") == title
    assert action.xpath(".//svg[@aria-hidden='true']/use/@href") == [f"/static/icons/sprite.svg#i-{icon}"]
    hidden = one([n for n in action.iterdescendants("*") if "visually-hidden" in n.classes], title)
    assert text(hidden) == text(action) == name


def _assert_move(row, direction):
    name = one(row.xpath(".//a[starts-with(@href, '/admin/classification/')]"), "classification")
    assert name.get("href").endswith("/edit") and text(name)
    url = name.get("href").removesuffix("/edit") + "/move"
    pair = one(row.xpath(".//div[contains(@class,'order-pair')]"), "order pair")
    form = one(pair.xpath("./form[@action=$url and @method='post']", url=url), "move form")
    field = one(form.xpath(".//input[@name='direction']"), "move direction")
    assert field.get("value") == direction
    button = one(form.xpath(".//button[@type='submit']"), "move button")
    _assert_icon(button, f"Move {direction}", f"arrow-{direction}", f"Move {text(name)} {direction}")
    # R4: boundary rows keep both arrows rendered in the joined .order-pair with the boundary arrow disabled.
    arrows = [href for href in pair.xpath(".//@href") if "#i-arrow-" in href]
    assert arrows == ["/static/icons/sprite.svg#i-arrow-up", "/static/icons/sprite.svg#i-arrow-down"]
    boundary = one(pair.xpath("./button[@type='button'][@disabled]"), "disabled boundary arrow")
    assert "is-boundary" in boundary.classes and boundary.get("aria-disabled") == "true"
    siblings = "preceding-sibling::*" if direction == "down" else "following-sibling::*"
    assert boundary in form.xpath(siblings)


def test_classification_order_is_two_arrows_side_by_side(admin_client):
    page = admin_client.get("/admin/classification").text
    doc = document_fromstring(page)
    assert not any(text(button).endswith(("Move up", "Move down")) for button in doc.iter("button"))
    levels = [row for row in doc.xpath("//tbody/tr") if row.xpath(".//div[contains(@class, 'order-pair')]")]
    assert len(levels) >= 2
    _assert_move(levels[0], "down")
    _assert_move(levels[-1], "up")


def _person_row(root, person):
    row = one(root.xpath(".//tbody/tr[td//a[@href=$url]]", url=f"/people/{person.id}"), person.display_name)
    link = one(row.xpath(".//a[@href=$url]", url=f"/people/{person.id}"), "person")
    assert text(link) == person.display_name
    return row


def test_people_rows_have_a_pen_and_a_bin_with_names_for_screen_readers(admin_client, editor_client, db):
    person = User(email="row.actions@example.test", display_name="Row Actions", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    page = admin_client.get("/people?q=row.actions").text
    delete_url = f"/people/{person.id}/delete"
    edit_url = f"/people/{person.id}/edit"
    row = _person_row(document_fromstring(page), person)
    icons = one(row.xpath(".//div[contains(@class,'row-actions')]"), "desktop row actions")  # DDR-018: the phone menu repeats them
    edit = one(icons.xpath(".//a[@href=$url]", url=edit_url), "edit link")
    _assert_icon(edit, "Edit", "edit", "Edit Row Actions")
    form = one(icons.xpath(".//form[@method='post' and @action=$url]", url=delete_url), "delete form")
    assert form.get("data-confirm") == "Delete Row Actions from the directory?"
    delete = one(form.xpath(".//button[@type='submit']"), "delete button")
    assert "danger" in delete.classes
    _assert_icon(delete, "Delete", "trash", "Delete Row Actions")
    editor_page = editor_client.get("/people?q=row.actions").text
    assert "Edit Row Actions" in editor_page and "Delete Row Actions" not in editor_page  # delete stays admin only
    editor = document_fromstring(editor_page)
    row = _person_row(editor, person)
    edit = one(row.xpath(".//div[contains(@class,'row-actions')]//a[@href=$url]", url=edit_url), "editor link")
    _assert_icon(edit, "Edit", "edit", "Edit Row Actions")
    assert not editor.xpath("//*[@action=$url or @formaction=$url or @href=$url]", url=delete_url)
    assert not row.xpath(".//*[@title='Delete']")


def test_the_users_table_deactivate_is_an_icon_with_its_words_kept(admin_client, db):
    person = User(email="deact.icon@example.test", display_name="Deact Icon", role="viewer", is_active=True)
    db.add(person)
    db.commit()
    page = admin_client.get("/admin/users").text
    doc = document_fromstring(page)
    table = one([t for t in doc.iter("table") if "users" in t.classes], "users table")
    row = _person_row(table, person)
    url = f"/admin/users/{person.id}/deactivate"
    form = one(row.xpath(".//form[@method='post' and @action=$url]", url=url), "deactivate form")
    button = one(form.xpath(".//button[@type='submit']"), "deactivate button")
    _assert_icon(button, "Deactivate", "user-off", "Deactivate Deact Icon")


def _assert_no_integrations_label(doc, path):
    assert all(value.strip() != "Integrations" for value in doc.xpath("//text()")), path


def test_the_page_is_called_connectors_everywhere_people_read_it(admin_client):
    doc = document_fromstring(admin_client.get("/integrations").text)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Connectors"
    assert text(one(doc.xpath("//title"), "page title")).startswith("Connectors ·")
    _assert_no_integrations_label(doc, "/integrations")
    for path in ("/admin/users", "/reports/coverage", "/help/connectors"):
        _assert_no_integrations_label(document_fromstring(admin_client.get(path).text), path)
