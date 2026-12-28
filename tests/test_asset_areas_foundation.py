"""Asset areas (2.51.0, docs/PEOPLE-AREAS-SPEC.md design calls 10 to 12): an area page is All assets with the area's
categories, so it shows exactly what All assets shows the same person with the same filter; empty areas are hidden; a
custom category sits in Other unless an admin chose its area."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.models import AssetTag, Category, User
from app.register.services import areas, tags
from tests.html_query import asset_tags
from tests import paid_rows


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def _tags(client, url) -> list[str]:
    response = client.get(url)
    assert response.status_code == 200, url
    return sorted(asset_tags(response.text, r".+"))


@pytest.fixture()
def estate(db, make_asset):
    office = tags.create_tag(db, "Office A", "test")
    db.commit()
    rows = {
        "laptop": make_asset(name="Laptop", category="hardware"),
        "vm": make_asset(name="Build VM", category="virtual"),
        "hidden_laptop": make_asset(name="Hidden laptop", category="hardware"),
        "app": make_asset(name="Payroll", category="enterprise_app"),
        "svc": make_asset(name="svc-backup", category="service_account"),
        "site": make_asset(name="Finance site", category="sharepoint_site"),
    }
    for key in ("laptop", "vm", "app"):
        db.add(AssetTag(asset_id=rows[key].id, tag_id=office.id))
    db.commit()
    tags.refresh_copies(db, [r.id for r in rows.values()])
    people = {}
    for role in ("viewer", "editor", "admin", "staff"):
        person = User(email=f"{role}@areas.test", display_name=role, role=role, is_active=True)
        db.add(person)
        people[role] = person
    limited = User(email="limited@areas.test", display_name="Limited", role="viewer", is_active=True)
    db.add(limited)
    db.flush()
    paid_rows.set_limits(db, [office.id], "test", user=limited)
    db.commit()
    people["limited"] = limited
    return rows, people


def test_the_area_map_covers_every_built_in_category_once():
    from app import constants

    placed = [c for _label, cats in areas.AREAS.values() for c in cats]
    assert len(placed) == len(set(placed))
    assert set(constants.CATEGORIES) <= set(placed)


@pytest.mark.parametrize("key, expected", [
    ("hardware", ["hardware", "virtual"]), ("cloud", ["cloud_service", "enterprise_app"]),
    ("identities", ["certificate", "service_account", "ai_agent", "mailbox"]),
    ("data", ["information", "record", "sharepoint_site"]),
])
def test_an_area_holds_its_categories(db, key, expected):
    assert sorted(areas.categories_in(db, key)) == sorted(expected)


def test_an_unknown_area_answers_404(app, db, estate):
    _rows, people = estate
    client = _client(app, people["admin"])
    for key in ("nowhere", "HARDWARE", "hardware%00", "hardware."):
        assert client.get(f"/assets/area/{key}").status_code == 404


@pytest.mark.parametrize("who", ["viewer", "editor", "admin", "limited"])
@pytest.mark.parametrize("key", ["hardware", "cloud", "identities", "data", "other"])
def test_an_area_page_lists_exactly_what_all_assets_lists_for_that_person(app, db, estate, who, key):
    _rows, people = estate
    client = _client(app, people[who])
    response = client.get(f"/assets/area/{key}")
    assert response.status_code == 303
    target = response.headers["location"]
    assert target.startswith("/assets?") and target.endswith(f"area={key}")
    same = "/assets?" + "&".join(f"category={c}" for c in areas.categories_in(db, key))
    assert _tags(client, target) == _tags(client, same)


def test_a_limited_person_sees_only_their_tagged_assets_in_an_area(app, db, estate):
    rows, people = estate
    shown = _tags(_client(app, people["limited"]), _client(app, people["limited"]).get(
        "/assets/area/hardware").headers["location"])
    assert shown == sorted([rows["laptop"].asset_tag, rows["vm"].asset_tag])


def test_staff_cannot_open_an_area(app, db, estate):
    _rows, people = estate
    assert _client(app, people["staff"]).get("/assets/area/hardware").status_code == 403


def test_empty_areas_are_hidden_and_the_limit_applies(app, db, estate):
    assert areas.visible_areas(db) == ["hardware", "cloud", "identities", "data"]
    _rows, people = estate
    from app.platform.services import access

    assert access.install(db, people["limited"])  # the limit sign-in installs on the request's session
    try:
        assert areas.visible_areas(db) == ["hardware", "cloud"]
    finally:
        access.install(db, None)


def test_a_custom_category_sits_in_other_until_an_admin_chooses(db):
    db.add(Category(key="badge", label="Door badge", tag_prefix="BDG", built_in=False, is_active=True, rank=999))
    db.commit()
    assert "badge" in areas.categories_in(db, "other")
    db.get(Category, "badge").area = "hardware"
    db.commit()
    assert "badge" in areas.categories_in(db, "hardware") and "badge" not in areas.categories_in(db, "other")
    db.get(Category, "badge").area = "not-an-area"
    db.commit()
    assert "badge" in areas.categories_in(db, "other")  # anything else falls back to Other


def test_the_area_name_never_filters_and_a_custom_category_follows_its_area(app, db, estate, make_asset):
    """``area`` only names the page: a custom category an admin put in Hardware is on the Hardware page, and a crafted
    address pairing an area with another area's category lists what the category filter says (call 10)."""
    rows, people = estate
    db.add(Category(key="badge", label="Door badge", tag_prefix="BDG", built_in=False, is_active=True, rank=999,
                    area="hardware"))
    db.commit()
    from app.register.services import categories as category_service

    category_service.invalidate(db)
    badge = make_asset(name="Front door badge", category="badge")
    client = _client(app, people["admin"])
    target = client.get("/assets/area/hardware").headers["location"]
    assert badge.asset_tag in _tags(client, target)
    crafted = _tags(client, "/assets?category=software&area=hardware")
    assert crafted == _tags(client, "/assets?category=software")
