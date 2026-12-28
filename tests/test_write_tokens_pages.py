"""Admin, API tokens: the permission checkboxes, the Permissions column, and the API help (2.23.0, W1)."""
from __future__ import annotations

from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import SCOPE_HELP, User, issue_token
from tests.html_query import one, text

LABELS = {
    "read": "Read the register",
    "assets:create": "Add assets",
    "assets:update": "Change assets",
    "assets:retire": "Retire assets, or bring retired ones back",
    "requests:create": "Add software requests",
}


def _token(db, *scopes, email="admin@example.test", name="Integration") -> str:
    creator = db.query(User).filter_by(email=email).one()
    _row, plaintext = issue_token(db, name, creator, scopes or ("read",))
    db.commit()
    return plaintext


def _api(client: TestClient, method: str, path: str, token: str | None, body=None, raw: bytes | None = None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if raw is not None:
        return client.request(method, path, content=raw, headers={**headers, "Content-Type": "application/json"})
    return client.request(method, path, json=body, headers=headers)


def _token_form(page: str) -> HtmlElement:
    doc = document_fromstring(page)
    form = one(doc.xpath("//form[@action='/admin/tokens/new']"), "new token form")
    assert form.get("method") == "post"
    scopes = form.xpath(".//input[starts-with(@name, 'scope_')]/@name")
    assert sorted(scopes) == sorted(f"scope_{key}" for key in LABELS)
    return form


def _checkbox(form: HtmlElement, key: str) -> HtmlElement:
    box = one(form.xpath(".//input[@name=$name]", name=f"scope_{key}"), key)
    assert box.get("type") == "checkbox" and box.get("value") == "on"
    assert box.get("id") and "disabled" not in box.attrib
    assert form.xpath("//*[@id=$id]", id=box.get("id")) == [box]
    label = one(form.xpath(".//label[@for=$id]", id=box.get("id")), f"{key} label")
    assert text(label) == f"{LABELS[key]} {SCOPE_HELP[key]}"
    return box


def test_every_permission_is_offered_as_a_checkbox(admin_client):
    page = admin_client.get("/admin/tokens").text
    form = _token_form(page)
    # 3.1.0 (issue 326): each permission says what it allows, on its own line under its name.
    for key in LABELS:
        box = _checkbox(form, key)
        description = one(form.xpath(".//*[@id=$id]", id=box.get("aria-describedby")), f"{key} help")
        assert text(description) == SCOPE_HELP[key]
        assert SCOPE_HELP[key].replace("’", "&rsquo;") in page or SCOPE_HELP[key] in page
    assert "A token never does more than the person who made it." in page


def test_read_is_ticked_when_the_page_is_first_shown_and_the_others_are_not(admin_client):
    form = _token_form(admin_client.get("/admin/tokens").text)
    assert "checked" in _checkbox(form, "read").attrib
    for key in LABELS:
        if key != "read":
            assert "checked" not in _checkbox(form, key).attrib


def test_ticks_are_kept_after_the_choose_at_least_one_permission_error(admin_client):
    r = admin_client.post("/admin/tokens/new", data={"csrf_token": admin_client.csrf_token, "name": "Kept name"})
    assert r.status_code == 200 and "Choose at least one permission." in r.text
    form = _token_form(r.text)
    name = one(form.xpath(".//input[@name='name']"), "token name")
    assert name.get("type") == "text" and name.get("value") == "Kept name"
    for key in LABELS:
        assert "checked" not in _checkbox(form, key).attrib


def test_the_permissions_column_lists_the_labels_of_the_token_scopes(admin_client, db):
    _token(db, "read", "assets:retire", name="Two scopes")
    page = admin_client.get("/admin/tokens").text
    assert "Read the register, Retire assets, or bring retired ones back" in page
    assert "Add assets, Change assets" not in page


def test_a_token_name_holding_markup_is_escaped(admin_client, db):
    _token(db, "read", name="<b>Bossy</b>")
    page = admin_client.get("/admin/tokens").text
    assert "<b>Bossy</b>" not in page and "&lt;b&gt;Bossy&lt;/b&gt;" in page


def test_with_no_tokens_the_list_is_one_short_line(admin_client):
    # 3.1.0 (issue 326): no empty table as big as the form, and no lone "Create" label over the button.
    page = admin_client.get("/admin/tokens").text
    assert "No tokens yet." in page
    form = _token_form(page)
    # DDR-019: an empty group is one quiet empty_note line.
    empty = one([node for node in form.xpath("following::*[@class]") if "empty-note" in node.classes],
                "empty token list")
    assert text(empty).startswith("No tokens yet.")
    elements = list(form.getroottree().iter())
    interval = elements[elements.index(form):elements.index(empty) + 1]
    assert not any(node.tag == "table" for node in interval)
    assert not empty.xpath(".//table")
    assert not form.xpath("//*[@for='t-go']")
    button = one(form.xpath(".//button[@type='submit']"), "create token button")
    assert text(button) == "Create token"


def test_the_help_page_says_a_token_can_retire(admin_client):
    r = admin_client.get("/help/getting-started")
    assert r.status_code == 200 and "retire" in r.text.lower()
