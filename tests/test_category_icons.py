"""Category icons (2.40.0, docs/SIDE-PANELS-SPEC.md, design calls 16 to 18): the fixed list, the check on every save,
the built-ins' icons from migration 0029, what an unknown stored key shows, and which subtypes have their own icon."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.models import Category
from app.register.services import categories, category_icons

ROOT = Path(__file__).resolve().parents[1]
SPRITE = (ROOT / "app" / "static" / "icons" / "sprite.svg").read_text()


def _migration():
    path = ROOT / "app" / "migrations" / "versions" / "0001_initial.py"
    spec = importlib.util.spec_from_file_location("m0001", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_migration_gives_every_built_in_the_icon_the_code_names():
    expected = {row["key"]: row["icon"] for row in _migration().SEED_CATEGORIES}
    assert expected == category_icons.BUILT_IN
    assert set(category_icons.BUILT_IN.values()) <= set(category_icons.ICONS)


def test_every_built_in_category_has_its_icon_after_the_upgrade(db):
    rows = {row.key: row.icon for row in db.query(Category).filter(Category.built_in.is_(True))}
    assert rows and rows == {key: category_icons.BUILT_IN[key] for key in rows}
    assert set(rows) == set(category_icons.BUILT_IN)
    reg = categories.registry(db)
    assert reg.icon("hardware") == "chip" and reg.icon("record") == "file"
    assert reg.icon("no_such_category") == category_icons.DEFAULT


@pytest.mark.parametrize("key", list(category_icons.ICONS))
def test_every_icon_in_the_list_is_in_the_sprite(key):
    assert f'id="{category_icons.ICONS[key][1]}"' in SPRITE


@pytest.mark.parametrize("bad", ["../sprite.svg#i-x", "i-tag", "TAG", "javascript:alert(1)", "x" * 31,
                                 "/static/icons/sprite.svg#i-tag", "<svg>", "chip\nlaptop", "data:image/svg+xml,x"])
def test_clean_icon_refuses_anything_outside_the_list(bad):
    with pytest.raises(category_icons.IconError):
        category_icons.clean_icon(bad)


def test_clean_icon_takes_a_blank_choice_as_the_tag_icon():
    assert category_icons.clean_icon("") == "tag" and category_icons.clean_icon(None) == "tag"
    assert category_icons.clean_icon("laptop") == "laptop" and category_icons.clean_icon(" laptop ") == "laptop"
    assert category_icons.clean_icon(7) == "tag"   # never a form value; code passing nothing gets the default


def test_add_and_update_refuse_an_icon_outside_the_list(db):
    with pytest.raises(categories.CategoryError, match="Choose an icon from the list."):
        categories.add(db, "Lab kit", "LAB", "", [], "admin@example.test", icon="../../etc/passwd")
    db.rollback()
    row = categories.add(db, "Lab kit", "LAB", "", [], "admin@example.test")
    db.commit()
    assert row.icon == "tag"
    with pytest.raises(categories.CategoryError, match="Choose an icon from the list."):
        categories.update(db, "lab_kit", "Lab kit", "LAB", "", "admin@example.test", hidden_fields=[], icon="i-x")
    db.rollback()
    assert db.get(Category, "lab_kit").icon == "tag"
    assert categories.update(db, "lab_kit", "Lab kit", "LAB", "", "admin@example.test", hidden_fields=[], icon="server")
    db.commit()
    assert categories.registry(db).icon("lab_kit") == "server"
    # None leaves the icon alone (a form that does not send one).
    assert not categories.update(db, "lab_kit", "Lab kit", "LAB", "", "admin@example.test", hidden_fields=[])
    assert db.get(Category, "lab_kit").icon == "server"


def test_a_built_in_category_can_change_its_icon_and_the_change_is_audited(db):
    assert categories.update(db, "facility", "Facility", "FAC", "Office", "admin@example.test", icon="planet")
    db.commit()
    assert categories.registry(db).icon("facility") == "planet"
    from app.models import AuditEvent
    event = db.query(AuditEvent).filter(AuditEvent.entity_type == "category").order_by(AuditEvent.id.desc()).first()
    assert event is not None and "icon" in (event.changes or {})


def test_an_unknown_stored_key_shows_the_tag_icon(db):
    categories.add(db, "Odd kit", "ODD", "", [], "admin@example.test", icon="crystal")
    db.commit()
    db.query(Category).filter(Category.key == "odd_kit").update({"icon": "rm -rf"})
    db.commit()
    categories.invalidate(db)
    assert categories.registry(db).icon("odd_kit") == "tag"
    assert category_icons.symbol("rm -rf") == "i-tag"


@pytest.mark.parametrize("subtype,expected", [
    ("Laptop", "laptop"), (" laptop ", "laptop"), ("LAPTOP", "laptop"), ("Network   device", "network"),
    ("Mobile device", "phone"), ("Tablet", "tablet"), ("Server", "server"), ("Desktop", "desktop"),
    ("Laptops", "chip"), ("Peripheral", "chip"), ("", "chip"), (None, "chip"),
])
def test_hardware_subtypes_with_their_own_icon(subtype, expected):
    assert category_icons.icon_for("chip", "hardware", subtype) == expected


def test_subtype_icons_are_for_hardware_only():
    assert category_icons.icon_for("layers", "virtual", "Server") == "layers"
    assert category_icons.icon_for("tag", "lab_kit", "Laptop") == "tag"
    assert category_icons.icon_for("bogus", "virtual", "Laptop") == "tag"


def test_the_category_form_refuses_an_icon_outside_the_list_and_keeps_the_old_one(admin_client, db):
    page = admin_client.get("/admin/categories/hardware/edit")
    assert page.status_code == 200
    response = admin_client.post("/admin/categories/hardware/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "Hardware", "tag_prefix": "HW", "subtypes": "Laptop",
        "icon": "https://example.test/x.svg"})
    assert response.status_code == 200
    assert "Choose an icon from the list." in response.text
    db.expire_all()
    assert db.get(Category, "hardware").icon == "chip"
    ok = admin_client.post("/admin/categories/hardware/edit", data={
        "csrf_token": admin_client.csrf_token, "label": "Hardware", "tag_prefix": "HW", "subtypes": "Laptop",
        "icon": "laptop"})
    assert ok.status_code == 303
    db.expire_all()
    assert db.get(Category, "hardware").icon == "laptop"


def test_adding_a_category_through_the_form_checks_the_icon(admin_client, db):
    bad = admin_client.post("/admin/categories", data={
        "csrf_token": admin_client.csrf_token, "label": "Robots", "tag_prefix": "ROB", "icon": "../robot"})
    assert bad.status_code == 200 and "Choose an icon from the list." in bad.text
    assert db.get(Category, "robots") is None
    good = admin_client.post("/admin/categories", data={
        "csrf_token": admin_client.csrf_token, "label": "Robots", "tag_prefix": "ROB", "icon": "register"})
    assert good.status_code == 303
    db.expire_all()
    assert db.get(Category, "robots").icon == "register"
