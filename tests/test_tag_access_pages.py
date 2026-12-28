"""The tag and rule pages, the tag picker on the asset form, limits and Owners on the person and team pages, help
(2.44.0, issue 82; docs/TAG-ACCESS-SPEC.md). Plain forms throughout: no script, no inline style, no <style>.

Core's tests. Those that need ee/ are in ee/tests/test_tag_access_pages.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AssetTag, Tag, User
from app.register.services import tags, teams
from tests import paid_rows
from tests.asset_edit import edit_asset  # noqa: F401
from tests.html_query import one, text  # noqa: F401


def _checked(group, name, value, caption):
    box = one(group.xpath(".//input[@name=$name and @value=$value]", name=name, value=value), caption)
    assert box.get("type") == "checkbox" and "checked" in box.attrib and "disabled" not in box.attrib
    label = one(box.xpath("ancestor::label"), caption)
    assert text(label) == caption and ("for" not in label.attrib or label.get("for") == box.get("id"))


def _picker(doc, asset_id):
    form = one(doc.xpath("//form[@method='post' and @action=$url]", url=f"/assets/{asset_id}/edit"), "asset form")
    picker = one(form.xpath(".//fieldset[@id='tags' and @role='group']"), "tag picker")
    assert "tag-picker" in picker.classes and picker.get("aria-labelledby") == "tags-legend"
    legend = one(picker.xpath("./*[1][self::legend and @id='tags-legend']"), "Tags legend")
    # The help button and tooltip follow the title.
    tip = "contains(concat(' ', normalize-space(@class), ' '), ' tip ')"
    assert "".join(legend.xpath(f".//text()[not(ancestor::*[{tip}])]")).strip() == "Tags"
    return picker


def _user(db, role="editor", email=None, owner=False):
    user = User(email=email or f"{role}.{db.query(User).count()}@example.test", display_name=role.title(),
                role=role, is_active=True, is_owner=owner)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _tag(db, name):
    tag = tags.create_tag(db, name, "test")
    db.commit()
    return tag


def _limit(db, user, *tag_list):
    paid_rows.set_limits(db, [t.id for t in tag_list], "test", user=user)
    db.commit()


def _save_asset(client, asset_id, tag_names):
    """The asset form's post: every tag box sends ``tags`` with its name, so a box left unticked is left out."""
    return edit_asset(client, f"/assets/{asset_id}/edit", data={
        "csrf_token": client.csrf_token, "name": "Zebra laptop", "category": "hardware",
        "lifecycle_stage": "in_use", "classification": "Internal", "currency": "GBP", "tags": tag_names,
    })


@pytest.fixture()
def owner(db, admin_client):
    """The bootstrap admin, made an Owner (the admin_client fixture has already signed them in)."""
    admin = db.query(User).filter_by(email="admin@example.test").one()
    admin.is_owner = True
    db.commit()
    return admin


def test_adding_renaming_and_deleting_a_tag_through_the_forms(owner, db, admin_client):
    response = admin_client.post("/admin/tags/new", data={"csrf_token": admin_client.csrf_token, "name": "Gamma tag"})
    assert response.status_code == 303 and response.headers["location"] == "/admin/tags"
    assert "Tag Gamma tag added." in admin_client.get("/admin/tags").text
    gamma_id = db.query(Tag.id).filter(Tag.name_key == "gamma tag").scalar()

    response = admin_client.post(f"/admin/tags/{gamma_id}/rename",
                                 data={"csrf_token": admin_client.csrf_token, "name": "Delta tag"})
    assert response.status_code == 303
    assert "Tag renamed to Delta tag." in admin_client.get("/admin/tags").text
    db.expire_all()
    assert db.get(Tag, gamma_id).name == "Delta tag"

    response = admin_client.post(f"/admin/tags/{gamma_id}/delete", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert "Tag deleted." in admin_client.get("/admin/tags").text
    db.expire_all()
    assert db.get(Tag, gamma_id) is None


def test_a_post_without_the_csrf_token_is_refused(owner, db, admin_client):
    response = admin_client.post("/admin/tags/new", data={"name": "No token tag"})
    assert response.status_code in (400, 403)
    assert db.query(Tag).filter(Tag.name_key == "no token tag").count() == 0


# ------------------------------------------------------------------ the asset form's tag picker

def test_the_asset_form_ticks_hand_tags_and_shows_rule_tags_fixed(owner, db, admin_client, make_asset):
    alpha, beta, gamma = _tag(db, "Alpha tag"), _tag(db, "Beta tag"), _tag(db, "Gamma tag")
    asset = make_asset(name="Zebra laptop")
    tags.apply_form_tags(db, asset, "Alpha tag, Beta tag")
    db.commit()
    paid_rows.save_rule(db, {"name": "Zebra rule", "tag_id": str(gamma.id), "query": "q=Zebra"}, "test")
    db.commit()
    page = admin_client.get(f"/assets/{asset.id}/edit").text
    doc = document_fromstring(page)
    picker = _picker(doc, asset.id)
    for name in ("Alpha tag", "Beta tag"):
        _checked(picker, "tags", name, name)
    # A rule tag must never be submitted as a hand tag.
    assert not doc.xpath("//*[@name='tags' and @value='Gamma tag']")
    assert "Gamma tag, added by the rule Zebra rule" in text(picker)
    assert not doc.xpath("//*[@for='tags']")

    shown = admin_client.get(f"/assets/{asset.id}").text
    assert "Gamma tag added by the rule Zebra rule" in shown


def test_saving_with_a_box_unticked_removes_that_hand_tag(owner, db, admin_client, make_asset):
    alpha, beta = _tag(db, "Alpha tag"), _tag(db, "Beta tag")
    asset = make_asset(name="Zebra laptop")
    tags.apply_form_tags(db, asset, "Alpha tag, Beta tag")
    db.commit()
    response = _save_asset(admin_client, asset.id, ["Alpha tag"])
    assert response.status_code == 303
    db.expire_all()
    hand = {row.tag_id for row in db.query(AssetTag).filter(AssetTag.asset_id == asset.id,
                                                          AssetTag.rule_id.is_(None))}
    assert hand == {alpha.id}
    assert "Beta tag" not in db.get(type(asset), asset.id).tags


def test_a_limited_editor_is_offered_only_their_tag_and_keeps_the_rest_hidden(owner, db, app, make_asset):
    office, servers = _tag(db, "Office A"), _tag(db, "Servers")
    editor = _user(db, "editor", email="limited.editor@example.test")
    _limit(db, editor, office)
    asset = make_asset(name="Office laptop")
    tags.apply_form_tags(db, asset, "Office A, Servers")
    db.commit()
    client = _client(app, editor)
    page = client.get(f"/assets/{asset.id}/edit").text
    doc = document_fromstring(page)
    picker = _picker(doc, asset.id)
    _checked(picker, "tags", "Office A", "Office A")
    servers = one(doc.xpath("//*[@name='tags' and @value='Servers']"), "preserved Servers tag")
    assert servers.tag == "input" and servers.get("type") == "hidden" and picker in servers.iterancestors()
    assert "disabled" not in servers.attrib
    assert "You can change only the tags your access is limited to." in page


def test_the_users_list_shows_owner_and_limited(owner, db, admin_client):
    office = _tag(db, "Office A")
    viewer = _user(db, "viewer", email="listed.viewer@example.test")
    _limit(db, viewer, office)
    page = admin_client.get("/admin/users").text
    doc = document_fromstring(page)
    for person, caption, colour in ((owner, "Owner", "info"), (viewer, "Limited", "warn")):
        row = one(doc.xpath("//tbody/tr[td//a[@href=$url]]", url=f"/people/{person.id}"), caption)
        assert any({"badge", colour} <= node.classes and text(node) == caption for node in row.iter("*"))


def test_only_an_unlimited_admin_may_add_members_or_rename_a_limited_team_via_routes(owner, db, app, admin_client):
    """#449 (AUTH-002 + AUTH-001): unlimited editors and people:edit custom roles get 403 on limited teams."""
    from app.models import AuditEvent, CustomRole
    from app.platform.services import access

    office, servers = _tag(db, "Office A"), _tag(db, "Servers")
    team, errors = teams.create(db, "Night shift", "test")
    assert not errors
    paid_rows.set_limits(db, [office.id], "test", team=team)
    target = _user(db, "viewer", email="scoped.viewer@example.test")
    _limit(db, target, servers)
    non_owner_admin = _user(db, "admin", email="plain.admin.victim@example.test")
    editor = _user(db, "editor", email="free.editor@example.test")
    role = CustomRole(name="People Editors", name_key="people editors", permissions={"areas": {"people": "edit"}})
    db.add(role)
    db.flush()
    custom = User(email="people.edit@example.test", display_name="Custom People", role="custom",
                  custom_role_id=role.id, is_active=True)
    db.add(custom)
    db.commit()

    for actor in (editor, custom):
        c = _client(app, actor)
        # Privilege escalation (widening target's tag limit) -> 403
        assert c.post(f"/teams/{team.id}/members",
                      data={"csrf_token": c.csrf_token, "user_id": str(target.id)}).status_code == 403
        # Non-Owner Admin lockout -> 403
        assert c.post(f"/teams/{team.id}/members",
                      data={"csrf_token": c.csrf_token, "user_id": str(non_owner_admin.id)}).status_code == 403
        # Rename limited team -> 403
        assert c.post(f"/teams/{team.id}/rename",
                      data={"csrf_token": c.csrf_token, "name": "Hijacked"}).status_code == 403

    db.expire_all()
    assert access.limit_for(db, target) == frozenset({servers.id})
    assert access.limit_for(db, non_owner_admin) is None
    assert db.get(type(team), team.id).name == "Night shift"

    # Unlimited Admin succeeds on add_member, rename, and CSV import into a limited team.
    added = admin_client.post(f"/teams/{team.id}/members",
                              data={"csrf_token": admin_client.csrf_token, "user_id": str(target.id)})
    assert added.status_code == 303
    assert access.limit_for(db, target) == frozenset({office.id, servers.id})

    renamed = admin_client.post(f"/teams/{team.id}/rename",
                                data={"csrf_token": admin_client.csrf_token, "name": "Day shift"})
    assert renamed.status_code == 303
    db.expire_all()
    assert db.get(type(team), team.id).name == "Day shift"

    csv_viewer = _user(db, "viewer", email="csv.limited@example.test")
    csv_resp = admin_client.post(
        "/admin/people-import/csv",
        data={"csrf_token": admin_client.csrf_token, "confirm": "yes"},
        files={"file": ("people.csv", b"email,team\ncsv.limited@example.test,Day shift\n", "text/csv")},
    )
    assert csv_resp.status_code == 303
    db.expire_all()
    assert access.limit_for(db, csv_viewer) == frozenset({office.id})
    assert any("Access limit for csv.limited@example.test changed because they joined team Day shift" in e.summary
               for e in db.query(AuditEvent))


def test_no_tag_page_has_inline_style_or_a_style_element(owner, db, admin_client, make_asset):
    tag = _tag(db, "Style check tag")
    asset = make_asset(name="Style check")
    tags.apply_form_tags(db, asset, "Style check tag")
    db.commit()
    team, _ = teams.create(db, "Style team", "test")
    db.commit()
    paths = ["/admin/tags", "/admin/tags/rules/new", f"/assets/{asset.id}/edit", f"/assets/{asset.id}",
             f"/admin/users/{owner.id}/edit", "/admin/users", f"/teams/{team.id}", "/help/ownership",
             "/assets?q=laptop"]
    for path in paths:
        text = admin_client.get(path).text
        assert 'style="' not in text, path
        assert "<style" not in text, path
