"""Task B1 (phase 2 step B): the admin Classification page.

The assertions go through the real routes, because the page is what the admin touches:
who may reach it, what the table shows, and what each button leaves behind (relabelled
assets, hidden levels, audit rows). app/register/services/classification.py itself is covered by
tests/test_classification_foundation.py; here it is only used to read state back.
"""
from __future__ import annotations

import re

import pytest
from lxml.html import HtmlElement, document_fromstring

from app.models import Asset, AuditEvent, ClassificationLevel, User
from app.register.services import classification as cls
from app.reporting.services import reports
from tests.html_query import filter_group, one, text

PAGE = "/admin/classification"
DEFAULTS = ["Public", "Internal", "Confidential", "Highly Confidential"]


def _post(client, path: str, data: dict | None = None, token: str | None = None):
    """POST with a CSRF token (the signed-in client's by default)."""
    payload = dict(data or {})
    payload["csrf_token"] = token if token is not None else client.csrf_token
    return client.post(path, data=payload)


def _other_role(db, client, role: str) -> str:
    """A user in `role`, signed in on `client`; returns their CSRF token."""
    user = User(email=f"{role}@example.test", display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return client.post(f"/test/sign-in/{user.id}").json()["csrf"]


def _level_id(db, name: str) -> int:
    return db.query(ClassificationLevel).filter_by(name=name).one().id


def _rows(html: str) -> list[tuple[str, dict[str, HtmlElement]]]:
    doc = document_fromstring(html)
    table = one([t for t in doc.iter("table") if "Name" in [text(h) for h in t.xpath("./thead/tr/th")]],
                "classification table")
    headings = [text(h) for h in table.xpath("./thead/tr/th")]
    assert len(headings) == len(set(headings)), headings
    rows = []
    body = one(table.xpath("./tbody"), "table body")
    for row in body.findall("tr"):
        cells = dict(zip(headings, row.findall("td"), strict=True))
        link = one(cells["Name"].xpath(".//a"), "classification edit link")
        assert [a for a in row.iter("a") if a.get("href", "").endswith("/edit")] == [link]
        match = re.fullmatch(r"/admin/classification/([0-9]+)/edit", link.get("href", ""))
        assert match, link.get("href")
        rows.append((text(link), cells))
    return rows


def _table_names(html: str) -> list[str]:
    return [key for key, _ in _rows(html)]


def _classification_options(html: str) -> list[str]:
    select = one(document_fromstring(html).xpath("//select[@id='classification']"), "classification")
    return select.xpath(".//option/@value")


def _dashboard_labels(html: str) -> list[str]:
    heading = one([h for h in document_fromstring(html).iter("h2", "h3")
                if text(h) == "Assets by classification"],  # Home: an h3 under "All counts" (#628)
                  "classification heading")
    table = one(heading.xpath("following::table[1]"), "classification breakdown")
    return [text(cell) for cell in table.xpath("./tbody/tr/td[1]")]


# ---------------------------------------------------------------------------
# who may reach the page
# ---------------------------------------------------------------------------

def test_anonymous_is_sent_to_the_sign_in_page(client):
    response = client.get(PAGE)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_viewer_and_editor_are_refused_every_route(app, db, client, role):
    token = _other_role(db, client, role)
    level_id = _level_id(db, "Public")
    assert client.get(PAGE).status_code == 403
    assert client.get(f"{PAGE}/{level_id}/edit").status_code == 403
    refused = [
        client.post(PAGE, data={"csrf_token": token, "name": "Sneaky", "description": ""}),
        client.post(f"{PAGE}/{level_id}/edit", data={"csrf_token": token, "name": "Squatted", "description": ""}),
        client.post(f"{PAGE}/{level_id}/move", data={"csrf_token": token, "direction": "up"}),
        client.post(f"{PAGE}/{level_id}/active", data={"csrf_token": token, "active": "0"}),
        client.post(f"{PAGE}/{level_id}/delete", data={"csrf_token": token}),
    ]
    assert [response.status_code for response in refused] == [403] * 5
    assert cls.all_names(db) == DEFAULTS


def test_admin_posts_without_the_csrf_token_are_refused(admin_client, db):
    level_id = _level_id(db, "Public")
    paths = [
        (PAGE, {"name": "No token", "description": ""}),
        (f"{PAGE}/{level_id}/edit", {"name": "Squatted", "description": ""}),
        (f"{PAGE}/{level_id}/move", {"direction": "up"}),
        (f"{PAGE}/{level_id}/active", {"active": "0"}),
        (f"{PAGE}/{level_id}/delete", {}),
    ]
    for path, data in paths:
        assert admin_client.post(path, data=data).status_code == 403, path
    assert cls.all_names(db) == DEFAULTS


# ---------------------------------------------------------------------------
# navigation
# ---------------------------------------------------------------------------

def test_the_nav_entry_is_for_admins_only(app, db, client, admin_client):
    assert document_fromstring(admin_client.get("/admin/users").text).xpath("//a[@href=$url]", url=PAGE)
    _other_role(db, client, "editor")
    assert not document_fromstring(client.get("/").text).xpath("//*[@href=$url]", url=PAGE)


def test_the_nav_entry_marks_the_classification_page_current(admin_client):
    html = admin_client.get(PAGE).text
    links = document_fromstring(html).xpath("//a[@href=$url][@aria-current='page'][@data-settings-item]", url=PAGE)
    assert any("panel-item" in link.classes and text(link) == "Classification" for link in links)


# ---------------------------------------------------------------------------
# the list page
# ---------------------------------------------------------------------------

def test_the_list_page_shows_the_levels_in_rank_order_with_counts(admin_client, db, make_asset):
    make_asset(name="Confidential doc", classification="Confidential")
    make_asset(name="Board pack", classification="Highly Confidential")
    html = admin_client.get(PAGE).text
    doc = document_fromstring(html)
    assert text(one(doc.xpath("//h1"), "page heading")) == "Classification levels"
    rows = _rows(html)
    assert [name for name, _ in rows] == DEFAULTS
    for name in ("Confidential", "Highly Confidential"):
        url = "/assets?classification=" + name.replace(" ", "%20")
        assert text(one(dict(rows)[name]["Assets"].xpath(".//a[@href=$url]", url=url), name)) == "1"
    assert "Inactive" not in [text(node) for node in doc.iter("*")]
    for _, cells in rows:
        assert any({"badge", "quiet"} <= set(b.classes) and text(b) == "Active"  # a normal value (#790)
                   for b in cells["Status"].iterdescendants("*"))
    forms = doc.xpath("//form[not(@method='get')]")
    assert forms and all(form.xpath(".//input[@name='csrf_token']") for form in forms)
    form = one(doc.xpath("//form[@method='post'][@action=$url]", url=PAGE), "add form")
    assert form.xpath(".//input[@name='name'][@maxlength='60'][@required]")
    assert form.xpath(".//textarea[@name='description'][@maxlength='500']")


def test_add_through_the_route_appends_the_level(admin_client, db):
    response = _post(admin_client, PAGE, {"name": "Secret", "description": "Board papers only"})
    assert response.status_code == 303
    assert response.headers["location"] == PAGE
    assert "Added classification level Secret." in admin_client.get(PAGE).text
    assert cls.all_names(db) == DEFAULTS + ["Secret"]
    assert _table_names(admin_client.get(PAGE).text)[-1] == "Secret"


@pytest.mark.parametrize("name, message", [
    ("internal", "already exists"),
    ("   ", "Name is required."),
])
def test_add_refusals_re_render_the_list_with_the_message_and_typed_values(admin_client, db, name, message):
    response = _post(admin_client, PAGE, {"name": name, "description": "Keep my text"})
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    assert any(message in text(alert) for alert in doc.xpath("//*[@role='alert']"))
    assert text(one(doc.xpath("//textarea[@name='description']"), "description")) == "Keep my text"
    assert cls.all_names(db) == DEFAULTS


# ---------------------------------------------------------------------------
# rename through the edit page
# ---------------------------------------------------------------------------

def test_rename_through_the_route_relabels_assets_and_history_and_filters(admin_client, db, make_asset):
    one = make_asset(name="Report A", classification="Internal")
    level_id = _level_id(db, "Internal")
    response = _post(admin_client, f"{PAGE}/{level_id}/edit",
                     {"name": "Official", "description": "Approved for circulation"})
    assert response.status_code == 303
    page = admin_client.get(PAGE).text
    assert "Saved Official." in page and "1 asset relabelled." in page
    db.refresh(one)
    assert one.classification == "Official"
    assert "Official" in admin_client.get(f"/assets/{one.id}").text
    history = admin_client.get(f"/assets/{one.id}?tab=history").text
    assert "Classification level renamed" in history
    assert "Report A" in admin_client.get("/assets?classification=Official").text

    make_asset(name="Report B", classification="Official")
    official_id = _level_id(db, "Official")
    response = _post(admin_client, f"{PAGE}/{official_id}/edit",
                     {"name": "Corporate", "description": "Approved for circulation"})
    assert response.status_code == 303
    page = admin_client.get(PAGE).text
    assert "Saved Corporate." in page and "2 assets relabelled." in page


def test_rename_to_an_existing_name_re_renders_the_edit_form(admin_client, db):
    level_id = _level_id(db, "Confidential")
    response = _post(admin_client, f"{PAGE}/{level_id}/edit", {"name": "internal", "description": ""})
    assert response.status_code == 200
    assert "already exists" in response.text
    form = one(document_fromstring(response.text).xpath(
        "//form[@method='post'][@action=$url]", url=f"{PAGE}/{level_id}/edit"), "edit level")
    assert form.xpath(".//input[@name='name']/@value") == ["internal"]
    assert cls.all_names(db) == DEFAULTS


def test_edit_page_states_the_asset_count_and_the_consequences(admin_client, db, make_asset):
    make_asset(name="Confidential doc", classification="Confidential")
    level_id = _level_id(db, "Confidential")
    page = admin_client.get(f"{PAGE}/{level_id}/edit").text
    assert text(one(document_fromstring(page).xpath("//h1"), "page heading")) == "Edit Confidential"
    assert "1 asset carries this level" in page
    assert "relabels all of them" in page
    assert "audit log" in page


def test_unknown_edit_ids_are_not_found(admin_client):
    assert admin_client.get(f"{PAGE}/9999/edit").status_code == 404
    assert _post(admin_client, f"{PAGE}/9999/edit", {"name": "Ghost", "description": ""}).status_code == 404


# ---------------------------------------------------------------------------
# reorder
# ---------------------------------------------------------------------------

def test_move_through_the_route_changes_the_list_order_and_the_asset_form(admin_client, db):
    internal_id = _level_id(db, "Internal")
    assert _post(admin_client, f"{PAGE}/{internal_id}/move", {"direction": "up"}).status_code == 303
    html = admin_client.get(PAGE).text
    assert _table_names(html) == ["Internal", "Public", "Confidential", "Highly Confidential"]
    options = _classification_options(admin_client.get("/assets/new?category=hardware").text)
    assert options.index("Internal") < options.index("Public")

    assert _post(admin_client, f"{PAGE}/{internal_id}/move", {"direction": "down"}).status_code == 303
    assert _table_names(admin_client.get(PAGE).text) == DEFAULTS

    public_id = _level_id(db, "Public")
    assert _post(admin_client, f"{PAGE}/{public_id}/move", {"direction": "up"}).status_code == 303
    assert _table_names(admin_client.get(PAGE).text) == DEFAULTS


# ---------------------------------------------------------------------------
# deactivate / activate
# ---------------------------------------------------------------------------

def test_deactivated_level_disappears_from_new_choices_but_stays_on_its_assets(admin_client, db, make_asset):
    asset = make_asset(name="Legacy laptop", classification="Internal")
    make_asset(name="Found", discovered=True, classification=None, source="defender")
    internal_id = _level_id(db, "Internal")

    assert _post(admin_client, f"{PAGE}/{internal_id}/active", {"active": "0"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert ("Internal deactivated. Assets that have it keep it; "
            "it is no longer offered for new choices.") in page
    assert text(dict(_rows(page))["Internal"]["Status"]) == "Inactive"

    assert "Internal" not in _classification_options(admin_client.get("/assets/new?category=hardware").text)
    assert not document_fromstring(admin_client.get("/discovered").text).xpath("//option[@value='Internal']")
    group = filter_group(admin_client.get("/assets?fb=classification&fbop=is").text, "Classification is")
    box = one(group.xpath(".//input[@type='checkbox'][@name='classification'][@value='Internal']"), "Internal")
    assert text(box.getparent()) == "Internal (inactive)" and "checked" not in box.attrib

    edit = f"/assets/{asset.id}/edit"
    revision = one(document_fromstring(admin_client.get(edit).text).xpath("//input[@name='revision']"), "revision")
    token = revision.get("value", "")
    assert re.fullmatch("[0-9a-f]+", token)
    response = _post(admin_client, edit, {
        "revision": token, "name": "Legacy laptop", "category": "hardware", "lifecycle_stage": "in_use",
        "currency": "GBP", "classification": "Internal",
    })
    assert response.status_code == 303
    assert db.get(Asset, asset.id).classification == "Internal"

    assert _post(admin_client, f"{PAGE}/{internal_id}/active", {"active": "1"}).status_code == 303
    assert "Internal activated." in admin_client.get(PAGE).text
    assert "Internal" in _classification_options(admin_client.get("/assets/new?category=hardware").text)


def test_the_last_active_level_must_stay_active(admin_client, db):
    for name in ["Internal", "Public", "Confidential"]:
        level_id = _level_id(db, name)
        assert _post(admin_client, f"{PAGE}/{level_id}/active", {"active": "0"}).status_code == 303
    hc_id = _level_id(db, "Highly Confidential")
    assert _post(admin_client, f"{PAGE}/{hc_id}/active", {"active": "0"}).status_code == 303
    page = admin_client.get(PAGE).text
    assert "At least one level must stay active." in page
    assert db.get(ClassificationLevel, hc_id).is_active is True


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def test_delete_is_refused_while_an_asset_carries_the_level(admin_client, db, make_asset):
    make_asset(name="Confidential doc", classification="Confidential")
    level_id = _level_id(db, "Confidential")
    assert _post(admin_client, f"{PAGE}/{level_id}/delete").status_code == 303
    page = admin_client.get(PAGE).text
    assert "Confidential is on 1 asset" in page
    assert "Confidential" in cls.all_names(db)


def test_delete_removes_an_unused_level_and_audits_it(admin_client, db):
    level_id = _level_id(db, "Public")
    assert _post(admin_client, f"{PAGE}/{level_id}/delete").status_code == 303
    assert "Deleted Public." in admin_client.get(PAGE).text
    assert cls.all_names(db) == ["Internal", "Confidential", "Highly Confidential"]
    entry = (db.query(AuditEvent)
             .filter(AuditEvent.entity_type == "classification", AuditEvent.action == "delete")
             .order_by(AuditEvent.id.desc()).first())
    assert entry is not None and entry.summary == "Deleted classification level Public"


# ---------------------------------------------------------------------------
# dashboard ordering
# ---------------------------------------------------------------------------

def test_dashboard_breakdown_follows_the_level_rank(admin_client, db, make_asset, app):
    make_asset(name="Public flyer", classification="Public")
    for n in range(3):
        make_asset(name=f"Secret {n}", classification="Confidential")
    for n in range(5):
        make_asset(name=f"Legacy {n}", classification="Legacy")
    make_asset(name="No level", classification=None)

    order = _dashboard_labels(admin_client.get("/").text)
    assert order == ["Public", "Confidential", "Legacy", "Unclassified"]
    metrics = reports.dashboard_metrics(db)
    assert [label for label, _ in metrics["by_classification"]] == order
    assert dict(metrics["by_classification"]) == {"Public": 1, "Confidential": 3, "Legacy": 5, "Unclassified": 1}


# ---------------------------------------------------------------------------
# CSV import
# ---------------------------------------------------------------------------

def test_csv_import_dry_run_refuses_an_inactive_level(admin_client, db):
    internal_id = _level_id(db, "Internal")
    assert _post(admin_client, f"{PAGE}/{internal_id}/active", {"active": "0"}).status_code == 303
    csv_text = "asset_tag,name,category,classification\n,Old laptop,hardware,Internal\n"
    response = admin_client.post(
        "/import/assets",
        data={"csrf_token": admin_client.csrf_token},
        files={"file": ("assets.csv", csv_text.encode("utf-8"), "text/csv")},
    )
    assert response.status_code == 200
    assert "Classification must be one of" in response.text
    assert "1 rows with errors" in response.text
    assert db.query(Asset).count() == 0


def test_a_level_named_unclassified_never_absorbs_assets_with_no_classification(db, make_asset):
    """Review of B1: blank classifications were counted under the label "Unclassified", so a level
    of that name (used by some schemes as the lowest level) silently gained every unclassified asset."""
    from app.register.services import classification as cls
    from app.reporting.services import reports

    cls.add(db, "Unclassified", "Lowest level in this scheme", "admin@example.test")
    db.commit()
    make_asset(name="Labelled", classification="Unclassified")
    make_asset(name="Blank one", classification=None)
    make_asset(name="Blank two", classification="")
    breakdown = reports.dashboard_metrics(db)["by_classification"]
    assert breakdown == [("Unclassified", 1), ("No classification", 2)]
