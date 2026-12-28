"""Discussion and notes on the record pages (#267, #282; docs/NOTES-NOTIFY-SPEC.md, Task X1).

Every record page and route as each kind of reader (Admin, Editor, Viewer, Staff, a tag-limited Editor, custom roles),
escaping and links in comments, the edit window, delete, pin and resolve, follow, mention suggestions, the Notes card
on the asset page, Description and Notes on the person, team and licence product pages, and History with comments.

The X1 router is included on the app fixture here while the release owner has not yet registered it in app/main.py
(ROUTER_MODULES); the fixture adds it only when it is missing.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from lxml.html import document_fromstring, tostring
from fastapi.testclient import TestClient

from tests.html_query import one, text as node_text
from app.main import create_app
from app.models import AuditEvent, Comment, LicenceProduct, RecordFollow, User, utcnow
from app.collaboration.routes import discussion
from app.collaboration.services import comments, records
from app.m365.services import licences
from app.register.services import teams
from tests.conftest import _test_router
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_notes_notify_foundation import _custom, world  # noqa: F401  (world is a fixture)

LIMIT_TEXT = "Discussion"
ROUTE = "/records/{kind}/{record_id}/comments"


@pytest.fixture()
def app(settings):
    """The conftest app, with the X1 router included when it is not registered yet."""
    application = create_app(settings)
    application.include_router(_test_router)
    if not any(getattr(route, "path", "") == ROUTE for route in application.routes):
        application.include_router(discussion.router)
    engine = application.state.engine
    yield application
    engine.dispose()


def _as(app, person: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    client.csrf = client.post(f"/test/sign-in/{person.id}").json()["csrf"]
    return client


def _post(client: TestClient, url: str, **data):
    return client.post(url, data={"csrf_token": client.csrf, **data})


def _page(client: TestClient, url: str) -> str:
    return client.get(url).text


def _flash_of(client: TestClient, response) -> str:
    """The flash a redirect leaves for the next page: the text of that page (the flash is shown once)."""
    return client.get(response.headers["location"]).text


@pytest.fixture()
def team(db):
    made, errors = teams.create(db, "Service desk", ACTOR)
    assert errors == []
    db.commit()
    return made


@pytest.fixture()
def product(db):
    item = LicenceProduct(tenant_id=licences.tenants(db)[0], sku_id="05e9a617-0261-4cee-bb44-138d3ef5d965",
                          sku_part_number="SPE_E3", product_name="Office E3", applies_to="User",
                          capability_status="Enabled")
    db.add(item)
    db.commit()
    return item


@pytest.fixture()
def contract(make_contract):
    return make_contract(name="Email licences")


def _assert_no_comment_body(page):
    assert 'name="body"' not in page
    assert not document_fromstring(page).xpath("//*[@name='body']")


def _assert_comment_action(page, comment_id, action, label):
    section = one(document_fromstring(page).xpath("//*[@id='discussion']"), "discussion")
    comment = one(section.xpath(".//*[@id=$key]", key=f"comment-{comment_id}"), "first comment")
    assert "Alpha" in node_text(comment)
    url = f"/comments/{comment_id}/{action}"
    form = one(comment.xpath(".//form[@method='post' and @action=$url]", url=url), action)
    assert form.xpath(".//input[@type='hidden' and @name='csrf_token']")
    assert node_text(one(form.xpath(".//button[@type='submit']"), label)) == label


# --------------------------------------------------------------------------- every page, every reader

def test_every_record_page_as_each_kind_of_reader(app, db, world, contract, product, team):
    p = world["people"]
    pages = {
        "asset": f"/assets/{world['asset'].id}",
        "person": f"/people/{p['viewer'].id}",
        "contract": f"/contracts/{contract.id}",
        "licence": f"/licences/{product.id}",
        "team": f"/teams/{team.id}",
    }
    for kind, url in pages.items():
        for role in ("admin", "editor", "viewer"):
            client = _as(app, p[role] if role in p else db.query(User).filter_by(email="boss@example.test").one())
            status = 403 if (kind == "licence" and role == "viewer") else 200  # licences need an Editor (2.38.0)
            response = client.get(url)
            assert response.status_code == status, (kind, role, response.status_code)
            if status == 200:
                doc = document_fromstring(response.text)
                section = one(doc.xpath("//*[@id='discussion']"), f"{kind} discussion for {role}")
                assert section.get("aria-labelledby") == "discussion-heading", (kind, role)
                heading = one(section.xpath(".//*[@id='discussion-heading']"), "discussion heading")
                assert node_text(heading) == LIMIT_TEXT, (kind, role)
        staff = _as(app, p["staff"])
        assert staff.get(url).status_code == 403, kind


def test_a_viewer_reads_the_thread_without_the_form(app, db, world):
    asset = world["asset"]
    comments.add(db, world["people"]["editor"], "asset", asset.id, "Read me")
    db.commit()
    text = _page(_as(app, world["people"]["viewer"]), f"/assets/{asset.id}")
    assert "Read me" in text and "You can read this thread" in text
    _assert_no_comment_body(text)


def test_a_staff_member_never_reaches_a_record_page_or_its_routes(app, db, world):
    staff = _as(app, world["people"]["staff"])
    asset = world["asset"]
    assert staff.get(f"/assets/{asset.id}").status_code == 403
    assert staff.get(f"/records/asset/{asset.id}/mentions?q=vie").status_code == 403
    assert _post(staff, f"/records/asset/{asset.id}/comments", body="Hello").status_code == 403


# --------------------------------------------------------------------------- posting, refusals and drafts

def test_an_editor_posts_and_is_sent_back_to_the_new_comment(app, db, world):
    asset, editor = world["asset"], world["people"]["editor"]
    client = _as(app, editor)
    response = _post(client, f"/records/asset/{asset.id}/comments", body="Please check the disk")
    assert response.status_code == 303
    created = db.query(Comment).one()
    assert response.headers["location"] == f"/assets/{asset.id}#comment-{created.id}"
    text = _flash_of(client, response)
    assert "Comment added." in text and "Please check the disk" in text


def test_a_viewer_gets_the_services_refusal_as_the_flash(app, db, world):
    asset = world["asset"]
    client = _as(app, world["people"]["viewer"])
    response = _post(client, f"/records/asset/{asset.id}/comments", body="Can I?")
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{asset.id}#discussion"
    assert "You cannot comment on this record." in _flash_of(client, response)
    assert db.query(Comment).count() == 0


def test_a_refused_mention_keeps_the_typed_text_for_the_form(app, db, world):
    asset = world["asset"]
    client = _as(app, world["people"]["editor"])
    text = "Ask @staff@example.test about it"
    response = _post(client, f"/records/asset/{asset.id}/comments", body=text)
    page = _flash_of(client, response)
    assert discussion.comments.REFUSE_MENTION in page
    assert "Ask @staff@example.test about it" in page  # the draft in the textarea, escaped
    assert db.query(Comment).count() == 0
    again = _page(client, f"/assets/{asset.id}")
    assert "Ask @staff@example.test about it" not in again  # the draft is shown once


def test_a_comment_with_markup_shows_as_text_and_links_get_rel(app, db, world):
    asset = world["asset"]
    client = _as(app, world["people"]["editor"])
    body = "<script>alert(1)</script> javascript:alert(2) https://example.org/a?b=1&c=2"
    _post(client, f"/records/asset/{asset.id}/comments", body=body)
    page = _page(client, f"/assets/{asset.id}")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)" not in page
    assert 'href="javascript:' not in page
    url = "https://example.org/a?b=1&c=2"
    assert 'href="https://example.org/a?b=1&amp;c=2"' in page
    section = one(document_fromstring(page).xpath("//*[@id='discussion']"), "discussion")
    link = one(section.xpath(".//a[@href=$url]", url=url), "comment link")
    assert node_text(link) == url and link.get("rel") == "noopener noreferrer"


def test_the_edit_window_and_only_the_author_may_edit(app, db, world):
    asset, editor = world["asset"], world["people"]["editor"]
    author = _as(app, editor)
    _post(author, f"/records/asset/{asset.id}/comments", body="First draft")
    comment = db.query(Comment).one()
    response = _post(author, f"/comments/{comment.id}/edit", body="First, corrected")
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{asset.id}#comment-{comment.id}"
    page = _page(author, f"/assets/{asset.id}")
    assert "First, corrected" in page and "edited" in page

    other = _as(app, world["people"]["other"])
    other_page = _page(other, f"/assets/{asset.id}")
    action = f"/comments/{comment.id}/edit"
    assert f'action="{action}"' not in other_page
    assert not document_fromstring(other_page).xpath("//*[@action=$url or @formaction=$url]", url=action)
    refused = _post(other, f"/comments/{comment.id}/edit", body="Not mine")
    assert "This comment can no longer be changed." in _flash_of(other, refused)

    db.refresh(comment)
    comment.created_at = utcnow() - timedelta(minutes=16)
    db.commit()
    late = _post(author, f"/comments/{comment.id}/edit", body="Too late")
    assert "This comment can no longer be changed." in _flash_of(author, late)
    assert db.get(Comment, comment.id).body == "First, corrected"


def test_delete_leaves_comment_removed_and_an_audit_line_without_the_text(app, db, world):
    asset, editor = world["asset"], world["people"]["editor"]
    author = _as(app, editor)
    _post(author, f"/records/asset/{asset.id}/comments", body="Secret words")
    comment = db.query(Comment).one()
    admin = _as(app, db.query(User).filter_by(email="boss@example.test").one())
    response = _post(admin, f"/comments/{comment.id}/delete")
    assert response.status_code == 303
    page = _page(admin, f"/assets/{asset.id}")
    assert "comment removed" in page and "Secret words" not in page
    summaries = " ".join(event.summary + str(event.changes or "") for event in db.query(AuditEvent))
    assert f"Comment {comment.id} removed" in summaries and "Secret words" not in summaries


def test_pin_resolve_and_show_resolved(app, db, world):
    asset, editor = world["asset"], world["people"]["editor"]
    client = _as(app, editor)
    _post(client, f"/records/asset/{asset.id}/comments", body="Alpha")
    _post(client, f"/records/asset/{asset.id}/comments", body="Bravo")
    first, second = db.query(Comment).order_by(Comment.id).all()
    _post(client, f"/comments/{second.id}/pin")
    _assert_comment_action(_page(client, f"/assets/{asset.id}"), first.id, "pin", "Pin")
    pinned_page = _page(client, f"/assets/{asset.id}")
    assert pinned_page.index("Bravo") < pinned_page.index("Alpha")  # the pinned comment comes first
    _post(client, f"/comments/{first.id}/resolve")
    page = _page(client, f"/assets/{asset.id}")
    assert "Alpha" not in page and "Show resolved (1)" in page
    shown = _page(client, f"/assets/{asset.id}?resolved=1")
    _assert_comment_action(shown, first.id, "reopen", "Reopen")


def test_a_viewer_cannot_pin_or_resolve(app, db, world):
    asset = world["asset"]
    _post(_as(app, world["people"]["editor"]), f"/records/asset/{asset.id}/comments", body="Pin me")
    comment = db.query(Comment).one()
    viewer = _as(app, world["people"]["viewer"])
    response = _post(viewer, f"/comments/{comment.id}/pin")
    assert response.status_code == 303
    assert "You cannot change this comment." in _flash_of(viewer, response)
    assert db.get(Comment, comment.id).pinned is False


def test_follow_and_unfollow(app, db, world):
    asset = world["asset"]
    viewer = _as(app, world["people"]["viewer"])
    response = _post(viewer, f"/records/asset/{asset.id}/follow")
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{asset.id}#discussion"
    assert db.query(RecordFollow).filter_by(user_id=world["people"]["viewer"].id).count() == 1
    assert "Unfollow" in _page(viewer, f"/assets/{asset.id}")
    _post(viewer, f"/records/asset/{asset.id}/unfollow")
    assert db.query(RecordFollow).filter_by(user_id=world["people"]["viewer"].id).count() == 0


# --------------------------------------------------------------------------- mentions

def test_mention_suggestions_list_only_people_who_can_see_the_record(app, db, world):
    asset = world["asset"]
    viewer = _as(app, world["people"]["editor"])
    short = viewer.get(f"/records/asset/{asset.id}/mentions?q=vi")
    assert short.status_code == 200 and json.loads(short.text) == []
    found = json.loads(viewer.get(f"/records/asset/{asset.id}/mentions?q=example").text)
    emails = {row["email"] for row in found}
    assert "viewer@example.test" in emails
    assert "staff@example.test" not in emails and "limited@example.test" not in emails
    assert all(set(row) == {"name", "email"} for row in found) and len(found) <= 10


def test_a_viewer_cannot_list_people_through_mention_suggestions(app, db, world):
    """#392: mentioning needs the right to write on the record; a Viewer, or a role with people: none, gets nothing."""
    asset = world["asset"]
    viewer = _as(app, world["people"]["viewer"])
    assert viewer.get(f"/records/asset/{asset.id}/mentions?q=example").status_code == 403
    reader = _as(app, _custom(db, "Asset reader only", {"areas": {"assets": "view", "people": "none"}}))
    assert reader.get(f"/records/asset/{asset.id}/mentions?q=example").status_code == 403


@pytest.mark.parametrize("people", ["none", "view"])
def test_custom_editor_needs_people_access_for_mention_choices(app, db, world, people):
    editor = _custom(db, "Asset editor", {"areas": {"assets": "edit", "people": people}})
    writer = _as(app, editor)
    asset = world["asset"]
    url = f"/records/asset/{asset.id}/mentions"
    page = document_fromstring(_page(writer, f"/assets/{asset.id}"))
    field = one(page.xpath("//textarea[@id='comment-body']"), "comment field")
    response = writer.get(url, params={"q": "viewer"})
    if people == "none":
        assert not field.get("data-mentions")
        assert response.status_code == 403
        assert "viewer@example.test" not in response.text
    else:
        assert field.get("data-mentions") == url
        assert response.status_code == 200
        assert [choice["email"] for choice in response.json()] == ["viewer@example.test"]
    _post(writer, f"/records/asset/{asset.id}/comments", body="Check the charger")
    assert db.query(Comment).filter_by(author_id=editor.id, body="Check the charger").count() == 1


def test_a_person_past_the_five_hundredth_is_still_found_by_mention(app, db, world):
    """#392: the match runs in SQL before the limit, so the alphabet no longer hides anyone."""
    for i in range(520):
        _user(db, f"aaa{i:04d}@filler.test", "editor")
    _user(db, "zed.zebra@example.test", "editor")
    db.commit()
    asset = world["asset"]
    editor = _as(app, world["people"]["editor"])
    found = json.loads(editor.get(f"/records/asset/{asset.id}/mentions?q=zebra").text)
    assert [row["email"] for row in found] == ["zed.zebra@example.test"]
    assert [u.email for u in records.visible_people(db, "asset", asset.id, "zebra")] == ["zed.zebra@example.test"]


def test_a_mention_suggestion_for_a_hidden_record_is_not_found(app, db, world):
    hidden = world["hidden"]
    limited = _as(app, world["people"]["limited"])
    assert limited.get(f"/records/asset/{hidden.id}/mentions?q=example").status_code == 404
    assert limited.get(f"/assets/{hidden.id}").status_code == 404
    assert _post(limited, f"/records/asset/{hidden.id}/comments", body="Hi").status_code == 303
    assert _post(limited, f"/records/asset/{hidden.id}/follow").status_code == 404


def test_custom_roles_view_only_and_edit(app, db, world):
    asset = world["asset"]
    viewer_role = _custom(db, "Asset reader", {"areas": {"assets": "view"}})
    editor_role = _custom(db, "Asset writer", {"areas": {"assets": "edit"}})
    reader = _as(app, viewer_role)
    assert reader.get(f"/assets/{asset.id}").status_code == 200
    _assert_no_comment_body(_page(reader, f"/assets/{asset.id}"))
    refused = _post(reader, f"/records/asset/{asset.id}/comments", body="Hello")
    assert "You cannot comment on this record." in _flash_of(reader, refused)
    writer = _as(app, editor_role)
    _post(writer, f"/records/asset/{asset.id}/comments", body="Written by a custom role")
    assert db.query(Comment).filter_by(body="Written by a custom role").count() == 1


# --------------------------------------------------------------------------- the tag-limited Editor

def test_a_tag_limited_editor_outside_the_tag_learns_nothing(app, db, world):
    hidden = world["hidden"]
    limited = _as(app, world["people"]["limited"])
    assert limited.get(f"/assets/{hidden.id}").status_code == 404
    assert limited.get(f"/records/asset/{hidden.id}/mentions?q=example").status_code == 404
    response = _post(limited, f"/records/asset/{hidden.id}/comments", body="Hi there")
    assert response.status_code == 303 and "Hi there" not in _flash_of(limited, response)
    assert db.query(Comment).count() == 0


# --------------------------------------------------------------------------- the asset page

def test_the_notes_card_shows_escaped_notes_under_the_identity_card(app, db, world):
    asset = world["asset"]
    asset.notes = "Line one\n<b>bold</b>"
    asset.description = "Laptop for finance"
    db.commit()
    text = _page(_as(app, world["people"]["viewer"]), f"/assets/{asset.id}")
    doc = document_fromstring(text)
    heading = one(doc.xpath("//*[@id='asset-notes-heading']"), "notes heading")
    assert node_text(heading) == "Notes"
    assert heading.xpath("ancestor::*[@aria-labelledby='asset-notes-heading']")
    assert "&lt;b&gt;bold&lt;/b&gt;" in text and "<b>bold</b>" not in text
    # #628: the Identity card is in the rail beside the work (first on a phone, by CSS order), the notes are in the work.
    identity = one(doc.xpath("//aside[contains(@class, 'rec-rail')]//h3[text()='Identity']/ancestor::section[1]"), "identity card")
    assert "Laptop for finance" in node_text(identity) and not identity.xpath(".//*[@id='asset-notes-heading']")


def test_history_lists_comments_among_the_events_when_asked(app, db, world):
    asset = world["asset"]
    _post(_as(app, world["people"]["editor"]), f"/records/asset/{asset.id}/comments", body="Visible in history")
    admin = _as(app, db.query(User).filter_by(email="boss@example.test").one())

    def timeline(text: str):
        events = one(document_fromstring(text).find_class("timeline"), "history timeline")
        assert events.tag == "ol"
        return events

    plain = _page(admin, f"/assets/{asset.id}?tab=history")
    events = timeline(plain)
    assert "Visible in history" not in node_text(events)
    assert "Visible in history" not in tostring(events, encoding="unicode", with_tail=False)
    assert "Show comments in History" in plain
    shown = _page(admin, f"/assets/{asset.id}?tab=history&history=comments")
    assert "Visible in history" in node_text(timeline(shown)) and "Hide comments in History" in shown


# --------------------------------------------------------------------------- Description and Notes

def test_person_description_and_notes_save_and_show(app, db, world):
    person = world["people"]["viewer"]
    admin = _as(app, db.query(User).filter_by(email="boss@example.test").one())
    response = _post(admin, f"/people/{person.id}/edit", display_name=person.display_name, department="Finance",
                     email=person.email, description="Contact for the floor", notes="Line one\n<i>two</i>")
    assert response.status_code == 303
    page = _page(admin, f"/people/{person.id}")
    assert "Contact for the floor" in page and "&lt;i&gt;two&lt;/i&gt;" in page
    form = _page(admin, f"/people/{person.id}/edit")
    edit = one(document_fromstring(form).xpath("//form[@method='post' and @action=$url]",
                                               url=f"/people/{person.id}/edit"), "person edit")
    assert "Contact for the floor" in node_text(one(edit.xpath(".//textarea[@name='description']"), "description"))
    notes = one(edit.xpath(".//textarea[@name='notes']"), "notes")
    assert notes.get("id") == "notes" and node_text(one(edit.xpath(".//label[@for='notes']"), "notes label")) == "Notes"
    db.refresh(person)
    assert person.description == "Contact for the floor" and person.notes == "Line one\n<i>two</i>"
    line = db.query(AuditEvent).filter_by(entity_type="person", entity_id=person.id).all()
    assert any("Changed description and notes on person" in event.summary for event in line)


def test_person_notes_are_not_changed_by_a_post_without_them(app, db, world):
    person = world["people"]["viewer"]
    person.notes = "Keep me"
    db.commit()
    admin = _as(app, db.query(User).filter_by(email="boss@example.test").one())
    _post(admin, f"/people/{person.id}/edit", display_name=person.display_name, department="",
          email=person.email)
    db.refresh(person)
    assert person.notes == "Keep me"


def test_team_notes_save_show_and_audit_the_fields(app, db, world, team):
    editor = _as(app, world["people"]["editor"])
    response = _post(editor, f"/records/team/{team.id}/notes", description="Runs the desk", notes="Mon to Fri")
    assert response.status_code == 303 and response.headers["location"] == f"/teams/{team.id}#notes"
    page = _page(editor, f"/teams/{team.id}")
    assert "Runs the desk" in page and "Mon to Fri" in page
    summaries = [event.summary for event in db.query(AuditEvent).filter_by(entity_type="team", entity_id=team.id)]
    assert any("Changed description and notes on team" in s for s in summaries)
    assert "Description and notes" in page  # the form shows to an Editor


def test_licence_notes_save_and_show_for_editors(app, db, world, product):
    editor = _as(app, world["people"]["editor"])
    response = _post(editor, f"/records/licence_product/{product.id}/notes", description="Used by sales",
                     notes="Renews in March")
    assert response.status_code == 303
    page = _page(editor, f"/licences/{product.id}")
    assert "Used by sales" in page and "Renews in March" in page
    db.refresh(product)
    assert product.description == "Used by sales"


def test_notes_over_five_thousand_characters_are_refused(app, db, world, team):
    editor = _as(app, world["people"]["editor"])
    response = _post(editor, f"/records/team/{team.id}/notes", description="x" * 5001, notes="")
    assert "Description must be at most 5,000 characters." in _flash_of(editor, response)
    db.refresh(team)
    assert team.description == ""


def test_team_notes_follow_the_people_and_teams_area(app, db, world, team):
    viewer = _as(app, world["people"]["viewer"])
    assert _post(viewer, f"/records/team/{team.id}/notes", description="No", notes="").status_code == 403
    reader = _as(app, _custom(db, "Team reader", {"areas": {"people": "view"}}))
    _post(reader, f"/records/team/{team.id}/notes", description="No", notes="")  # refused with a message
    db.expire_all()
    assert db.get(type(team), team.id).description != "No"
    assert "Save description and notes" not in _page(reader, f"/teams/{team.id}")
    writer = _as(app, _custom(db, "Team writer", {"areas": {"people": "edit"}}))
    assert _post(writer, f"/records/team/{team.id}/notes", description="Yes", notes="").status_code == 303
    assert "Save description and notes" in _page(writer, f"/teams/{team.id}")


def test_a_notes_post_for_an_asset_is_not_found(app, db, world):
    editor = _as(app, world["people"]["editor"])
    assert _post(editor, f"/records/asset/{world['asset'].id}/notes", description="x", notes="").status_code == 404



# --------------------------------------------------------------------------- the route guards, on these routes

def test_the_x1_routes_carry_the_csrf_and_sign_in_guards(app):
    from app import security
    from tests.test_route_security import _app_routes, _dependency_calls

    mine = [(m, r) for m, r in _app_routes(app) if r.path.startswith(("/records/", "/comments/"))]
    assert len(mine) >= 11
    for method, route in mine:
        calls = _dependency_calls(route.dependant)
        assert any(hasattr(call, "minimum_role") for call in calls), route.path
        if method == "POST":
            assert security.require_csrf in calls, route.path


def test_the_x1_routes_refuse_anonymous_callers(app, client):
    for method, url in (("GET", "/records/asset/1/mentions?q=abc"), ("POST", "/records/asset/1/comments"),
                        ("POST", "/comments/1/pin"), ("POST", "/records/team/1/notes")):
        response = client.request(method, url, data={"body": "x"})
        assert response.status_code in (302, 303, 401, 403), (url, response.status_code)
        assert '"name"' not in response.text


def test_a_mention_posted_through_the_route_notifies_the_person(app, db, world):
    from app.models import Notification

    asset = world["asset"]
    editor = _as(app, world["people"]["editor"])
    response = _post(editor, f"/records/asset/{asset.id}/comments", body="Please look @viewer@example.test")
    assert response.status_code == 303 and response.headers["location"].startswith(f"/assets/{asset.id}#comment-")
    viewer = world["people"]["viewer"]
    assert db.query(Notification).filter_by(user_id=viewer.id, kind="mention").count() == 1
    assert "Comment added." in _flash_of(editor, response)  # the flash is in the poster's session


def test_a_comment_on_a_record_the_reader_cannot_see_is_a_plain_404_with_no_redirect(app, db, world, contract):
    """#393: every comment route answers 404 (no Location with the record's type and id) when the record is hidden."""
    comments.add(db, world["people"]["admin"], "contract", contract.id, "A private thought")
    db.commit()
    comment = db.query(Comment).one()
    nobody = _custom(db, "Assets only", {"areas": {"assets": "view"}})
    client = _as(app, nobody)
    for action in ("edit", "delete", "resolve", "reopen", "pin", "unpin"):
        response = _post(client, f"/comments/{comment.id}/{action}", body="x")
        assert response.status_code == 404, action
        assert "location" not in response.headers, action
    seeing = _as(app, _custom(db, "Contracts too", {"areas": {"contracts": "view"}}))
    response = _post(seeing, f"/comments/{comment.id}/pin")
    assert response.status_code == 303 and response.headers["location"].startswith(f"/contracts/{contract.id}#")
