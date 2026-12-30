"""Access limited by tag, tags and rules (2.44.0, issue #82; docs/TAG-ACCESS-SPEC.md)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.models import AccessLimit, Asset, AssetLink, AssetTag, AuditEvent, Contract, ContractAsset, Tag, TagRule, Team, \
    TeamMember, User
from app.platform.services import access
from app.register.services import assets as asset_service, search_scope, tags
from tests import paid_rows


def _user(db, role="editor", email=None, owner=False):
    user = User(email=email or f"{role}.{db.query(User).count()}@example.test", display_name=role.title(),
                role=role, is_active=True, is_owner=owner)
    db.add(user)
    db.commit()
    return user


def _tag(db, name):
    tag = tags.create_tag(db, name, "test")
    db.commit()
    return tag


def _hand(db, asset, *tag_list):
    for tag in tag_list:
        db.add(AssetTag(asset_id=asset.id, tag_id=tag.id))
    db.commit()
    tags.refresh_copies(db, [asset.id])
    db.commit()


@pytest.fixture()
def estate(db, make_asset):
    office, servers = _tag(db, "Office A"), _tag(db, "Servers")
    laptop = make_asset(name="Office laptop")
    server = make_asset(name="Hidden server", serial_number="SER-HIDDEN-1")
    loose = make_asset(name="Untagged printer")
    _hand(db, laptop, office)
    _hand(db, server, servers)
    return {"office": office, "servers": servers, "laptop": laptop, "server": server, "loose": loose}


def _limit(db, user, *tag_list):
    paid_rows.set_limits(db, [t.id for t in tag_list], "test", user=user)
    db.commit()


# ------------------------------------------------------------------ who is limited

def test_nobody_is_limited_until_a_limit_is_set(db, estate):
    editor = _user(db)
    assert access.limit_for(db, editor) is None
    _limit(db, editor, estate["office"])
    assert access.limit_for(db, editor) == {estate["office"].id}


def test_a_persons_and_their_teams_limits_add_together(db, estate):
    editor = _user(db)
    team = Team(name="Infra", name_key="infra")
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=editor.id))
    db.commit()
    _limit(db, editor, estate["office"])
    paid_rows.set_limits(db, [estate["servers"].id], "test", team=team)
    db.commit()
    assert access.limit_for(db, editor) == {estate["office"].id, estate["servers"].id}


def test_owners_and_staff_are_never_limited(db, estate):
    owner = _user(db, "admin", owner=True)
    staff = _user(db, "staff")
    db.add_all([AccessLimit(tag_id=estate["office"].id, user_id=staff.id)])
    db.commit()
    assert access.limit_for(db, owner) is None and access.limit_for(db, staff) is None


# ------------------------------------------------------------------ what a limited session sees

def test_a_limited_session_sees_only_tagged_assets_and_never_untagged_ones(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    ids = {a.id for a in (estate["laptop"], estate["server"], estate["loose"])}
    db.expunge_all()
    access.install(db, db.get(User, editor.id))
    seen = {a.id for a in db.query(Asset).filter(Asset.id.in_(ids))}
    assert seen == {estate["laptop"].id}
    assert db.get(Asset, estate["server"].id) is None and db.get(Asset, estate["loose"].id) is None
    assert db.query(func.count(Asset.id)).filter(Asset.id.in_(ids)).scalar() == 1
    with access.unlimited(db):
        assert db.query(func.count(Asset.id)).filter(Asset.id.in_(ids)).scalar() == 3
    assert db.query(func.count(Asset.id)).filter(Asset.id.in_(ids)).scalar() == 1


def test_rows_pointing_at_a_hidden_asset_are_hidden_too(db, estate, make_contract):
    contract = make_contract()
    db.add_all([ContractAsset(contract_id=contract.id, asset_id=estate["laptop"].id),
                ContractAsset(contract_id=contract.id, asset_id=estate["server"].id),
                AssetLink(from_asset_id=estate["laptop"].id, to_asset_id=estate["server"].id, relation="depends_on")])
    db.commit()
    editor = _user(db)
    _limit(db, editor, estate["office"])
    cid = contract.id
    db.expunge_all()
    access.install(db, db.get(User, editor.id))
    lines = db.get(Contract, cid).asset_links
    assert [line.asset.name for line in lines] == ["Office laptop"]
    assert db.query(AssetLink).count() == 0
    assert AssetLink in access.asset_reference_columns() and ContractAsset in access.asset_reference_columns()


def test_a_limited_update_never_touches_a_hidden_asset(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    db.expunge_all()
    access.install(db, db.get(User, editor.id))
    changed = db.query(Asset).filter(Asset.name.like("%")).update({"notes": "x"}, synchronize_session=False)
    db.commit()
    access.install(db, None)
    assert changed == 1
    assert db.query(Asset).filter(Asset.notes == "x").count() == 1


def test_the_search_scope_carries_the_limit(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    scope = search_scope.scope_for(db.get(User, editor.id))
    assert scope.tag_limit == {estate["office"].id}
    found = scope.restrict("asset", db.query(Asset.id)).all()
    assert [row[0] for row in found] == [estate["laptop"].id]


def test_numbering_sees_every_asset_when_limited(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    highest = max(int(a.asset_tag.split("-")[1]) for a in (estate["laptop"], estate["server"], estate["loose"]))
    access.install(db, db.get(User, editor.id))
    issued = asset_service.next_asset_tag(db, "hardware")
    assert int(issued.split("-")[1]) > highest


# ------------------------------------------------------------------ hand tags

def _form(asset, tag_names):
    return {"name": asset.name, "category": asset.category, "classification": asset.classification or "Internal",
            "lifecycle_stage": asset.lifecycle_stage or "in_use", "tags": tag_names}


def test_hand_tags_must_come_from_the_list(db, estate, app):
    asset = estate["laptop"]
    errors = tags.apply_form_tags(db, asset, "Office A, Not A Tag")
    assert errors and "Not A Tag" in errors[0]


def test_hand_tags_are_written_at_flush_and_copied(db, estate):
    asset = estate["loose"]
    assert tags.apply_form_tags(db, asset, "servers ,  office  a") == []
    db.commit()
    rows = tags.tag_rows(db, asset.id)
    assert sorted(t for t, r in rows) == sorted([estate["office"].id, estate["servers"].id])
    assert db.get(Asset, asset.id).tags == ["Office A", "Servers"]


def test_a_limited_person_changes_only_their_own_tags_and_keeps_one(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    access.install(db, db.get(User, editor.id))
    laptop = db.get(Asset, estate["laptop"].id)
    assert "only the tags" in tags.apply_form_tags(db, laptop, "Office A, Servers")[0]
    assert "at least one" in tags.apply_form_tags(db, laptop, "")[0]
    assert tags.apply_form_tags(db, laptop, "Office A") == []


# ------------------------------------------------------------------ rules

def _rule(db, name, tag, query):
    rule = paid_rows.save_rule(db, {"name": name, "tag_id": str(tag.id), "query": query}, "test")
    db.commit()
    return rule


def test_a_rule_tags_every_matching_asset_and_marks_it(db, estate, make_asset):
    servers = estate["servers"]
    rule = _rule(db, "Printers are servers", servers, "q=printer")
    rows = tags.tag_rows(db, estate["loose"].id)
    assert rows == [(servers.id, rule.id)]
    assert db.get(Asset, estate["loose"].id).tags == ["Servers"]


def test_a_rule_tag_cannot_be_removed_by_hand(db, estate):
    rule = _rule(db, "Laptops are servers", estate["servers"], "q=laptop")
    laptop = db.get(Asset, estate["laptop"].id)
    assert tags.apply_form_tags(db, laptop, "Office A") == []  # the form omits Servers
    db.commit()
    assert (estate["servers"].id, rule.id) in tags.tag_rows(db, laptop.id)


def test_a_save_rechecks_rules_and_a_rule_that_stops_matching_keeps_hand_tags(db, estate):
    office = estate["office"]
    _rule(db, "Laptops in office", office, "q=laptop")
    laptop = db.get(Asset, estate["laptop"].id)
    assert {r for t, r in tags.tag_rows(db, laptop.id)} == {None, db.query(TagRule).one().id}
    laptop.name = "Office desktop"
    db.commit()
    rows = tags.tag_rows(db, laptop.id)
    assert rows == [(office.id, None)]
    assert db.get(Asset, laptop.id).tags == ["Office A"]


def test_a_new_asset_is_checked_against_rules(db, estate, make_asset):
    _rule(db, "Printers", estate["servers"], "q=printer")
    fresh = make_asset(name="Second printer")
    assert [t for t, r in tags.tag_rows(db, fresh.id)] == [estate["servers"].id]


def test_a_rule_runs_with_no_persons_limit(db, estate):
    editor = _user(db)
    _limit(db, editor, estate["office"])
    access.install(db, db.get(User, editor.id))
    rule = paid_rows.save_rule(db, {"name": "Everything named", "tag_id": str(estate["office"].id), "query": "q=e"},
                          "test")
    db.commit()
    access.install(db, None)
    tagged = set(db.scalars(select(AssetTag.asset_id).where(AssetTag.rule_id == rule.id)))
    assert estate["server"].id in tagged and estate["loose"].id in tagged


def test_a_tag_a_rule_adds_cannot_be_deleted(db, estate):
    _rule(db, "Printers", estate["servers"], "q=printer")
    with pytest.raises(tags.TagInUse, match="Printers"):
        tags.delete_tag(db, estate["servers"].id, "test")


def test_deleting_a_tag_removes_it_from_assets(db, estate):
    tags.delete_tag(db, estate["office"].id, "test")
    db.commit()
    assert db.get(Asset, estate["laptop"].id).tags is None


def test_a_tag_that_limits_people_or_teams_cannot_be_deleted(db, estate):
    """#327: deleting it would hand the limited people the whole register."""
    from app.register.services import teams

    editor = _user(db, email="limited.editor@example.test")
    _limit(db, editor, estate["office"])
    team, _ = teams.create(db, "Night shift", "test")
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    db.commit()
    with pytest.raises(tags.TagError) as caught:
        tags.delete_tag(db, estate["office"].id, "test")
    assert "limited.editor@example.test" in str(caught.value) and "team Night shift" in str(caught.value)
    assert db.get(Tag, estate["office"].id) is not None and db.query(AccessLimit).count() == 2
    assert access.limit_for(db, editor) == frozenset({estate["office"].id})
    paid_rows.set_limits(db, [], "test", user=editor)
    paid_rows.set_limits(db, [], "test", team=team)
    tags.delete_tag(db, estate["office"].id, "test")
    db.commit()
    assert db.get(Tag, estate["office"].id) is None


def test_a_team_that_carries_a_limit_cannot_be_deleted(db, estate):
    from app.register.services import teams

    team, _ = teams.create(db, "Night shift", "test")
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    db.commit()
    errors = teams.delete(db, team, "test")
    assert errors and "Office A" in errors[0]
    assert db.get(Team, team.id) is not None and db.query(AccessLimit).count() == 1


def test_only_an_unlimited_admin_may_take_someone_out_of_a_team_that_carries_a_limit(db, estate):
    """#328: leaving the team lifts the member's limit."""
    from app.models import AuditEvent
    from app.register.services import teams

    member = _user(db, "viewer", email="member@example.test")
    team, _ = teams.create(db, "Night shift", "test")
    teams.add_member(db, team, member, "test")
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    db.commit()
    assert access.limit_for(db, member) == frozenset({estate["office"].id})
    editor = _user(db, "editor", email="plain.editor@example.test")
    limited_admin = _user(db, "admin", email="limited.admin@example.test")
    _limit(db, limited_admin, estate["servers"])
    admin = _user(db, "admin", email="free.admin@example.test")
    for refused in (editor, limited_admin, None):
        with pytest.raises(teams.LimitedTeamError) as caught:
            teams.remove_member(db, team, member.id, "test", refused)
        assert "Office A" in str(caught.value)
    db.rollback()
    assert db.query(TeamMember).filter_by(team_id=team.id, user_id=member.id).count() == 1
    assert teams.remove_member(db, team, member.id, admin.email, admin) is True
    db.commit()
    assert access.limit_for(db, member) is None
    assert any("Access limit for member@example.test changed" in e.summary for e in db.query(AuditEvent))


def test_removing_someone_from_a_team_with_no_limit_needs_no_admin(db):
    from app.register.services import teams

    member = _user(db, "viewer", email="member@example.test")
    team, _ = teams.create(db, "Plain team", "test")
    teams.add_member(db, team, member, "test")
    db.commit()
    assert teams.remove_member(db, team, member.id, "test") is True


def test_only_an_unlimited_admin_may_add_someone_to_a_team_that_carries_a_limit(db, estate):
    """#449 (AUTH-002): adding a member to a limited team applies or widens their limit."""
    from app.register.services import teams

    target = _user(db, "viewer", email="target@example.test")
    _limit(db, target, estate["servers"])
    non_owner_admin = _user(db, "admin", email="other.admin@example.test")
    team, _ = teams.create(db, "Night shift", "test")
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    db.commit()
    editor = _user(db, "editor", email="plain.editor@example.test")
    limited_admin = _user(db, "admin", email="limited.admin@example.test")
    _limit(db, limited_admin, estate["servers"])
    admin = _user(db, "admin", email="free.admin@example.test")
    for refused in (editor, limited_admin, None):
        for victim in (target, non_owner_admin):
            with pytest.raises(teams.LimitedTeamError) as caught:
                teams.add_member(db, team, victim, "test", actor_user=refused)
            assert "Office A" in str(caught.value)
    db.rollback()
    assert db.query(TeamMember).filter_by(team_id=team.id).count() == 0
    assert access.limit_for(db, target) == frozenset({estate["servers"].id})
    assert access.limit_for(db, non_owner_admin) is None

    assert teams.add_member(db, team, target, admin.email, actor_user=admin) is True
    db.commit()
    assert access.limit_for(db, target) == frozenset({estate["office"].id, estate["servers"].id})
    assert any("Access limit for target@example.test changed because they joined team Night shift: "
               "Servers to Office A, Servers" in e.summary for e in db.query(AuditEvent))


def test_only_an_unlimited_admin_may_rename_a_team_that_carries_a_limit(db, estate):
    """#449 (AUTH-001): renaming a team carrying limit tags requires an unlimited Admin."""
    from app.register.services import teams

    team, _ = teams.create(db, "Night shift", "test")
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    plain, _ = teams.create(db, "Plain team", "test")
    db.commit()
    editor = _user(db, "editor", email="plain.editor@example.test")
    limited_admin = _user(db, "admin", email="limited.admin@example.test")
    _limit(db, limited_admin, estate["servers"])
    admin = _user(db, "admin", email="free.admin@example.test")
    for refused in (editor, limited_admin, None):
        with pytest.raises(teams.LimitedTeamError) as caught:
            teams.rename(db, team, "Day shift", "test", actor_user=refused)
        assert "Office A" in str(caught.value)
    db.expire_all()
    assert db.get(Team, team.id).name == "Night shift"
    assert teams.rename(db, team, "Day shift", admin.email, actor_user=admin) == []
    assert teams.rename(db, plain, "Plain renamed", "test") == []
    db.commit()
    assert db.get(Team, team.id).name == "Day shift"
    assert db.get(Team, plain.id).name == "Plain renamed"


def test_deleting_a_limit_tag_or_team_directly_in_sql_raises_integrity_error(db, estate):
    """#449 (DATA-013): DB-level ON DELETE RESTRICT stops direct SQL deletes from dropping access limits."""
    from sqlalchemy.exc import IntegrityError
    from app.register.services import teams

    limited = _user(db, "viewer", email="sql.limited@example.test")
    _limit(db, limited, estate["office"])
    team, _ = teams.create(db, "SQL Restricted Team", "test")
    paid_rows.set_limits(db, [estate["servers"].id], "test", team=team)
    db.commit()

    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM tags WHERE id = :id"), {"id": estate["office"].id})
    db.rollback()
    assert db.get(Tag, estate["office"].id) is not None

    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM teams WHERE id = :id"), {"id": team.id})
    db.rollback()
    assert db.get(Team, team.id) is not None
    assert db.query(AccessLimit).count() == 2

    # Deleting a user directly still cascades to their own AccessLimit rows.
    db.execute(text("DELETE FROM users WHERE id = :id"), {"id": limited.id})
    db.commit()
    assert db.query(AccessLimit).filter_by(user_id=limited.id).count() == 0
    assert db.query(AccessLimit).filter_by(team_id=team.id).count() == 1


def test_making_an_owner_audits_the_limits_that_go(db, estate):
    from app.models import AuditEvent

    owner = _user(db, "admin", email="boss@example.test", owner=True)
    target = _user(db, "admin", email="limited.admin@example.test")
    _limit(db, target, estate["office"])
    tags.set_owner(db, owner, target, True)
    db.commit()
    assert any("Office A" in e.summary and "limits" in e.summary for e in db.query(AuditEvent))


def test_renaming_a_tag_rewrites_the_copies(db, estate):
    tags.rename_tag(db, estate["office"].id, "Office B", "test")
    db.commit()
    assert db.get(Asset, estate["laptop"].id).tags == ["Office B"]
    with pytest.raises(tags.TagError):
        tags.rename_tag(db, estate["office"].id, "servers", "test")


# ------------------------------------------------------------------ owners

def test_only_an_owner_makes_an_owner_and_the_last_owner_stays(db):
    # the bootstrap admin is an Owner (#358); this test needs exactly the Owners it makes itself
    db.query(User).filter_by(email="admin@example.test").one().is_owner = False
    db.commit()
    owner = _user(db, "admin", owner=True)
    admin = _user(db, "admin")
    editor = _user(db)
    with pytest.raises(tags.TagError):
        tags.set_owner(db, admin, editor, True)
    with pytest.raises(tags.TagError):
        tags.set_owner(db, owner, editor, True)
    tags.set_owner(db, owner, admin, True)
    tags.set_owner(db, owner, owner, False)
    db.commit()
    with pytest.raises(tags.TagError):
        tags.set_owner(db, db.get(User, admin.id), db.get(User, admin.id), False)


def test_an_owner_must_be_an_admin_in_the_database(db):
    with pytest.raises(Exception):
        _user(db, "editor", owner=True)
    db.rollback()


# ------------------------------------------------------------------ alert emails (design call 18)

def test_alert_emails_to_a_limited_user_list_only_their_assets(db, estate):
    from datetime import date

    from app.models import AlertList
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Email alerts require Assizio Intelligence")
    from ee.intelligence.reporting.services import email_alerts

    viewer = _user(db, "viewer", email="limited.reader@example.test")
    _limit(db, viewer, estate["office"])
    day = date(2027, 1, 1)
    found = {"warranty": [
        email_alerts.Item("warranty", "asset", estate["laptop"].id, "Office laptop", day, "warranty ends", ""),
        email_alerts.Item("warranty", "asset", estate["server"].id, "Hidden server", day, "warranty ends", ""),
    ]}
    alert_list = AlertList(name="Warranty", recipients=["limited.reader@example.test", "outside@example.org"],
                           send_to_owners=False)
    result = email_alerts.recipients(db, alert_list, found)
    mine = [item.label for rows in result["limited.reader@example.test"].items.values() for item in rows]
    theirs = [item.label for rows in result["outside@example.org"].items.values() for item in rows]
    assert mine == ["Office laptop"] and theirs == ["Office laptop", "Hidden server"]


def test_a_limited_recipient_with_nothing_to_see_gets_no_email(db, estate):
    from datetime import date

    from app.models import AlertList
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Email alerts require Assizio Intelligence")
    from ee.intelligence.reporting.services import email_alerts

    viewer = _user(db, "viewer", email="nothing.here@example.test")
    _limit(db, viewer, estate["office"])
    found = {"warranty": [email_alerts.Item("warranty", "asset", estate["server"].id, "Hidden server",
                                            date(2027, 1, 1), "warranty ends", "")]}
    alert_list = AlertList(name="Warranty", recipients=["nothing.here@example.test"], send_to_owners=False)
    assert email_alerts.recipients(db, alert_list, found) == {}


def test_the_mail_helpers_read_limits_by_address(db, estate):
    viewer = _user(db, "viewer", email="Mixed.Case@example.test")
    _limit(db, viewer, estate["office"])
    limits = access.limits_by_address(db, ["mixed.case@example.test", "nobody@example.test"])
    assert limits == {"mixed.case@example.test": {estate["office"].id}}
    assert access.visible_among(db, limits["mixed.case@example.test"],
                                [estate["laptop"].id, estate["server"].id]) == {estate["laptop"].id}


def test_an_owner_in_a_limited_team_is_still_not_limited(db, estate):
    owner = _user(db, "admin", owner=True)
    team = Team(name="Limited team", name_key="limited team")
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=owner.id))
    db.commit()
    paid_rows.set_limits(db, [estate["office"].id], "test", team=team)
    db.commit()
    assert access.limit_for(db, owner) is None


def test_a_plain_admin_cannot_make_another_admin_an_owner(db):
    _user(db, "admin", owner=True)
    admin = _user(db, "admin")
    other = _user(db, "admin")
    with pytest.raises(tags.TagError):
        tags.set_owner(db, admin, other, True)
    with pytest.raises(tags.TagError):
        tags.set_owner(db, admin, admin, True)


def test_a_form_naming_a_rule_tag_never_makes_it_a_hand_tag(db, estate):
    rule = _rule(db, "Laptops are servers", estate["servers"], "q=laptop")
    laptop = db.get(Asset, estate["laptop"].id)
    assert tags.apply_form_tags(db, laptop, "Office A, Servers") == []  # as the API sends the asset's tags back
    db.commit()
    rows = sorted(tags.tag_rows(db, laptop.id), key=lambda row: (row[0], row[1] or 0))
    assert rows == sorted([(estate["office"].id, None), (estate["servers"].id, rule.id)],
                          key=lambda row: (row[0], row[1] or 0))


# ------------------------------------------------------------------ rule changes are audited (3.6.1, #487)

def _rule_events(db, rule):
    db.expire_all()
    return db.query(AuditEvent).filter(AuditEvent.entity_type == "tag_rule", AuditEvent.entity_id == rule.id) \
        .order_by(AuditEvent.id).all()


def _rows_of(db, rule):
    return set(db.scalars(select(AssetTag.asset_id).where(AssetTag.rule_id == rule.id)))


def test_an_asset_edit_that_adds_or_removes_a_rule_tag_writes_one_row_each_way(db, make_asset):
    tag = _tag(db, "Audited")
    asset = make_asset(name="plain")
    rule = _rule(db, "Zorks", tag, "q=zork")
    assert len(_rule_events(db, rule)) == 1
    asset.name = "zork now"
    db.commit()
    added = _rule_events(db, rule)[1:]
    assert len(added) == 1 and added[0].actor == "tag rules"
    assert added[0].changes == {"added_count": 1, "removed_count": 0, "added": [asset.id], "removed": []}
    asset.notes = "no change to the match"
    db.commit()
    assert len(_rule_events(db, rule)) == 2
    asset.name = "plain again"
    db.commit()
    removed = _rule_events(db, rule)[2:]
    assert len(removed) == 1 and removed[0].actor == tags.RULES_ACTOR
    assert removed[0].changes == {"added_count": 0, "removed_count": 1, "added": [], "removed": [asset.id]}
    assert "untagged 1" in removed[0].summary and "Audited" in removed[0].summary


def test_one_flush_of_many_assets_writes_one_row_per_rule_not_one_per_asset(db, make_asset):
    tag = _tag(db, "Audited")
    rule = _rule(db, "Zorks", tag, "q=zork")
    one, two, three = (make_asset(name=f"plain {n}") for n in range(3))
    before = len(_rule_events(db, rule))
    for asset in (one, two, three):
        asset.name = "zork " + asset.name
    db.commit()
    events = _rule_events(db, rule)[before:]
    assert len(events) == 1
    assert events[0].changes["added"] == sorted([one.id, two.id, three.id]) and events[0].changes["added_count"] == 3


def test_the_ids_in_a_row_are_capped_but_the_counts_are_whole(db):
    big = set(range(1, tags.MAX_AUDIT_IDS + 50))
    changes = tags._audit_ids(big, set())
    assert changes["added_count"] == len(big) and len(changes["added"]) == tags.MAX_AUDIT_IDS


def test_the_start_up_recheck_audits_the_tags_it_adds_and_removes(db, make_asset, monkeypatch):
    tag = _tag(db, "Audited")
    keep, stale = make_asset(name="zork keep"), make_asset(name="plain stale")
    rule = _rule(db, "Zorks", tag, "q=zork")
    # A row the rule should not have, and a match it never tagged: both put right by the start-up recheck.
    db.execute(AssetTag.__table__.insert().values(asset_id=stale.id, tag_id=tag.id, rule_id=rule.id))
    db.execute(AssetTag.__table__.delete().where(AssetTag.__table__.c.asset_id == keep.id))
    db.commit()
    before = len(_rule_events(db, rule))
    tags.check_rules_at_start(db)
    db.commit()
    events = _rule_events(db, rule)[before:]
    assert len(events) == 1 and events[0].actor == tags.RULES_ACTOR
    assert events[0].changes == {"added_count": 1, "removed_count": 1, "added": [keep.id], "removed": [stale.id]}
    tags.check_rules_at_start(db)  # once per release: the second run changes nothing and writes nothing
    db.commit()
    assert len(_rule_events(db, rule)) == before + 1


def test_a_broken_rule_withdrawing_its_tags_records_the_ids(db, make_asset):
    tag = _tag(db, "Audited")
    one, two = make_asset(name="zork one"), make_asset(name="zork two")
    rule = _rule(db, "Zorks", tag, "q=zork")
    db.execute(text("UPDATE tag_rules SET query = 'category=gone'"))
    db.commit()
    db.expire_all()
    tags.check_rules_at_start(db)
    db.commit()
    events = [e for e in _rule_events(db, rule) if e.actor == tags.RULES_ACTOR]
    assert len(events) == 1
    assert events[0].changes["removed"] == sorted([one.id, two.id]) and events[0].changes["added"] == []
    assert _rows_of(db, rule) == set()


def test_unlimited_expunges_newly_loaded_hidden_assets_from_identity_map(db, estate):
    """#1072 / F065: Loading a hidden asset inside access.unlimited(db) must not leak it to a later db.get()."""
    limited = _user(db, "viewer", email="cache.limited@example.test")
    _limit(db, limited, estate["office"])
    db.commit()

    hidden_id = estate["server"].id
    visible_id = estate["laptop"].id
    limited_id = limited.id
    db.expunge_all()
    limited = db.get(User, limited_id)
    access.install(db, limited)
    assert db.get(Asset, hidden_id) is None
    assert db.get(Asset, visible_id) is not None

    with access.unlimited(db):
        loaded = db.get(Asset, hidden_id)
        assert loaded is not None and loaded.id == hidden_id

    # After leaving access.unlimited(db), db.get(Asset, hidden_id) must NOT return the cached hidden asset!
    assert db.get(Asset, hidden_id) is None
    # Visible asset that was already loaded before unlimited() remains accessible
    assert db.get(Asset, visible_id) is not None
