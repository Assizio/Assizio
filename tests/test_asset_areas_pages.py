"""The asset area pages and the categories page (2.51.0 or later, Task X3; docs/PEOPLE-AREAS-SPEC.md calls 10, 12 and 14).

An area page is the All assets list with the area's categories: its heading, a way back to All assets, its own
columns and, for those who may open it, its own page. The categories page sets the area of a custom category and
audits the change. The helpers follow tests/test_asset_areas_foundation.py.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AssetTag, AuditEvent, User
from app.platform.services import entitlements
from app.register.services import areas, area_columns
from app.register.services import categories as cats
from app.register.services import tags
from tests.html_query import asset_tags, one, text
from tests import paid_rows

PAGE = "/admin/categories"
ACTOR = "admin@example.test"


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def _page(client, path: str):
    """GET a page, following the one redirect an area address makes (to the All assets list)."""
    response = client.get(path)
    if response.status_code == 303:
        response = client.get(response.headers["location"])
    assert response.status_code == 200, path
    return response


def _tags(client, path: str) -> list[str]:
    return sorted(asset_tags(_page(client, path).text, r".+"))


def _post(client, path: str, data: dict):
    return client.post(path, data={**data, "csrf_token": client.csrf_token})


def _fresh(db):
    cats.invalidate(db)
    return cats.registry(db)


def _latest_category_update(db, key: str) -> AuditEvent | None:
    return (db.query(AuditEvent)
            .filter(AuditEvent.entity_type == "category", AuditEvent.action == "update",
                    AuditEvent.summary.endswith(f"({key})"))
            .order_by(AuditEvent.id.desc()).first())


@pytest.fixture()
def estate(db, make_asset):
    office = tags.create_tag(db, "Office A", "test")
    db.commit()
    rows = {
        "laptop": make_asset(name="Laptop", category="hardware"),
        "vm": make_asset(name="Build VM", category="virtual"),
        "hidden_laptop": make_asset(name="Hidden laptop", category="hardware"),
        "app": make_asset(name="Payroll", category="enterprise_app"),
        "word": make_asset(name="Word", category="software"),
        "svc": make_asset(name="svc-backup", category="service_account"),
    }
    for key in ("laptop", "vm", "app"):
        db.add(AssetTag(asset_id=rows[key].id, tag_id=office.id))
    db.commit()
    tags.refresh_copies(db, [r.id for r in rows.values()])
    people = {}
    for role in ("viewer", "editor", "admin"):
        person = User(email=f"{role}@pages.test", display_name=role.title(), role=role, is_active=True)
        db.add(person)
        people[role] = person
    limited = User(email="limited@pages.test", display_name="Limited", role="viewer", is_active=True)
    db.add(limited)
    db.flush()
    paid_rows.set_limits(db, [office.id], "test", user=limited)
    db.commit()
    people["limited"] = limited
    return rows, people


# ---------------------------------------------------------------------------
# the area page
# ---------------------------------------------------------------------------

def _heading(page, expected):
    doc = document_fromstring(page)
    heading = one(doc.xpath("//h1"), "page heading")
    assert text(heading) == expected
    return one([p for p in heading.iterancestors() if "page-head" in p.classes], "page head")


def _back_link(head):
    # DDR-013: the way back to All assets is the panel's "All assets" item, not a header button.
    assert not head.xpath(".//a[@href='/assets']")


def _area_link(page, href, label):
    link = one([a for a in document_fromstring(page).xpath("//p/a[@href=$url]", url=href)
                if "help" in a.getparent().classes], label)
    assert text(link) == label and text(link.getparent()) == f"Pages in this area: {label}"


def _pager_link(page, label):
    pager = one(document_fromstring(page).find_class("pager"), "pager")
    link = one([a for a in pager.xpath(".//a[@href]") if text(a) == label], label)
    href = link.get("href")
    assert ("area", "hardware") in parse_qsl(urlsplit(href).query)
    return href


def test_the_hardware_page_has_its_heading_a_way_back_and_the_warranty_column(app, estate):
    _rows, people = estate
    html = _page(_client(app, people["admin"]), "/assets/area/hardware").text
    head = _heading(html, "Hardware")
    assert "<title>Hardware &middot;" in html
    _back_link(head)
    assert text(one(head.find_class("page-sub"), "purpose")) == (
        "Part of All assets: the same list, filtered to this area's categories.")
    assert "c-warranty" in html


def test_the_software_page_leaves_out_warranty_and_shows_licences_to_an_editor_only(app, estate):
    _rows, people = estate
    editor = _page(_client(app, people["editor"]), "/assets/area/software").text
    assert "c-warranty" not in editor
    _heading(editor, "Software")
    _area_link(editor, "/licences", "Licences")
    viewer = _page(_client(app, people["viewer"]), "/assets/area/software").text
    assert "Pages in this area" not in viewer
    assert "/licences" not in viewer


def test_all_assets_still_shows_every_column_and_its_heading(app, estate):
    _rows, people = estate
    html = _page(_client(app, people["admin"]), "/assets").text
    _heading(html, "Assets")
    assert "c-warranty" in html and "c-stage" in html
    assert "Part of All assets" not in html
    assert "Pages in this area" not in html


def test_the_area_columns_map_leaves_out_what_each_area_does_not_use():
    assert area_columns.hidden_for("hardware") == frozenset()
    assert area_columns.hidden_for("software") == frozenset({"warranty", "tools", "health"})
    assert area_columns.hidden_for("identities") == frozenset({"warranty", "tools", "health"})
    assert area_columns.hidden_for("other") == frozenset({"tools", "health"})
    assert area_columns.hidden_for(None) == frozenset()
    assert area_columns.hidden_for("nowhere") == frozenset()


@pytest.mark.parametrize("who", ["admin", "viewer", "limited"])
@pytest.mark.parametrize("key", ["hardware", "software", "cloud", "other"])
def test_an_area_page_lists_the_rows_all_assets_lists_for_that_person(app, db, estate, who, key):
    _rows, people = estate
    client = _client(app, people[who])
    same = "/assets?" + "&".join(f"category={c}" for c in areas.categories_in(db, key))
    assert _tags(client, f"/assets/area/{key}") == _tags(client, same)


def test_a_limited_person_sees_only_their_tagged_assets_on_the_hardware_page(app, estate):
    rows, people = estate
    shown = _tags(_client(app, people["limited"]), "/assets/area/hardware")
    assert shown == sorted([rows["laptop"].asset_tag, rows["vm"].asset_tag])


def test_the_pager_of_an_area_page_keeps_the_area(admin_client, db, make_asset):
    for n in range(51):
        make_asset(name=f"Laptop {n}", category="hardware")
    first = _page(admin_client, "/assets/area/hardware").text
    nxt = _pager_link(first, "Next")
    assert ("page", "2") in parse_qsl(urlsplit(nxt).query)
    second = _page(admin_client, nxt).text
    assert "Page 2 of 2" in second
    _pager_link(second, "Previous")


def test_an_area_page_works_with_plain_links_and_no_script_or_inline_style(admin_client):
    html = _page(admin_client, "/assets/area/identities").text
    _back_link(one(document_fromstring(html).find_class("page-head"), "page head"))
    if entitlements.current(admin_client.app).can_read("identity"):
        _area_link(html, "/directory", "Microsoft 365")
    else:  # #1006: the public Core has no such page
        assert not document_fromstring(html).xpath("//a[starts-with(@href, '/directory')]")
    for banned in ('style="', " onclick=", " onchange="):
        assert banned not in html


# ---------------------------------------------------------------------------
# the categories page: the area of a custom category
# ---------------------------------------------------------------------------

@pytest.fixture()
def badge(db):
    cats.add(db, "Door badge", "BDG", "", [], ACTOR, key="badge")
    db.commit()


def _edit_form(**overrides) -> dict:
    return {"label": "Door badge", "tag_prefix": "BDG", "subtypes": "", "area": "hardware", **overrides}


def test_an_admin_moves_a_custom_category_to_hardware_and_the_audit_names_both_areas(admin_client, db, badge):
    assert "badge" in areas.categories_in(db, "other")
    response = _post(admin_client, f"{PAGE}/badge/edit", _edit_form())
    assert response.status_code == 303
    db.expire_all()
    assert "badge" in areas.categories_in(db, "hardware")
    assert "badge" not in areas.categories_in(db, "other")
    entry = _latest_category_update(db, "badge")
    assert entry is not None and entry.changes == {"area": ["other", "hardware"]}


def test_a_save_that_also_renames_writes_the_area_into_the_same_audit_entry(admin_client, db, badge):
    response = _post(admin_client, f"{PAGE}/badge/edit", _edit_form(label="Door badges"))
    assert response.status_code == 303
    db.expire_all()
    assert "badge" in areas.categories_in(db, "hardware")
    entry = _latest_category_update(db, "badge")
    assert entry.summary == "Edited category Door badges (badge)"
    assert entry.changes == {"label": ["Door badge", "Door badges"], "area": ["other", "hardware"]}
    assert db.query(AuditEvent).filter(AuditEvent.entity_type == "category", AuditEvent.action == "update",
                                       AuditEvent.summary.endswith("(badge)")).count() == 1


def test_an_area_outside_the_list_is_refused_and_changes_nothing(admin_client, db, badge):
    response = _post(admin_client, f"{PAGE}/badge/edit", _edit_form(area="nowhere", label="Door badges"))
    assert response.status_code == 200
    assert "Choose an area from the list." in response.text
    db.expire_all()
    assert "badge" in areas.categories_in(db, "other")
    assert _fresh(db).label("badge") == "Door badge"


def test_an_area_posted_for_a_built_in_category_is_refused_and_changes_nothing(admin_client, db):
    response = _post(admin_client, f"{PAGE}/hardware/edit",
                     {"label": "Hardware", "tag_prefix": "HW", "subtypes": "", "area": "software"})
    assert response.status_code == 200
    assert "Choose an area from the list." in response.text
    db.expire_all()
    assert "hardware" in areas.categories_in(db, "hardware")
    assert "hardware" not in areas.categories_in(db, "software")


def test_a_save_without_an_area_field_leaves_the_area_as_it_is(admin_client, db, badge):
    assert _post(admin_client, f"{PAGE}/badge/edit", _edit_form(area="hardware")).status_code == 303
    response = _post(admin_client, f"{PAGE}/badge/edit", {"label": "Door badge", "tag_prefix": "BDG", "subtypes": ""})
    assert response.status_code == 303
    db.expire_all()
    assert "badge" in areas.categories_in(db, "hardware")


def test_the_edit_form_of_a_custom_category_offers_the_six_areas_with_its_own_selected(admin_client, badge):
    html = admin_client.get(f"{PAGE}/badge/edit").text
    doc = document_fromstring(html)
    area = one(doc.xpath("//select[@id='area' and @name='area']"), "area selector")
    assert text(one(doc.xpath("//label[@for='area']"), "area label")) == "Area"
    assert [(o.get("value"), text(o)) for o in area.xpath(".//option[@selected]")] == [("other", "Other")]
    assert text(one(area.xpath(".//option[@value='hardware' and not(@selected)]"), "hardware option")) == "Hardware"
    assert text(one(area.getparent().find_class("help"), "area help")) == (
        "Where this category's assets appear under Assets. All assets always lists them.")


def test_the_edit_form_of_a_built_in_category_shows_its_area_as_text(admin_client):
    html = admin_client.get(f"{PAGE}/hardware/edit").text
    assert 'name="area"' not in html
    doc = document_fromstring(html)
    assert not doc.xpath("//*[@name='area']")
    label = one([s for s in doc.xpath("//p/strong") if text(s) == "Area:"], "area label")
    assert text(label.getparent()) == "Area: Hardware"


def test_editors_are_refused_the_categories_page_and_the_area_choice(app, db):
    editor = User(email="editor@pages.test", display_name="Editor", role="editor", is_active=True)
    db.add(editor)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    token = client.post(f"/test/sign-in/{editor.id}").json()["csrf"]
    assert client.get(PAGE).status_code == 403
    assert client.get(f"{PAGE}/hardware/edit").status_code == 403
    refused = client.post(f"{PAGE}/hardware/edit", data={"csrf_token": token, "label": "Hardware",
                                                         "tag_prefix": "HW", "subtypes": "", "area": "software"})
    assert refused.status_code == 403
    assert "hardware" in areas.categories_in(db, "hardware")
