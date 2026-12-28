"""Classification levels foundation (1.3.0): migration seed, service rules, asset validation."""

from __future__ import annotations

import pytest
from alembic import command
from lxml.html import document_fromstring
from sqlalchemy import text

from app import migrate
from app.db import make_session_factory
from app.models import Asset, AuditEvent, ClassificationLevel
from app.register.services import classification as cls
from app.register.services.assets import apply_asset_form
from tests.asset_edit import asset_form
from tests.html_query import filter_group, one, text as node_text

ACTOR = "admin@example.test"


def _names(db) -> list[str]:
    return cls.all_names(db)


# ---------------------------------------------------------------------- migration
def test_fresh_database_is_seeded_with_the_four_defaults(db):
    levels = cls.all_levels(db)
    assert [lvl.name for lvl in levels] == ["Public", "Internal", "Confidential", "Highly Confidential"]
    assert all(lvl.is_active for lvl in levels)
    assert [lvl.rank for lvl in levels] == [10, 20, 30, 40]


def test_seed_uses_the_environment_variable_and_ignores_duplicates(monkeypatch, empty_engine):
    monkeypatch.setenv("CLASSIFICATION_LEVELS", "Open, Restricted, open , Secret")
    engine = empty_engine
    migrate.upgrade(engine)
    with make_session_factory(engine)() as db:
        assert cls.active_names(db) == ["Open", "Restricted", "Secret"]



# ---------------------------------------------------------------------- reads
def test_choices_offer_active_levels_plus_the_current_inactive_one(db):
    internal = db.query(ClassificationLevel).filter_by(name="Internal").one()
    cls.set_active(db, internal.id, False, ACTOR)
    db.commit()
    assert cls.choices(db) == [("Public", "Public"), ("Confidential", "Confidential"), ("Highly Confidential", "Highly Confidential")]
    assert cls.choices(db, "Internal")[-1] == ("Internal", "Internal (no longer offered)")
    assert cls.choices(db, "Legacy")[-1] == ("Legacy", "Legacy (not in the list)")
    assert cls.choices(db, "Public") == cls.choices(db)
    assert ("Internal", "Internal (inactive)") in cls.filter_choices(db)


def test_is_allowed_and_problem(db):
    internal = db.query(ClassificationLevel).filter_by(name="Internal").one()
    cls.set_active(db, internal.id, False, ACTOR)
    db.commit()
    assert cls.is_allowed(db, "") and cls.is_allowed(db, "Public")
    assert not cls.is_allowed(db, "Internal")
    assert cls.is_allowed(db, "Internal", current="Internal")  # unchanged
    assert not cls.is_allowed(db, "Internal", current="Public")
    assert not cls.is_allowed(db, "public")  # exact match only
    assert cls.problem(db, "Nope") == "Classification must be one of: Public, Confidential, Highly Confidential, or blank."


# ---------------------------------------------------------------------- add
def test_add_puts_the_level_last_and_audits(db):
    level = cls.add(db, "  Secret  ", "For board papers", ACTOR)
    db.commit()
    assert level.name == "Secret" and level.rank == 50 and level.is_active
    assert _names(db)[-1] == "Secret"
    event = db.query(AuditEvent).filter_by(entity_type="classification", action="create").one()
    assert event.entity_id == level.id and event.changes["name"] == [None, "Secret"]


@pytest.mark.parametrize("name,message", [
    ("", "required"), ("   ", "required"), ("x" * 61, "at most 60"), ("bad\nname", "not allowed"),
    ("internal", "already exists"), ("INTERNAL", "already exists"),
])
def test_add_refuses_bad_or_duplicate_names(db, name, message):
    with pytest.raises(cls.ClassificationError, match=message):
        cls.add(db, name, "", ACTOR)


def test_description_limit(db):
    with pytest.raises(cls.ClassificationError, match="at most 500"):
        cls.add(db, "Secret", "x" * 501, ACTOR)


# ---------------------------------------------------------------------- rename
def test_rename_relabels_every_asset_in_one_audited_change(db, make_asset):
    a1 = make_asset(name="Laptop", classification="Internal")
    a2 = make_asset(name="Old server", classification="Internal", lifecycle_stage="disposed")
    a3 = make_asset(name="Brochure", classification="Public")
    level = db.query(ClassificationLevel).filter_by(name="Internal").one()
    moved = cls.update(db, level.id, "Official", "Day-to-day business information", ACTOR)
    db.commit()
    assert moved == 2
    db.expire_all()
    assert (db.get(Asset, a1.id).classification, db.get(Asset, a2.id).classification) == ("Official", "Official")
    assert db.get(Asset, a3.id).classification == "Public"
    asset_events = db.query(AuditEvent).filter_by(entity_type="asset", action="update").all()
    assert sorted(e.entity_id for e in asset_events) == sorted([a1.id, a2.id])
    assert all(e.changes == {"classification": ["Internal", "Official"]} for e in asset_events)
    level_event = db.query(AuditEvent).filter_by(entity_type="classification").one()
    assert "2 assets relabelled" in level_event.summary
    assert level_event.changes["name"] == ["Internal", "Official"]


def test_rename_to_another_levels_name_is_refused_and_changes_nothing(db, make_asset):
    asset = make_asset(classification="Internal")
    level = db.query(ClassificationLevel).filter_by(name="Internal").one()
    with pytest.raises(cls.ClassificationError, match="already exists"):
        cls.update(db, level.id, "confidential", "", ACTOR)
    db.rollback()
    assert db.get(Asset, asset.id).classification == "Internal"


def test_changing_only_the_capitals_of_a_name_is_allowed(db, make_asset):
    asset = make_asset(classification="Internal")
    level = db.query(ClassificationLevel).filter_by(name="Internal").one()
    assert cls.update(db, level.id, "INTERNAL", "", ACTOR) == 1
    db.commit()
    assert db.get(Asset, asset.id).classification == "INTERNAL"


def test_description_only_edit_touches_no_asset_and_unchanged_save_writes_no_audit(db, make_asset):
    make_asset(classification="Internal")
    level = db.query(ClassificationLevel).filter_by(name="Internal").one()
    assert cls.update(db, level.id, "Internal", "Staff only", ACTOR) == 0
    db.commit()
    assert db.query(AuditEvent).filter_by(entity_type="asset").count() == 0
    assert db.query(AuditEvent).filter_by(entity_type="classification").count() == 1
    cls.update(db, level.id, "Internal", "Staff only", ACTOR)
    db.commit()
    assert db.query(AuditEvent).filter_by(entity_type="classification").count() == 1


# ---------------------------------------------------------------------- order
def test_move_swaps_neighbours_and_stops_at_the_ends(db):
    levels = cls.all_levels(db)
    assert cls.move(db, levels[0].id, "up", ACTOR) is False
    assert cls.move(db, levels[-1].id, "down", ACTOR) is False
    assert cls.move(db, levels[1].id, "up", ACTOR) is True
    db.commit()
    assert _names(db) == ["Internal", "Public", "Confidential", "Highly Confidential"]
    with pytest.raises(cls.ClassificationError):
        cls.move(db, levels[0].id, "sideways", ACTOR)


def test_move_works_when_older_data_has_equal_ranks(db):
    for level in cls.all_levels(db):
        level.rank = 5
    db.commit()
    first, second = cls.all_levels(db)[:2]
    assert cls.move(db, second.id, "up", ACTOR)
    db.commit()
    assert _names(db)[:2] == [second.name, first.name]


# ---------------------------------------------------------------------- activate, delete
def test_deactivated_level_stays_on_assets_and_the_last_active_level_is_kept(db, make_asset):
    asset = make_asset(classification="Internal")
    levels = cls.all_levels(db)
    by_name = {lvl.name: lvl for lvl in levels}
    assert cls.set_active(db, by_name["Internal"].id, False, ACTOR) is True
    assert cls.set_active(db, by_name["Internal"].id, False, ACTOR) is False
    db.commit()
    assert db.get(Asset, asset.id).classification == "Internal"
    for name in ("Public", "Confidential"):
        cls.set_active(db, by_name[name].id, False, ACTOR)
    with pytest.raises(cls.ClassificationError, match="At least one level"):
        cls.set_active(db, by_name["Highly Confidential"].id, False, ACTOR)
    with pytest.raises(cls.ClassificationError, match="At least one level"):
        cls.delete(db, by_name["Highly Confidential"].id, ACTOR)


def test_delete_only_when_unused(db, make_asset):
    make_asset(classification="Internal", lifecycle_stage="disposed")
    by_name = {lvl.name: lvl for lvl in cls.all_levels(db)}
    with pytest.raises(cls.ClassificationError, match="is on 1 asset"):
        cls.delete(db, by_name["Internal"].id, ACTOR)
    cls.delete(db, by_name["Public"].id, ACTOR)
    db.commit()
    assert "Public" not in _names(db)
    assert db.query(AuditEvent).filter_by(entity_type="classification", action="delete").count() == 1
    with pytest.raises(cls.ClassificationError, match="No such"):
        cls.delete(db, 9999, ACTOR)


# ---------------------------------------------------------------------- asset validation
def _form(**overrides: str) -> dict[str, str]:
    base = {"name": "Thing", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    base.update(overrides)
    return base


def test_asset_form_accepts_active_and_unchanged_inactive_levels_only(db, settings, make_asset):
    by_name = {lvl.name: lvl for lvl in cls.all_levels(db)}
    cls.set_active(db, by_name["Internal"].id, False, ACTOR)
    db.commit()
    new = Asset(asset_tag="HW-900001")
    assert apply_asset_form(new, _form(classification="Internal"), db, settings)[0].startswith("Classification must be one of")
    keeper = make_asset(classification="Internal")
    assert apply_asset_form(keeper, _form(classification="Internal"), db, settings) == []
    assert keeper.classification == "Internal"
    assert apply_asset_form(keeper, _form(classification="Public"), db, settings) == []
    db.commit()
    assert apply_asset_form(keeper, _form(classification="Internal"), db, settings) != []  # cannot go back to it


def _classification(page: str):
    form = asset_form(page)
    one(form.xpath(".//label[@for='classification']"), "classification label")
    return one(form.xpath(".//select[@name='classification' and @id='classification']"), "classification")


def test_edit_form_offers_the_assets_inactive_level_and_saving_unchanged_keeps_it(admin_client, db, make_asset):
    asset = make_asset(name="Legacy laptop", classification="Internal")
    by_name = {lvl.name: lvl for lvl in cls.all_levels(db)}
    cls.set_active(db, by_name["Internal"].id, False, ACTOR)
    db.commit()
    page = admin_client.get(f"/assets/{asset.id}/edit").text
    selected = one(_classification(page).xpath(".//option[@selected]"), "selected classification")
    assert selected.get("value") == "Internal" and node_text(selected) == "Internal (no longer offered)"
    new_page = admin_client.get("/assets/new?category=hardware").text
    assert not _classification(new_page).xpath(".//*[@value='Internal']")
    listing = admin_client.get("/assets?fb=classification&fbop=is").text  # the tick boxes of the builder step
    group = filter_group(listing, "Classification is")
    box = one(group.xpath(".//input[@type='checkbox' and @name='classification' and @value='Internal']"),
              "inactive classification")
    assert "checked" not in box.attrib and node_text(box.getparent()) == "Internal (inactive)"


def test_triage_refuses_an_inactive_level(admin_client, db, make_asset):
    asset = make_asset(name="Found", discovered=True, classification=None, source="defender")
    by_name = {lvl.name: lvl for lvl in cls.all_levels(db)}
    cls.set_active(db, by_name["Internal"].id, False, ACTOR)
    db.commit()
    page = admin_client.get("/discovered").text
    triage = document_fromstring(page)
    one(triage.xpath("//form[@action='/discovered/bulk']//select[@name='classification']"), "triage classification")
    assert not triage.xpath("//option[@value='Internal']")
    response = admin_client.post(f"/discovered/{asset.id}/accept",
                                 data={"csrf_token": admin_client.csrf_token, "classification": "Internal"})
    assert response.status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).discovered is True
    response = admin_client.post(f"/discovered/{asset.id}/accept",
                                 data={"csrf_token": admin_client.csrf_token, "classification": "Public"})
    db.expire_all()
    assert db.get(Asset, asset.id).classification == "Public" and db.get(Asset, asset.id).discovered is False
