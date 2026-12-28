"""Core without ``ee/`` (#1007): the tag list works, tag rules and limits stay paid, and what a paid edition stored keeps
being enforced. Also an access review from start to finish, recorded in the tamper-evident audit log (D5 and D6).

In the public Core the paid package is absent. Here, with it on disk, ``core`` builds the app without loading it."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import event

from app.main import create_app
from app.models import (AccessDecision, AccessLimit, AccessReview, Asset, AssetTag, AuditEvent, Company, Tag, TagRule,
                        Team, User)
from app.platform import extensions
from app.platform.services import access, audit_chain
from app.register.services import tags
from tests import paid_rows
from tests.asset_edit import edit_asset
from tests.conftest import _test_router
from tests.html_query import one, text
from tests.test_sso_foundation import ADMIN_PASSWORD

PAGE = "/admin/tags"


@pytest.fixture()
def app(settings):
    """Every fixture of this file (``client``, ``db``, ``admin_client``, ``make_asset``) uses this Core-only app."""
    extensions.reset_for_tests(allow_ee=False)
    try:
        core = create_app(settings)
        core.include_router(_test_router)
        assert not core.state.extensions.extensions
        yield core
        core.state.engine.dispose()
    finally:
        extensions.reset_for_tests(allow_ee=True)


def _user(db, role, email=None, **more) -> User:
    user = User(email=email or f"{role}@example.test", display_name=role.title(), role=role, is_active=True, **more)
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _tag(db, name) -> Tag:
    tag = tags.create_tag(db, name, "test")
    db.commit()
    return tag


def _put(db, asset, *tag_list) -> None:
    db.add_all([AssetTag(asset_id=asset.id, tag_id=tag.id) for tag in tag_list])
    db.commit()
    tags.refresh_copies(db, [asset.id])
    db.commit()


def _post(client, path, **form):
    return client.post(path, data={"csrf_token": client.csrf_token, **form})


def _rows(client) -> dict[str, list[str]]:
    page = client.get(PAGE)
    assert page.status_code == 200
    return {text(row.find("td")): [text(cell) for cell in row.findall("td")]
            for row in document_fromstring(page.text).xpath("//tbody/tr")}


# ------------------------------------------------------------------ the tag list

def test_a_tag_from_the_settings_page_to_an_asset_and_back(admin_client, db, make_asset):
    """The whole journey: add a tag, tick it on an asset, find the asset by it, rename it, delete it."""
    home = admin_client.get("/admin/classification").text
    link = one(document_fromstring(home).xpath("//nav[@class='settings-nav']//a[@href='/admin/tags']"), "Tags in Settings")
    assert text(link) == "Tags"
    empty = document_fromstring(admin_client.get(PAGE).text)
    assert text(one(empty.xpath("//h1"), "heading")) == "Tags" and "No tags yet" in text(empty.body)
    assert _post(admin_client, PAGE + "/new", name="  Branch   kit ").headers["location"] == PAGE
    assert "Tag Branch kit added." in admin_client.get(PAGE).text
    tag = db.query(Tag).one()

    asset = make_asset(name="Laptop")
    saved = edit_asset(admin_client, f"/assets/{asset.id}/edit", data={
        "csrf_token": admin_client.csrf_token, "name": "Laptop", "category": "hardware", "lifecycle_stage": "in_use",
        "classification": "Internal", "currency": "GBP", "tags": ["Branch kit"]})
    assert saved.status_code == 303
    assert _rows(admin_client)["Branch kit"][1] == "1"
    assert "Laptop" in admin_client.get("/assets?tag=Branch+kit").text

    assert _post(admin_client, f"{PAGE}/{tag.id}/rename", name="Office kit").status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).tags == ["Office kit"] and list(_rows(admin_client)) == ["Office kit"]
    assert _post(admin_client, f"{PAGE}/{tag.id}/delete").status_code == 303
    db.expire_all()
    assert db.get(Asset, asset.id).tags is None and db.query(Tag).count() == 0
    assert "Tag deleted." in admin_client.get(PAGE).text

    log = db.query(AuditEvent).filter_by(entity_type="tag").order_by(AuditEvent.id).all()
    assert [(e.actor, e.action) for e in log] == [("admin@example.test", a) for a in ("create", "update", "delete")]


def test_only_an_unlimited_admin_or_a_role_that_manages_tags_reaches_the_list(app, db):
    office = _tag(db, "Office")
    limited = _user(db, "admin", "limited@example.test")
    paid_rows.set_limits(db, [office.id], user=limited)
    plain, keeper = paid_rows.create_role(db, "Reader", {"assets": "view"}), \
        paid_rows.create_role(db, "Tag keeper", {"assets": "view"}, ["manage_tags"])
    db.commit()
    refused = [_user(db, "staff"), _user(db, "viewer"), _user(db, "editor"), limited,
               _user(db, "custom", "reader@example.test", custom_role_id=plain.id)]
    for user in refused:
        client = _signed_in(app, user)
        assert client.get(PAGE).status_code in (303, 403), user.email
        for path in ("/new", f"/{office.id}/rename", f"/{office.id}/delete"):
            assert _post(client, PAGE + path, name="Taken over").status_code in (303, 403), (user.email, path)
    signed_out = TestClient(app, follow_redirects=False)
    assert signed_out.get(PAGE).status_code == 303 and "/login" in signed_out.get(PAGE).headers["location"]
    assert [tag.name for tag in db.query(Tag)] == ["Office"]

    allowed = _signed_in(app, _user(db, "custom", "keeper@example.test", custom_role_id=keeper.id))
    assert _post(allowed, PAGE + "/new", name="Servers").status_code == 303
    db.expire_all()
    assert {tag.name for tag in db.query(Tag)} == {"Office", "Servers"}


def test_every_change_needs_the_form_token(admin_client, db):
    office = _tag(db, "Office")
    for path in ("/new", f"/{office.id}/rename", f"/{office.id}/delete"):
        assert admin_client.post(PAGE + path, data={"name": "Forged"}).status_code == 403, path
    assert [tag.name for tag in db.query(Tag)] == ["Office"]


@pytest.mark.parametrize(("name", "words"), [
    ("   ", "Enter a name"), ("x" * 101, "at most 100"), ("a, b", "comma"), ("office", "already a tag called Office")])
def test_a_name_that_cannot_be_used_is_refused_in_words(admin_client, db, name, words):
    _tag(db, "Office")
    other = _tag(db, "Servers")
    for path in ("/new", f"/{other.id}/rename"):
        assert _post(admin_client, PAGE + path, name=name).status_code == 303
        assert words in admin_client.get(PAGE).text, path
    db.expire_all()
    assert {tag.name for tag in db.query(Tag)} == {"Office", "Servers"}


def test_a_tag_that_is_gone_is_said_to_be_gone(admin_client):
    for path in ("/999999/rename", "/999999/delete"):
        assert _post(admin_client, PAGE + path, name="Any").status_code == 303
        assert "That tag no longer exists." in admin_client.get(PAGE).text


def test_names_are_escaped(admin_client):
    _post(admin_client, PAGE + "/new", name="<b>bold</b> \"q\"")
    page = admin_client.get(PAGE).text
    assert "<b>bold</b>" not in page and "&lt;b&gt;bold" in page


def test_the_page_asks_the_same_number_of_questions_however_many_tags_there_are(app, admin_client, db):
    def queries() -> int:
        seen = []

        def note(_conn, _cursor, statement, *_rest):
            if "tag" in statement:  # not the sign-in and settings checks, which every page repeats after a few seconds
                seen.append(statement)

        event.listen(app.state.engine, "before_cursor_execute", note)
        try:
            assert admin_client.get(PAGE).status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", note)
        return len(seen)

    _tag(db, "One")
    admin_client.get(PAGE)
    few = queries()
    for n in range(30):
        tags.create_tag(db, f"Tag {n}", "test")
    db.commit()
    assert queries() == few > 0


# ------------------------------------------------------------------ another company

def test_an_admin_is_told_nothing_about_another_companys_assets_or_people(app, db, make_asset):
    office = _tag(db, "Office")
    other = Company(name="Northwind Ltd", name_key="northwind ltd")
    db.add(other)
    db.commit()
    _put(db, make_asset(name="Ours"), office)
    for n in range(2):
        _put(db, make_asset(name=f"Theirs {n}", company_id=other.id), office)
    home = db.query(User).filter_by(email="admin@example.test").one().company_id
    ours = _user(db, "viewer", "ours@example.test", company_id=home)
    theirs = _user(db, "viewer", "theirs@northwind.example.test", company_id=other.id)
    for user in (ours, theirs):
        paid_rows.set_limits(db, [office.id], user=user)
    db.commit()

    admin = _signed_in(app, _user(db, "admin", "plain.admin@example.test", company_id=home))
    assert _rows(admin)["Office"][1] == "1"
    _post(admin, f"{PAGE}/{office.id}/delete")
    page = admin.get(PAGE).text
    assert "ours@example.test, 1 person in another company" in page and "northwind" not in page.lower()

    owner = _signed_in(app, _user(db, "admin", "owner@example.test", company_id=home, is_owner=True))
    assert _rows(owner)["Office"][1] == "3"
    _post(owner, f"{PAGE}/{office.id}/delete")
    assert "theirs@northwind.example.test" in owner.get(PAGE).text
    assert db.query(Tag).count() == 1

    db.query(AccessLimit).delete()  # nobody limited any more, so the tag may go; the log every company reads has no total
    db.commit()
    _post(admin, f"{PAGE}/{office.id}/delete")
    assert db.query(AuditEvent).filter_by(entity_type="tag", action="delete").one().summary == "Deleted the tag Office"


# ------------------------------------------------------------------ what stays paid

def test_core_has_no_way_to_make_a_rule_or_a_limit(admin_client, db):
    office = _tag(db, "Office")
    person = _user(db, "viewer")
    team = Team(name="Night shift", name_key="night shift")
    db.add(team)
    rule = paid_rows.save_rule(db, {"name": "Printers", "tag_id": str(office.id), "query": "q=printer"})
    db.commit()
    for path in (f"{PAGE}/rules/new", f"{PAGE}/rules/{rule.id}"):
        assert admin_client.get(path).status_code == 404, path
    form = {"name": "Everything", "tag_id": str(office.id), "query": "q=e"}
    for path in (f"{PAGE}/rules/new", f"{PAGE}/rules/{rule.id}", f"{PAGE}/rules/{rule.id}/delete",
                 f"/admin/users/{person.id}/limits", f"/teams/{team.id}/limits"):
        assert _post(admin_client, path, **form).status_code in (404, 405), path
    assert tags.save_rule(db, form, "test") is None
    db.expire_all()
    assert db.query(AccessLimit).count() == 0 and [r.name for r in db.query(TagRule)] == ["Printers"]
    for path in (PAGE, f"/admin/users/{person.id}/edit", f"/teams/{team.id}"):
        page = admin_client.get(path)
        assert page.status_code == 200, path
        assert "/limits" not in page.text and "/admin/tags/rules" not in page.text, path


def test_rules_and_limits_a_paid_edition_stored_are_still_enforced(app, admin_client, db, make_asset):
    office, servers = _tag(db, "Office"), _tag(db, "Servers")
    paid_rows.save_rule(db, {"name": "Racks", "tag_id": str(servers.id), "query": "q=rack"})
    viewer = _user(db, "viewer")
    paid_rows.set_limits(db, [servers.id], user=viewer)
    db.commit()
    desk, rack = make_asset(name="Desk phone"), make_asset(name="Rack 9")
    _put(db, desk, office)
    db.expire_all()
    assert rack.tags == ["Servers"]  # the rule ran when the asset was saved

    client = _signed_in(app, viewer)
    page = client.get("/assets").text
    assert "Rack 9" in page and "Desk phone" not in page
    assert client.get(f"/assets/{desk.id}").status_code == 404
    assert access.limit_for(db, viewer) == {servers.id}

    row = _rows(admin_client)["Servers"]
    assert row[1] == "0 by hand, 1 by rules" and "Used by a rule" in row[2]
    _post(admin_client, f"{PAGE}/{servers.id}/delete")
    page = admin_client.get(PAGE).text
    assert "The rule Racks adds this tag." in page and "needs Assizio Intelligence" in page
    assert db.query(Tag).count() == 2


def test_help_does_not_describe_the_report_builder_core_does_not_have(admin_client):
    page = admin_client.get("/help/using")
    assert page.status_code == 200
    assert "Reports you build" not in page.text and "<em>Change</em>: ." not in page.text


# ------------------------------------------------------------------ D5 and D6: free in Core

def test_an_access_review_runs_to_its_end_and_is_sealed_in_the_audit_log(app, admin_client, db, local_mfa_off):
    person = _user(db, "viewer", "reviewed@example.test")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    assert "reviewed@example.test" in admin_client.get("/admin/access-reviews").text \
        or person.display_name in admin_client.get("/admin/access-reviews").text
    path = f"/admin/access-reviews?kind=person&id={person.id}&company_id={person.company_id}"
    doc = document_fromstring(admin_client.get(path).text)
    revision = one(doc.xpath("//input[@name='revision']"), "revision").get("value")
    form = dict(action="decision", password=ADMIN_PASSWORD, revision=revision, owner_id=admin.id, outcome="retain",
                reason="Still in post", next_review="2099-01-01")
    assert _post(admin_client, path, **{**form, "password": ""}).status_code == 403
    assert db.query(AccessDecision).count() == 0
    assert _post(admin_client, path, **form).status_code == 303
    assert "Still in post" in admin_client.get(path).text
    decision = db.query(AccessDecision).one()
    assert (decision.outcome, decision.reviewer_id) == ("retain", admin.id) and db.query(AccessReview).count() == 1
    export = _post(admin_client, "/admin/access-reviews", action="export", password=ADMIN_PASSWORD)
    assert export.status_code == 200 and "retain" in export.text

    entry = db.query(AuditEvent).filter_by(entity_type="access_review", action="review").one()
    report = audit_chain.verify(db)
    db.commit()
    db.refresh(entry)
    assert report.ok and entry.row_hash
    assert admin_client.get("/audit").status_code == 200
    with pytest.raises(Exception, match="(?i)audit"):  # the database itself refuses a change to the log
        db.query(AuditEvent).filter_by(id=entry.id).update({"summary": "Nothing happened"})
        db.commit()
    db.rollback()
    assert audit_chain.verify(db).ok
