"""Broken tag rules (3.6.0, issue #481; docs/TAG-ACCESS-SPEC.md "Broken rules").

A rule's stored filter is parsed strictly whenever it runs. When part of it has gone stale (a choice, custom field or
category it names is gone), the rule adds nothing and the tags it had added come off (fail closed), audited once; the
rules page shows it broken; a valid save mends it. Start-up withdraws broken rules and rechecks every rule once per
release. Categories and custom fields refuse a change that would break a rule. The guards block the normal ways of
making a rule stale, so these tests change the stored data directly.

Core's tests. Those that need ee/ are in ee/tests/test_tag_rules_broken.py.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select, text

from app.main import create_app
from app.models import Asset, AssetTag, AuditEvent, TagRule, User
from app.platform.services import app_settings
from app.register.services import categories, custom_fields, tags
from tests import paid_rows


def _tag(db, name):
    tag = tags.create_tag(db, name, "test")
    db.commit()
    return tag


def _rule(db, name, tag, query):
    rule = paid_rows.save_rule(db, {"name": name, "tag_id": str(tag.id), "query": query}, "test")
    db.commit()
    return rule


def _rule_rows(db, rule):
    return set(db.scalars(select(AssetTag.asset_id).where(AssetTag.rule_id == rule.id)))


def _withdrawn(db, rule):
    return [e.summary for e in db.query(AuditEvent).filter(AuditEvent.entity_type == "tag_rule",
                                                           AuditEvent.entity_id == rule.id,
                                                           AuditEvent.actor == tags.RULES_ACTOR)]


def _touch(db, asset):
    """Save an asset the ordinary way, so the flush hook rechecks every rule for it."""
    db.refresh(asset)
    asset.notes = (asset.notes or "") + "."
    db.commit()


@pytest.fixture()
def site(db, make_asset):
    """A choice field Site (North, South); two assets in the North, one in the South; a hand tag on one."""
    custom_fields.add(db, "Site", "choice", None, False, "", "North\nSouth", "test")
    db.commit()
    secret, office = _tag(db, "Secret"), _tag(db, "Office")
    north1 = make_asset(name="North one", attributes={"custom": {"site": "North"}})
    north2 = make_asset(name="North two", attributes={"custom": {"site": "North"}})
    south = make_asset(name="South one", attributes={"custom": {"site": "South"}})
    db.add(AssetTag(asset_id=south.id, tag_id=secret.id))  # by hand: never touched by the rule
    db.add(AssetTag(asset_id=north1.id, tag_id=office.id))
    db.commit()
    tags.refresh_copies(db, [south.id, north1.id])
    db.commit()
    rule = _rule(db, "North is secret", secret, "cf_site=North")
    assert _rule_rows(db, rule) == {north1.id, north2.id}
    return {"rule": rule, "secret": secret, "office": office, "north1": north1, "north2": north2, "south": south}


def _drop_choice(db, key, choice):
    row = db.execute(text("SELECT choices FROM custom_fields WHERE key = :k"), {"k": key}).scalar_one()
    db.execute(text("UPDATE custom_fields SET choices = CAST(:c AS json) WHERE key = :k"),
               {"c": __import__("json").dumps([c for c in row if c != choice]), "k": key})
    db.commit()
    custom_fields.invalidate(db)


# ------------------------------------------------------------------ runtime: strict, fail closed

def test_a_stale_choice_breaks_the_rule_its_tags_go_and_hand_tags_stay(db, site):
    _drop_choice(db, "site", "North")
    rule = db.get(TagRule, site["rule"].id)
    assert tags.rule_problem(db, rule) == "the custom field Site no longer offers the choice North"
    _touch(db, site["south"])  # any asset save rechecks the rules; a broken rule loses every row, not just this one
    assert _rule_rows(db, rule) == set()
    hand = {(r.asset_id, r.tag_id) for r in db.query(AssetTag).filter(AssetTag.rule_id.is_(None))}
    assert hand == {(site["south"].id, site["secret"].id), (site["north1"].id, site["office"].id)}
    db.expire_all()
    assert db.get(Asset, site["north1"].id).tags == ["Office"]
    assert db.get(Asset, site["north2"].id).tags is None
    assert db.get(Asset, site["south"].id).tags == ["Secret"]
    # Audited once, however often the rule runs while broken.
    _touch(db, site["north2"])
    tags.evaluate_rule(db, rule)
    db.commit()
    summaries = _withdrawn(db, rule)
    assert len(summaries) == 1
    assert "North is secret stopped working" in summaries[0] and "removed from 2 assets" in summaries[0]
    assert "no longer offers the choice North" in summaries[0]


def test_a_broken_rule_adds_nothing_to_new_assets(db, site, make_asset):
    _drop_choice(db, "site", "North")
    rule = db.get(TagRule, site["rule"].id)
    fresh = make_asset(name="New", attributes={"custom": {"site": "North"}})
    other = make_asset(name="Other")
    assert _rule_rows(db, rule) == set()
    assert db.get(Asset, fresh.id).tags is None and db.get(Asset, other.id).tags is None


def test_a_deactivated_field_breaks_the_rule(db, site):
    db.execute(text("UPDATE custom_fields SET is_active = false WHERE key = 'site'"))
    db.commit()
    custom_fields.invalidate(db)
    rule = db.get(TagRule, site["rule"].id)
    assert tags.rule_problem(db, rule) == "the custom field Site it filters on has been deactivated"
    assert tags.evaluate_rule(db, rule) == (0, 2)
    db.commit()
    assert _rule_rows(db, rule) == set()


def test_a_deleted_field_breaks_the_rule(db, site):
    db.execute(text("DELETE FROM custom_fields WHERE key = 'site'"))
    db.commit()
    custom_fields.invalidate(db)
    rule = db.get(TagRule, site["rule"].id)
    assert tags.rule_problem(db, rule) == "the custom field site it filters on no longer exists"
    _touch(db, site["north1"])
    assert _rule_rows(db, rule) == set()


def test_a_deleted_category_breaks_a_rule_that_would_otherwise_tag_everything(db, make_asset):
    categories.add(db, "Lab kit", "LAB", "", [], "test", key="lab")
    db.commit()
    secret = _tag(db, "Secret")
    one, two = make_asset(name="One"), make_asset(name="Two")
    rule = _rule(db, "Not lab", secret, "not_category=lab&q=One")
    assert _rule_rows(db, rule) == {one.id}
    db.execute(text("DELETE FROM categories WHERE key = 'lab'"))
    db.commit()
    categories.invalidate(db)
    rule = db.get(TagRule, rule.id)
    assert tags.rule_problem(db, rule) == "the category lab it filters on no longer exists"
    _touch(db, two)
    assert _rule_rows(db, rule) == set()


def test_strict_parsing_refuses_what_lenient_parsing_would_drop(db, make_asset):
    """A stale part the plain-words check does not know about: lenient parsing would keep q=Printer only and tag
    more assets than the rule was saved for."""
    secret = _tag(db, "Secret")
    printer = make_asset(name="Printer")
    rule = _rule(db, "Printers in use", secret, "q=Printer&stage=in_use")
    db.execute(text("UPDATE tag_rules SET query = 'q=Printer&stage=gone' WHERE id = :i"), {"i": rule.id})
    db.commit()
    rule = db.get(TagRule, rule.id)
    db.refresh(rule)
    assert tags.rule_problem(db, rule) == "part of its filter is no longer valid (Unknown stage: gone)"
    _touch(db, printer)
    assert _rule_rows(db, rule) == set()


def test_a_filter_that_parses_to_nothing_is_broken(db, site):
    db.execute(text("UPDATE tag_rules SET query = '' WHERE id = :i"), {"i": site["rule"].id})
    db.commit()
    rule = db.get(TagRule, site["rule"].id)
    db.refresh(rule)
    assert tags.rule_problem(db, rule) == "its filter no longer chooses anything, so it would tag every asset"
    _touch(db, site["south"])
    assert _rule_rows(db, rule) == set()


def test_a_working_rule_has_no_problem(db, site):
    assert tags.rule_problem(db, site["rule"]) is None


def test_the_rules_page_shows_no_warning_when_every_rule_works(db, site, admin_client):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.is_owner = True
    db.commit()
    page = admin_client.get("/admin/tags").text
    assert "Broken" not in page


# ------------------------------------------------------------------ start-up

def test_start_up_withdraws_broken_rules_once(db, site):
    _drop_choice(db, "site", "North")
    tags.check_rules_at_start(db)
    db.commit()
    rule = db.get(TagRule, site["rule"].id)
    assert _rule_rows(db, rule) == set()
    db.expire_all()
    assert db.get(Asset, site["north2"].id).tags is None
    tags.check_rules_at_start(db)
    db.commit()
    assert len(_withdrawn(db, rule)) == 1


def test_start_up_rechecks_every_rule_once_per_release(db, site):
    """A rule spread while its filter was stale (before 3.6.0) and later made valid again keeps tags it should not
    have until the assets are saved; the start-up recheck takes them off, once per version."""
    rule = site["rule"]
    db.add(AssetTag(asset_id=site["south"].id, tag_id=site["secret"].id, rule_id=rule.id))
    db.commit()
    tags.check_rules_at_start(db)
    db.commit()
    assert _rule_rows(db, rule) == {site["north1"].id, site["north2"].id}
    marker = app_settings.get(db, tags.RECHECKED_KEY)
    assert marker == tags.__version__
    # Already rechecked for this version: a later start only withdraws broken rules.
    db.add(AssetTag(asset_id=site["south"].id, tag_id=site["secret"].id, rule_id=rule.id))
    db.commit()
    tags.check_rules_at_start(db)
    db.commit()
    assert site["south"].id in _rule_rows(db, rule)


def test_the_app_checks_rules_when_it_starts(db, site, settings):
    _drop_choice(db, "site", "North")
    second = create_app(settings)  # a second process starting on the same database
    try:
        rule = db.get(TagRule, site["rule"].id)
        assert _rule_rows(db, rule) == set()
        assert len(_withdrawn(db, rule)) == 1
    finally:
        second.state.engine.dispose()


# ------------------------------------------------------------------ refusals that name the rule

def test_removing_a_choice_a_rule_uses_is_refused(db, site):
    with pytest.raises(custom_fields.CustomFieldError) as exc:
        custom_fields.update(db, "site", "Site", None, False, "", "South\nEast", "test")
    assert str(exc.value) == "The choice North is used by the tag rule 'North is secret'. Change the rule first."
    db.rollback()
    # A choice no rule uses can go.
    assert custom_fields.update(db, "site", "Site", None, False, "", "North", "test")
    db.commit()


def test_deactivating_or_deleting_a_field_a_rule_uses_is_refused(db, site):
    with pytest.raises(custom_fields.CustomFieldError) as exc:
        custom_fields.set_active(db, "site", False, "test")
    assert str(exc.value) == "Site is used by the tag rule 'North is secret'. Change the rule first."
    db.rollback()
    db.execute(text("UPDATE assets SET attributes = NULL"))  # no values left, so only the rule stops the delete
    db.commit()
    with pytest.raises(custom_fields.CustomFieldError) as exc:
        custom_fields.delete(db, "site", "test")
    assert "used by the tag rule 'North is secret'" in str(exc.value)
    db.rollback()


def test_a_negated_field_filter_counts_as_use(db, site):
    _rule(db, "Not south", site["office"], "not_cf_site=South")
    with pytest.raises(custom_fields.CustomFieldError) as exc:
        custom_fields.set_active(db, "site", False, "test")
    assert str(exc.value) == ("Site is used by the tag rules 'North is secret', 'Not south'. "
                              "Change the rules first.")
    db.rollback()


def test_deleting_a_category_a_rule_uses_is_refused(db, make_asset):
    categories.add(db, "Lab kit", "LAB", "", [], "test", key="lab")
    db.commit()
    secret = _tag(db, "Secret")
    make_asset(name="One")
    _rule(db, "Not lab", secret, "not_category=lab")
    with pytest.raises(categories.CategoryError) as exc:
        categories.delete(db, "lab", "test")
    assert str(exc.value) == "Lab kit is used by the tag rule 'Not lab'. Change the rule first."
    db.rollback()
    assert db.query(categories.Category).filter_by(key="lab").count() == 1


def test_the_field_page_shows_the_refusal(db, site, admin_client):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.is_owner = True
    db.commit()
    response = admin_client.post("/admin/fields/site/active", data={"csrf_token": admin_client.csrf_token,
                                                                    "active": "0"})
    assert response.status_code == 303
    page = admin_client.get("/admin/fields").text
    assert "used by the tag rule" in page and "North is secret" in page
    db.expire_all()
    assert custom_fields.get(db, "site").is_active
