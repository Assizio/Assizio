"""Categories foundation (1.4.0): migration seed, registry, admin rules, asset validation and tags."""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import text

from app import constants, migrate
from app.db import make_session_factory
from app.models import Asset, AuditEvent, Category
from app.register.services import categories as cats
from app.register.services.assets import apply_asset_form, hidden_fields, next_asset_tag

ACTOR = "admin@example.test"


def _form(**overrides: str) -> dict[str, str]:
    base = {"name": "Thing", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    base.update(overrides)
    return base


# ---------------------------------------------------------------------- seed and registry
def test_seed_matches_the_1_3_constants_exactly(db):
    reg = cats.registry(db)
    assert list(reg.categories) == list(constants.CATEGORIES)
    assert reg.categories == {k: (v[0], v[1], list(v[2])) for k, v in constants.CATEGORIES.items()}
    assert reg.hidden_fields == {k: tuple(v) for k, v in constants.CATEGORY_HIDDEN_FIELDS.items()}
    assert reg.field_labels == constants.CATEGORY_FIELD_LABELS
    assert reg.detail_fields == {k: [tuple(x) for x in v] for k, v in constants.CATEGORY_DETAIL_FIELDS.items()}
    assert all(c.built_in and c.is_active for c in reg.entries.values())



def test_registry_is_cached_per_session_and_dropped_on_write_and_rollback(db):
    first = cats.registry(db)
    assert cats.registry(db) is first
    cats.update(db, "hardware", "Devices", "HW", ["Laptop"], ACTOR)
    second = cats.registry(db)
    assert second is not first and second.label("hardware") == "Devices"
    db.rollback()
    assert cats.registry(db).label("hardware") == "Hardware"


def test_registry_lookups_tolerate_unknown_keys():
    reg = cats.Registry({})
    assert reg.label("nope") == "nope" and reg.hidden("nope") == () and reg.details("nope") == []
    assert reg.field_label("nope", "model", "Model") == "Model"
    with pytest.raises(KeyError):
        reg.prefix("nope")


# ---------------------------------------------------------------------- built-in edits
def test_built_in_can_be_relabelled_reprefixed_and_given_new_subtypes(db, make_asset):
    old = make_asset(name="Old laptop", category="hardware")
    assert old.asset_tag.startswith("HW-")
    assert cats.update(db, "hardware", "Devices", "dev", "Laptop\nDesktop\n\nlaptop\nPrinter", ACTOR) is True
    db.commit()
    reg = cats.registry(db)
    assert reg.categories["hardware"] == ("Devices", "DEV", ["Laptop", "Desktop", "Printer"])
    assert next_asset_tag(db, "hardware") == "DEV-000001"
    db.rollback()
    assert db.get(Asset, old.id).asset_tag.startswith("HW-")  # existing tags keep their prefix
    event = db.query(AuditEvent).filter_by(entity_type="category").one()
    assert event.changes["label"] == ["Hardware", "Devices"] and "(hardware)" in event.summary


def test_built_in_field_rules_cannot_change(db):
    with pytest.raises(cats.CategoryError, match="keep their field rules"):
        cats.update(db, "hardware", "Hardware", "HW", "", ACTOR, hidden_fields=["serial_number"])
    same = list(constants.CATEGORY_HIDDEN_FIELDS["software"])
    cats.update(db, "software", "Software", "SW", "", ACTOR, hidden_fields=same)  # unchanged is fine


def test_unchanged_save_writes_no_audit(db):
    subs = constants.CATEGORIES["facility"][2]
    assert cats.update(db, "facility", "Facility", "FAC", subs, ACTOR) is False
    assert db.query(AuditEvent).filter_by(entity_type="category").count() == 0


@pytest.mark.parametrize("prefix,message", [
    ("H", "2 to 6"), ("TOOLONGX", "2 to 6"), ("1AB", "2 to 6"), ("H-W", "2 to 6"), ("SW", "already used"), ("sw", "already used"),
])
def test_bad_or_duplicate_prefixes_are_refused(db, prefix, message):
    with pytest.raises(cats.CategoryError, match=message):
        cats.update(db, "hardware", "Hardware", prefix, "", ACTOR)


def test_prefix_already_in_another_categorys_tags_is_refused(db, make_asset):
    asset = make_asset(name="Lab kit", category="facility")
    asset.asset_tag = "LAB-000007"
    db.commit()
    with pytest.raises(cats.CategoryError, match="already have LAB- tags"):
        cats.update(db, "hardware", "Hardware", "LAB", "", ACTOR)
    cats.update(db, "facility", "Facility", "LAB", "", ACTOR)  # its own tags are fine
    db.commit()
    assert next_asset_tag(db, "facility") == "LAB-000008"


@pytest.mark.parametrize("label,message", [("", "required"), ("x" * 101, "at most 100"), ("Soft\nware", "not allowed"), ("software", "already exists")])
def test_bad_labels_are_refused(db, label, message):
    with pytest.raises(cats.CategoryError, match=message):
        cats.update(db, "hardware", label, "HW", "", ACTOR)


def test_subtype_limits():
    assert cats.parse_subtypes(" A \r\nB\n\na\n") == ["A", "B"]
    with pytest.raises(cats.CategoryError, match="at most 100"):
        cats.parse_subtypes("x" * 101)
    with pytest.raises(cats.CategoryError, match="At most 50"):
        cats.parse_subtypes("\n".join(f"s{i}" for i in range(51)))


# ---------------------------------------------------------------------- custom categories
def test_custom_category_gets_a_slug_key_and_its_hidden_fields_apply(db, settings):
    row = cats.add(db, "Lab equipment!", "lab", "Oscilloscope\nAnalyser", ["serial_number", "warranty_end", "warranty_end"], ACTOR)
    db.commit()
    assert row.key == "lab_equipment" and row.tag_prefix == "LAB" and not row.built_in
    assert cats.registry(db).hidden("lab_equipment") == ("warranty_end", "serial_number")
    assert hidden_fields("lab_equipment", db) == ("warranty_end", "serial_number")
    asset = Asset(asset_tag=next_asset_tag(db, "lab_equipment"))
    assert asset.asset_tag == "LAB-000001"
    errors = apply_asset_form(asset, _form(category="lab_equipment", serial_number="S1", warranty_end="not-a-date"), db, settings)
    assert errors == [] and asset.serial_number is None and asset.category == "lab_equipment"
    assert db.query(AuditEvent).filter_by(entity_type="category", action="create").count() == 1


def test_custom_category_rules(db):
    with pytest.raises(cats.CategoryError, match="Unknown field"):
        cats.add(db, "Lab", "LAB", "", ["password_hash"], ACTOR)
    with pytest.raises(cats.CategoryError, match="already exists"):
        cats.add(db, "Hardware", "HWX", "", [], ACTOR)
    with pytest.raises(cats.CategoryError, match="key hardware already exists"):
        cats.add(db, "Hardware kit", "HWK", "", [], ACTOR, key="hardware")
    with pytest.raises(cats.CategoryError, match="Key must be"):
        cats.add(db, "Lab", "LAB", "", [], ACTOR, key="Bad Key")
    assert cats.slug_for("123 Things") == "custom_123_things"
    cats.add(db, "Lab", "LAB", "", ["serial_number"], ACTOR)
    cats.update(db, "lab", "Lab", "LAB", "", ACTOR, hidden_fields=["model"])  # custom rules can change
    assert cats.registry(db).hidden("lab") == ("model",)


# ---------------------------------------------------------------------- hide, move, delete
def test_hidden_category_is_refused_for_new_assets_but_kept_on_existing_ones(db, settings, make_asset):
    keeper = make_asset(name="Desk", category="facility")
    cats.set_active(db, "facility", False, ACTOR)
    db.commit()
    new = Asset(asset_tag="FAC-900001")
    assert "Category must be one of the known categories." in apply_asset_form(new, _form(category="facility"), db, settings)
    assert apply_asset_form(keeper, _form(category="facility"), db, settings) == []
    reg = cats.registry(db)
    assert ("facility", "Facility") not in reg.choices()
    assert reg.choices("facility")[-1] == ("facility", "Facility (hidden)")
    assert ("facility", "Facility (hidden)") in reg.filter_choices()


def test_last_available_category_stays(db):
    keys = list(cats.registry(db).categories)
    for key in keys[:-1]:
        cats.set_active(db, key, False, ACTOR)
    with pytest.raises(cats.CategoryError, match="At least one category"):
        cats.set_active(db, keys[-1], False, ACTOR)


def test_move_and_delete(db, make_asset):
    keys = list(cats.registry(db).categories)
    assert cats.move(db, keys[0], "up", ACTOR) is False
    assert cats.move(db, keys[1], "up", ACTOR) is True
    assert list(cats.registry(db).categories)[:2] == [keys[1], keys[0]]
    with pytest.raises(cats.CategoryError, match="cannot be deleted"):
        cats.delete(db, "intangible", ACTOR)
    cats.add(db, "Lab", "LAB", "", [], ACTOR)
    asset = make_asset(name="Scope", category="lab")
    with pytest.raises(cats.CategoryError, match="used by 1 asset"):
        cats.delete(db, "lab", ACTOR)
    db.delete(asset)
    db.commit()
    cats.delete(db, "lab", ACTOR)
    db.commit()
    assert not cats.registry(db).is_known("lab")


# ---------------------------------------------------------------------- pages read the registry
def test_pages_show_the_registry_labels_and_rules(admin_client, db, make_asset):
    asset = make_asset(name="Edited label laptop", category="hardware")
    cats.update(db, "hardware", "End-user devices", "HW", "", ACTOR)
    cats.add(db, "Lab", "LAB", "", ["serial_number"], ACTOR)
    db.commit()
    assert "End-user devices" in admin_client.get("/assets").text
    assert "End-user devices" in admin_client.get(f"/assets/{asset.id}").text
    form = admin_client.get("/assets/new?category=lab").text
    assert '"lab": ["serial_number"]' in form  # data-hidden-fields JSON for asset-form.js


@pytest.mark.parametrize("second", ["hide", "delete"])
def test_hiding_and_deleting_take_turns(app, db, second):
    """#139: while one admin's hide is not yet committed, a second hide or delete waits for it, so both cannot pass
    the "at least one category stays available" check. Here the second gives up after a short lock timeout."""
    from sqlalchemy.exc import OperationalError

    lab = cats.add(db, "Lab kit", "LBK", "", [], ACTOR).key
    db.commit()
    with app.state.session_factory() as first, app.state.session_factory() as other:
        assert cats.set_active(first, "virtual", False, "first@example.test") is True  # holds the lock, uncommitted
        other.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            if second == "hide":
                cats.set_active(other, "hardware", False, "second@example.test")
            else:
                cats.delete(other, lab, "second@example.test")
        other.rollback()
        first.rollback()
