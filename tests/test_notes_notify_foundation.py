"""Notes, discussion, notifications and service desk sends (issues #266, #267, #268; docs/NOTES-NOTIFY-SPEC.md design
calls 1 to 21): the services records, comments, notifications and service_desk."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.models import (AuditEvent, Comment, CommentMention, CustomRole, Notification, ServiceRequest,
                        ServiceRequestItem, User)
from app.collaboration.services import comments, notifications, records, service_desk
from app.platform.services import mail, permissions
from app.register.services import tags
from tests.test_confirmation_foundation import ACTOR, _user
from tests import paid_rows

NOW = datetime(2026, 12, 5, 12, 0)


@pytest.fixture()
def world(db, make_asset):
    people = {role: _user(db, f"{'boss' if role == 'admin' else role}@example.test", role)
              for role in ("viewer", "editor", "admin", "staff")}
    people["other"] = _user(db, "other.editor@example.test", "editor")
    asset = make_asset(name="Laptop <b>one</b>")
    hidden = make_asset(name="Untagged server")
    limited = _user(db, "limited@example.test", "editor")
    tag = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    paid_rows.set_limits(db, [tag.id], ACTOR, user=limited)
    db.commit()
    people["limited"] = limited
    return {"people": people, "asset": asset, "hidden": hidden}


def _custom(db, name, grants):
    role = CustomRole(name=name, name_key=name.lower(), permissions=permissions.to_json(permissions.clean(grants)))
    db.add(role)
    db.commit()
    user = User(email=f"{name.lower().replace(' ', '.')}@example.test", display_name=name, role="custom",
                custom_role_id=role.id, is_active=True)
    db.add(user)
    db.commit()
    return user


# --------------------------------------------------------------------------- who can see (calls 1, 2, 7)

def test_who_can_see_and_write_a_record(db, world):
    p, asset = world["people"], world["asset"]
    assert records.can_see(db, p["viewer"], "asset", asset.id) and not records.can_write(db, p["viewer"], "asset", asset.id)
    assert records.can_write(db, p["editor"], "asset", asset.id)
    assert not records.can_see(db, p["staff"], "asset", asset.id)
    assert not records.can_see(db, p["limited"], "asset", asset.id)  # outside the tag limit
    assert not records.can_see(db, p["editor"], "asset", 999_999)
    nothing = _custom(db, "No areas", {})
    viewer = _custom(db, "Asset viewer", {"areas": {"assets": "view"}})
    assert not records.can_see(db, nothing, "asset", asset.id)
    assert records.can_see(db, viewer, "asset", asset.id) and not records.can_write(db, viewer, "asset", asset.id)
    p["editor"].is_active = False
    assert not records.can_see(db, p["editor"], "asset", asset.id)


def test_suggestions_list_only_people_who_can_see_the_record(db, world):
    p, asset = world["people"], world["asset"]
    names = {u.email for u in records.visible_people(db, "asset", asset.id, "example")}
    assert "viewer@example.test" in names and "staff@example.test" not in names and "limited@example.test" not in names


# --------------------------------------------------------------------------- comments (calls 4 to 10)

def test_a_comment_mentions_notifies_and_follows(db, world):
    p, asset = world["people"], world["asset"]
    comments.follow(db, p["other"], "asset", asset.id)
    comment = comments.add(db, p["editor"], "asset", asset.id, "Please check @viewer@example.test", now=NOW)
    db.commit()
    assert [m.user_id for m in db.query(CommentMention)] == [p["viewer"].id]
    mine = {(n.user_id, n.kind) for n in db.query(Notification)}
    assert mine == {(p["viewer"].id, "mention"), (p["other"].id, "followed")}
    assert comments.is_following(db, p["editor"], "asset", asset.id)
    row = db.query(Notification).filter_by(user_id=p["viewer"].id).one()
    assert row.asset_id == asset.id and row.comment_id == comment.id
    assert not hasattr(row, "body") and "check" not in str({c.name: getattr(row, c.name) for c in row.__table__.c})
    reply = comments.add(db, p["admin"], "asset", asset.id, "Done", now=NOW)
    db.commit()
    assert db.query(Notification).filter_by(user_id=p["editor"].id, kind="reply", comment_id=reply.id).count() == 1


def test_a_mention_of_someone_who_cannot_see_the_record_is_refused(db, world):
    p, asset = world["people"], world["asset"]
    for text in ("Ask @limited@example.test", "Ask @staff@example.test", "Ask @nobody@example.test"):
        with pytest.raises(comments.CommentError) as caught:
            comments.add(db, p["editor"], "asset", asset.id, text)
        assert str(caught.value) == comments.REFUSE_MENTION
    db.rollback()
    assert db.query(Comment).count() == 0 and db.query(Notification).count() == 0


def test_viewers_and_staff_cannot_comment(db, world):
    p, asset = world["people"], world["asset"]
    for role in ("viewer", "staff", "limited"):
        with pytest.raises(comments.CommentError):
            comments.add(db, p[role], "asset", asset.id, "Hello")


def test_edit_within_fifteen_minutes_by_the_author_only(db, world):
    p, asset = world["people"], world["asset"]
    comment = comments.add(db, p["editor"], "asset", asset.id, "First", now=NOW)
    comments.edit(db, p["editor"], comment.id, "First, corrected", now=NOW + timedelta(minutes=14))
    assert comment.edited_at is not None and comment.body == "First, corrected"
    with pytest.raises(comments.CommentError):
        comments.edit(db, p["editor"], comment.id, "Late", now=NOW + timedelta(minutes=16))
    with pytest.raises(comments.CommentError):
        comments.edit(db, p["other"], comment.id, "Not mine", now=NOW + timedelta(minutes=1))


def test_delete_leaves_comment_removed_and_an_audit_line_without_the_text(db, world):
    p, asset = world["people"], world["asset"]
    comment = comments.add(db, p["editor"], "asset", asset.id, "Secret words @viewer@example.test", now=NOW)
    with pytest.raises(comments.CommentError):
        comments.delete(db, p["other"], comment.id)
    comments.delete(db, p["admin"], comment.id)
    db.commit()
    assert comment.body == "" and comment.deleted_at is not None
    assert db.query(CommentMention).count() == 0
    lines = " ".join(e.summary for e in db.query(AuditEvent)) if hasattr(AuditEvent, "summary") else \
        " ".join(str(e.__dict__) for e in db.query(AuditEvent))
    assert f"Comment {comment.id} removed" in lines and "Secret words" not in lines


def test_resolve_and_one_pinned_comment(db, world):
    p, asset = world["people"], world["asset"]
    first = comments.add(db, p["editor"], "asset", asset.id, "One", now=NOW)
    second = comments.add(db, p["editor"], "asset", asset.id, "Two", now=NOW + timedelta(minutes=1))
    comments.pin(db, p["editor"], second.id)
    comments.pin(db, p["editor"], first.id)
    assert (first.pinned, second.pinned) == (True, False)
    assert comments.thread(db, "asset", asset.id)[0].id == first.id
    comments.resolve(db, p["editor"], second.id)
    assert [c.id for c in comments.thread(db, "asset", asset.id)] == [first.id]
    assert len(comments.thread(db, "asset", asset.id, show_resolved=True)) == 2
    with pytest.raises(comments.CommentError):
        comments.pin(db, p["viewer"], second.id)


def test_comments_go_with_their_record_and_a_removed_author_stays_as_removed_person(db, world, make_asset):
    p = world["people"]
    person = _user(db, "subject@example.test", "viewer")
    on_person = comments.add(db, p["editor"], "person", person.id, "About this person")
    by_person_author = _user(db, "writer@example.test", "editor")
    asset = make_asset(name="Elsewhere")
    elsewhere = comments.add(db, by_person_author, "asset", asset.id, "Written by someone who leaves")
    db.commit()
    on_person_id, elsewhere_id = on_person.id, elsewhere.id
    db.delete(person)
    db.delete(by_person_author)
    db.commit()
    db.expire_all()
    assert db.query(Comment).filter_by(id=on_person_id).count() == 0
    kept = db.get(Comment, elsewhere_id)
    assert kept is not None and kept.author_id is None and comments.author_name(db, kept) == "removed person"
    db.delete(asset)
    db.commit()
    db.expire_all()
    assert db.query(Comment).filter_by(id=elsewhere_id).count() == 0


def test_links_are_split_for_the_template_and_nothing_else_is_markup():
    pieces = comments.split_links("See https://example.org/x?a=1 and <b>this</b> javascript:alert(1)")
    assert ("link", "https://example.org/x?a=1") in pieces
    assert all(kind == "text" for kind, value in pieces if "javascript" in value or "<b>" in value)


# --------------------------------------------------------------------------- notifications (calls 11 to 15)

def test_a_notification_is_hidden_and_not_counted_once_the_reader_cannot_see_the_record(db, world):
    p, asset = world["people"], world["asset"]
    comments.add(db, p["editor"], "asset", asset.id, "Hi @other@example.test".replace("other@", "other.editor@"),
                 now=NOW)
    db.commit()
    reader = p["other"]
    assert notifications.unread_count(db, reader) == 1 and len(notifications.visible(db, reader)) == 1
    tag = tags.create_tag(db, "Elsewhere", ACTOR)
    db.commit()
    paid_rows.set_limits(db, [tag.id], ACTOR, user=reader)
    db.commit()
    assert notifications.unread_count(db, reader) == 0 and notifications.visible(db, reader) == []


def test_a_digest_leaves_out_a_notification_once_the_reader_cannot_see_the_record(db, world):
    p, asset = world["people"], world["asset"]
    reader = p["other"]
    notifications.save_preferences(db, reader, {"mention": "digest"})
    comments.add(db, p["editor"], "asset", asset.id, "Hi @other.editor@example.test", now=NOW)
    db.commit()
    assert len(notifications.digest_due(db, reader)) == 1
    tag = tags.create_tag(db, "Elsewhere", ACTOR)
    db.commit()
    paid_rows.set_limits(db, [tag.id], ACTOR, user=reader)
    db.commit()
    assert notifications.digest_due(db, reader) == []


def test_unread_visibility_is_batched_and_skipped_when_nothing_is_unread(db, world, monkeypatch):
    p, asset = world["people"], world["asset"]
    for index in range(4):
        comments.add(db, p["editor"], "asset", asset.id, f"Hi {index} @viewer@example.test", now=NOW)
    db.commit()
    asked = []
    real = notifications.visible_query

    def checked(*args, **kwargs):
        asked.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(notifications, "visible_query", checked)
    monkeypatch.setattr(notifications, "_may_see", lambda *a: pytest.fail("per-row permission lookup"))
    assert notifications.unread_count(db, p["viewer"]) == 4
    assert asked == [{"unread_only": True}]
    notifications.mark_read(db, p["viewer"])
    db.commit()
    asked.clear()
    assert notifications.unread_count(db, p["viewer"]) == 0 and asked == []


def test_preferences_off_digest_and_defaults(db, world):
    p, asset = world["people"], world["asset"]
    notifications.save_preferences(db, p["viewer"], {"mention": "off"})
    comments.add(db, p["editor"], "asset", asset.id, "Hi @viewer@example.test", now=NOW)
    assert db.query(Notification).filter_by(user_id=p["viewer"].id).count() == 0
    notifications.save_preferences(db, p["viewer"], {"mention": "digest"})
    comments.add(db, p["editor"], "asset", asset.id, "Again @viewer@example.test", now=NOW)
    row = db.query(Notification).filter_by(user_id=p["viewer"].id).one()
    assert row.digest and notifications.digest_due(db, p["viewer"]) == [row]
    assert notifications.save_defaults(db, {"mention": "loud"}, ACTOR)
    assert notifications.save_defaults(db, {"mention": "app"}, ACTOR) == []
    assert notifications.preferences(db, p["admin"])["mention"] == "app"


def test_mark_read_touches_only_the_readers_own(db, world):
    p, asset = world["people"], world["asset"]
    comments.add(db, p["editor"], "asset", asset.id, "@viewer@example.test @boss@example.test", now=NOW)
    db.commit()
    theirs = db.query(Notification).filter_by(user_id=p["admin"].id).one()
    assert notifications.mark_read(db, p["viewer"], [theirs.id]) == 0
    assert notifications.mark_read(db, p["viewer"]) == 1
    assert db.get(Notification, theirs.id).read_at is None


def test_staff_get_only_their_own_items_and_old_notifications_go(db, world, make_asset):
    p = world["people"]
    staff = p["staff"]
    mine = make_asset(name="Staff laptop")
    mine.assigned_user_id = staff.id
    other = make_asset(name="Not theirs")
    db.commit()
    notifications.emit(db, [staff.id], "owner_confirmation", "due", ("asset", mine.id), now=NOW)
    notifications.emit(db, [staff.id], "owner_confirmation", "due", ("asset", other.id), now=NOW)
    notifications.emit(db, [staff.id], "mention", "mentioned", ("asset", mine.id), now=NOW)
    notifications.emit(db, [staff.id], "connector_failure", "failed", None, now=NOW)
    assert [(n.kind, n.asset_id) for n in db.query(Notification)] == [("owner_confirmation", mine.id)]
    notifications.emit(db, [p["admin"].id], "connector_failure", "failed", None, now=NOW - timedelta(days=91))
    assert notifications.housekeeping(db, now=NOW) == 1


# --------------------------------------------------------------------------- service desk (calls 16 to 21)

@pytest.fixture()
def sent(monkeypatch):
    out = []

    def fake(db, key, *args, **kwargs):
        message = args[1] if len(args) > 1 else kwargs["message"]
        out.append(message)
        return mail.SendResult(True, None, None)

    monkeypatch.setattr(mail, "send_message", lambda db, encryption_key, key, message, actor, config=None:
                        (out.append(message), mail.SendResult(True, None, None))[1])
    return out


class _Brand:
    organisation_name = "Org"
    product_name = "Assizio"
    footer_text = ""
    primary = "#123456"


def test_addresses_and_subjects_refuse_control_characters(db):
    with pytest.raises(service_desk.SendError):
        service_desk.add_address(db, "desk@example.org\r\nBcc: x@evil.test", "Desk", ACTOR)
    with pytest.raises(service_desk.SendError):
        service_desk.add_address(db, "not an address", "Desk", ACTOR)
    service_desk.add_address(db, "Desk@Example.org", "Desk", ACTOR)
    with pytest.raises(service_desk.SendError):
        service_desk.add_address(db, "desk@example.org", "Again", ACTOR)
    for subject in ("Line one\r\nBcc: x@evil.test", "a\nb", "tab\there", "", "x" * 201):
        with pytest.raises(service_desk.SendError):
            service_desk.check_subject(subject)
    assert service_desk.check_subject("  Please review  ") == "Please review"


def test_the_selection_is_reloaded_under_the_senders_scope(db, world):
    p, asset, hidden = world["people"], world["asset"], world["hidden"]
    picked = service_desk.reload(db, p["editor"], "asset", [asset.id, hidden.id, hidden.id, "x", 999_999])
    assert [r.id for r in picked.records] == [asset.id, hidden.id] and picked.dropped == 1
    limited = service_desk.reload(db, p["limited"], "asset", [asset.id, hidden.id])
    assert limited.records == [] and limited.dropped == 2
    with pytest.raises(service_desk.SendError):
        service_desk.reload(db, p["editor"], "asset", list(range(1, 502)))


def test_a_send_goes_only_to_listed_addresses_escapes_values_and_is_audited_on_each_record(db, world, sent):
    p, asset, hidden = world["people"], world["asset"], world["hidden"]
    desk = service_desk.add_address(db, "desk@example.org", "Desk", ACTOR)
    picked = service_desk.reload(db, p["editor"], "asset", [asset.id, hidden.id])
    with pytest.raises(service_desk.SendError):
        service_desk.send(db, p["editor"], picked, [desk.id + 100], "Review", "Text", "review", False)
    request = service_desk.send(db, p["editor"], picked, [desk.id], "Please review", "Look at these", "review",
                                False, now=NOW)
    db.commit()
    assert sent == []  # recording the send emails nothing (#489); the job does, after the commit
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 1
    assert len(sent) == 1 and sent[0].to == "desk@example.org" and sent[0].subject == "Please review"
    assert "Laptop &lt;b&gt;one&lt;/b&gt;" in sent[0].html and "<b>one</b>" not in sent[0].html
    assert db.query(ServiceRequestItem).filter_by(request_id=request.id).count() == 2
    lines = [str(e.__dict__) for e in db.query(AuditEvent)]
    assert sum(f"request {request.id}" in line for line in lines) == 2
    assert [r.id for r in service_desk.open_requests(db, "asset", asset.id)] == [request.id]
    service_desk.close(db, p["editor"], request.id)
    assert service_desk.open_requests(db, "asset", asset.id) == []


def test_one_email_per_record_never_puts_a_record_name_on_two_header_lines(db, world, sent, make_asset):
    p = world["people"]
    tricky = make_asset(name="Evil\r\nBcc: x@evil.test")
    desk = service_desk.add_address(db, "desk@example.org", "Desk", ACTOR)
    picked = service_desk.reload(db, p["editor"], "asset", [tricky.id, world["asset"].id])
    request = service_desk.send(db, p["editor"], picked, [desk.id], "Please review", "Text", "review", True)
    db.commit()
    service_desk.deliver(db, request.id, "", _Brand())
    assert len(sent) == 2 and all("\n" not in m.subject and "\r" not in m.subject for m in sent)


def test_who_may_send(db, world, sent):
    p = world["people"]
    assert permissions.may_send_records(db, p["editor"]) and permissions.may_send_records(db, p["admin"])
    assert not permissions.may_send_records(db, p["viewer"]) and not permissions.may_send_records(db, p["staff"])
    assert not permissions.may_send_records(db, _custom(db, "Plain", {"areas": {"assets": "edit"}}))
    assert permissions.may_send_records(db, _custom(db, "Sender", {"areas": {"assets": "edit"},
                                                                   "actions": ["send_records"]}))
    desk = service_desk.add_address(db, "desk@example.org", "Desk", ACTOR)
    picked = service_desk.reload(db, p["editor"], "asset", [world["asset"].id])
    with pytest.raises(service_desk.SendError):
        service_desk.send(db, p["viewer"], picked, [desk.id], "Review", "Text", "review", False)


def test_the_next_sync_confirms_or_says_still_present(db, world, sent):
    p, asset, hidden = world["people"], world["asset"], world["hidden"]
    desk = service_desk.add_address(db, "desk@example.org", "Desk", ACTOR)
    picked = service_desk.reload(db, p["editor"], "asset", [asset.id, hidden.id])
    request = service_desk.send(db, p["editor"], picked, [desk.id], "Remove", "Text", "remove", False,
                                now=NOW)
    asset.lifecycle_stage = "retired"
    db.commit()
    assert service_desk.check_after_sync(db, now=NOW + timedelta(hours=1)) == 2
    outcomes = {i.asset_id: i.outcome for i in db.query(ServiceRequestItem).filter_by(request_id=request.id)}
    assert outcomes == {asset.id: "confirmed", hidden.id: "present"}
    assert db.query(Notification).filter_by(user_id=p["editor"].id, kind="service_desk").count() == 2
    assert db.get(ServiceRequest, request.id).closed_at is None


def test_a_demoted_admin_stops_seeing_admin_only_standalone_notifications(db, world):
    """#394: a notification with no record is re-checked against the kind, so a demoted Admin loses connector failures."""
    admin = world["people"]["admin"]
    db.add(Notification(user_id=admin.id, kind="connector_failure", event="due", created_at=NOW))
    db.commit()
    assert [n.kind for n in notifications.visible(db, admin)] == ["connector_failure"]
    assert notifications.unread_count(db, admin) == 1
    admin.role = "editor"
    db.commit()
    assert notifications.visible(db, admin) == []
    assert notifications.unread_count(db, admin) == 0


def test_check_after_sync_confirms_lost_stolen_assets(db, world, sent):
    """#466: lost_stolen is in constants.INACTIVE_STAGES so check_after_sync confirms it instead of marking present."""
    p, asset = world["people"], world["asset"]
    desk = service_desk.add_address(db, "desk@example.org", "Desk", ACTOR)
    picked = service_desk.reload(db, p["editor"], "asset", [asset.id])
    request = service_desk.send(db, p["editor"], picked, [desk.id], "Recover", "Text", "remove", False, now=NOW)
    asset.lifecycle_stage = "lost_stolen"
    db.commit()
    assert service_desk.check_after_sync(db, now=NOW + timedelta(hours=1)) == 1
    item = db.query(ServiceRequestItem).filter_by(request_id=request.id, asset_id=asset.id).one()
    assert item.outcome == "confirmed"
    notif = db.query(Notification).filter_by(user_id=p["editor"].id, kind="service_desk").one()
    assert notif.event == "request_confirmed"
