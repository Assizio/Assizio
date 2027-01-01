"""#489 Move outbound mail out of open DB transactions and isolate per-list alert failures.

Pins: a service desk send is recorded and committed first and its emails go from a job (never before the commit);
each mail's outcome is recorded; a retry sends only the mails not yet sent; individual failures leave later deliveries independent; the confirm form's nonce works once; interactive notifications and the weekly digest
queue their emails instead of sending them; a failing email alert list does not stop the lists after it.
(The confirm route and the nonce are also tested in tests/test_service_desk_pages.py.)

Core's tests. Those that need ee/ are in ee/tests/test_outbound_mail.py.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.collaboration.services import comments, notifications, service_desk, suggestions
from app.models import Job, Notification, NotificationPreference, ServiceRequest, ServiceRequestMail, User, today_utc, utcnow
from app.platform.services import mail
from tests.helpers_email_alerts_foundation import outbox  # noqa: F401
from tests.test_confirmation_foundation import ACTOR  # noqa: F401
from tests.test_notes_notify_foundation import _Brand, world  # noqa: F401


DESK = "desk@example.org"


class Transport:
    """Stands in for the mail transport: every call is logged; the addresses in ``down`` are refused."""

    def __init__(self):
        self.calls: list[mail.Message] = []
        self.down: set[str] = set()

    def __call__(self, db, encryption_key, key, message, actor, config=None):
        self.calls.append(message)
        if any(part in message.subject for part in self.down):
            return mail.SendResult(False, "Could not connect to the mail server.", None)
        return mail.SendResult(True, None, None)

    def subjects(self) -> list[str]:
        return [m.subject for m in self.calls]


@pytest.fixture()
def transport(monkeypatch):
    fake = Transport()
    monkeypatch.setattr(mail, "send_message", fake)
    return fake


def _record(db, world, make_asset, count=3):
    """A committed one-email-per-record send of ``count`` assets to the service desk: ``count`` mails."""
    editor = world["people"]["editor"]
    desk = service_desk.add_address(db, DESK, "Desk", ACTOR)
    assets = [make_asset(name=f"Laptop {n}") for n in range(count)]
    picked = service_desk.reload(db, editor, "asset", [a.id for a in assets])
    request = service_desk.send(db, editor, picked, [desk.id], "Please review", "Look at these", "review", True,
                                nonce=f"nonce-{utcnow().timestamp()}")
    db.commit()
    return request


def _mails(db, request):
    db.expire_all()
    return [(m.status, m.attempts) for m in
            db.query(ServiceRequestMail).filter_by(request_id=request.id).order_by(ServiceRequestMail.position)]


# ------------------------------------------------------------------ the service desk: recorded first, sent by a job
def test_a_send_is_recorded_and_queued_and_emails_nothing(db, world, transport, make_asset, run_jobs):
    request = _record(db, world, make_asset)
    assert transport.calls == []
    assert _mails(db, request) == [("pending", 0)] * 3
    job = db.query(Job).filter_by(kind=service_desk.SEND_JOB).one()
    assert job.state == "queued" and job.payload == {"request_id": request.id}
    assert run_jobs() == 1
    assert len(transport.calls) == 3 and _mails(db, request) == [("sent", 1)] * 3


def test_nothing_is_sent_before_the_request_commits(db, world, transport, make_asset, run_jobs):
    editor = world["people"]["editor"]
    desk = service_desk.add_address(db, DESK, "Desk", ACTOR)
    db.commit()
    picked = service_desk.reload(db, editor, "asset", [make_asset(name="Laptop").id])
    service_desk.send(db, editor, picked, [desk.id], "Please review", "Text", "review", False)
    assert run_jobs() == 0 and transport.calls == []  # the job is not visible to the worker until the commit
    db.rollback()
    assert run_jobs() == 0 and transport.calls == []
    assert db.query(ServiceRequest).count() == 0 and db.query(Job).filter_by(kind=service_desk.SEND_JOB).count() == 0


def test_a_retry_sends_only_the_mails_not_yet_sent(db, world, transport, make_asset):
    request = _record(db, world, make_asset)
    transport.down = {"Laptop 1)"}
    first_run = service_desk.deliver(db, request.id, "", _Brand())
    assert (first_run.sent, first_run.failed, first_run.pending) == (2, 1, 0)
    assert _mails(db, request) == [("sent", 1), ("failed", 1), ("sent", 1)]
    transport.calls.clear()
    transport.down = set()
    again = service_desk.deliver(db, request.id, "", _Brand())
    assert again.sent == 1 and again.failed == 0
    assert [x[-9:] for x in transport.subjects()] == ["Laptop 1)"]  # the mail already sent is not sent again
    assert _mails(db, request) == [("sent", 1), ("sent", 2), ("sent", 1)]
    transport.calls.clear()
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 0 and transport.calls == []


def test_each_transport_error_is_recorded_independently(db, world, transport, make_asset):
    request = _record(db, world, make_asset, count=4)
    transport.down = {"Laptop 1)", "Laptop 2)", "Laptop 3)"}
    done = service_desk.deliver(db, request.id, "", _Brand())
    assert len(transport.calls) == 4
    assert done.error == "Could not connect to the mail server." and done.pending == 0 and done.failed == 3
    assert _mails(db, request) == [("sent", 1), ("failed", 1), ("failed", 1), ("failed", 1)]


def test_a_job_that_stops_is_retried_and_the_retry_skips_what_was_sent(db, world, transport, make_asset, run_jobs):
    request = _record(db, world, make_asset)
    transport.down = {"Laptop 1)"}
    assert run_jobs() == 1  # the job raised: the queue will try again after a pause
    db.expire_all()
    job = db.query(Job).filter_by(kind=service_desk.SEND_JOB).one()
    assert job.state == "queued" and job.attempts == 1
    status = service_desk.mail_status(db, db.get(ServiceRequest, request.id))
    assert (status.sent, status.failed, status.pending, status.retrying) == (2, 1, 0, True)
    assert "2 of 3 sent" in status.text and "will be tried again" in status.text
    transport.calls.clear()
    transport.down = set()
    job.run_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert run_jobs() == 1
    assert [x[-9:] for x in transport.subjects()] == ["Laptop 1)"]
    assert _mails(db, request) == [("sent", 1), ("sent", 2), ("sent", 1)]
    db.expire_all()
    assert db.query(Job).filter_by(kind=service_desk.SEND_JOB).one().state == "succeeded"
    assert service_desk.mail_status(db, db.get(ServiceRequest, request.id)).text == "All 3 emails are sent."


def test_service_desk_drops_a_different_company(db, world, make_asset):
    from app.models import Company

    other = Company(name="Other", name_key="other")
    db.add(other)
    db.commit()
    asset = make_asset(name="Elsewhere", company_id=other.id)
    selected = service_desk.reload(db, world["people"]["editor"], "asset", [asset.id])
    assert not selected.records and selected.dropped == 1


def test_revoked_sender_cannot_send_pending_records(db, world, transport, make_asset):
    request = _record(db, world, make_asset)
    world["people"]["editor"].is_active = False
    db.commit()
    assert service_desk.deliver(db, request.id, "", _Brand()).failed == 3
    assert not transport.calls


def test_both_channel_checkpoints_each_success(db, world, outbox, run_jobs):
    first, second = world["people"]["editor"], world["people"]["other"]
    for user in (first, second):
        db.add(NotificationPreference(user_id=user.id, kind="whats_new", channel="both"))
    db.flush()
    rows = notifications.emit(db, [first.id, second.id], "whats_new", "released", queue_emails=True)
    db.commit()
    outbox.refuse.add(first.email)
    assert run_jobs() == 1
    db.expire_all()
    job = db.query(Job).filter_by(kind="notifications.emails").one()
    assert job.state == "queued" and job.payload["ids"] == [rows[0].id]
    job.run_at = utcnow() - timedelta(seconds=1)
    db.commit()
    outbox.refuse.clear()
    assert run_jobs() == 1
    db.expire_all()
    assert [m[0] for m in outbox.sent] == [second.email, first.email]
    assert job.state == "succeeded" and job.payload["ids"] == []
    assert all(row.read_at is None for row in rows)


def test_the_manual_retry_queues_one_job_and_only_for_unsent_mails(db, world, transport, make_asset, run_jobs):
    request = _record(db, world, make_asset, count=1)
    editor = world["people"]["editor"]
    assert run_jobs() == 1
    assert service_desk.retry(db, editor, request.id) is False  # everything is sent
    db.query(ServiceRequestMail).update({ServiceRequestMail.status: "failed"})
    db.commit()
    assert service_desk.retry(db, editor, request.id) is True
    assert service_desk.retry(db, editor, request.id) is False  # one is already waiting
    db.commit()
    assert db.query(Job).filter_by(kind=service_desk.SEND_JOB, state="queued").count() == 1


def test_a_nonce_is_used_once(db, world, transport, make_asset):
    editor = world["people"]["editor"]
    desk = service_desk.add_address(db, DESK, "Desk", ACTOR)
    picked = service_desk.reload(db, editor, "asset", [make_asset(name="Laptop").id])
    first = service_desk.send(db, editor, picked, [desk.id], "Please review", "Text", "review", False, nonce="once")
    db.commit()
    with pytest.raises(service_desk.AlreadySent) as caught:
        service_desk.send(db, editor, picked, [desk.id], "Please review", "Text", "review", False, nonce="once")
    assert caught.value.request.id == first.id
    db.rollback()
    assert db.query(ServiceRequest).count() == 1
    assert db.query(ServiceRequestMail).count() == 1 and db.query(Job).filter_by(kind=service_desk.SEND_JOB).count() == 1


# ------------------------------------------------------------------ notifications: queued, not sent in the transaction
def _person(db, email, kind, channel):
    user = User(email=email, display_name=email.split("@")[0], role="editor", is_active=True)
    db.add(user)
    db.commit()
    db.add(NotificationPreference(user_id=user.id, kind=kind, channel=channel))
    db.commit()
    return user


def test_queued_emails_wait_for_the_commit_and_a_rollback_sends_nothing(db, outbox, run_jobs):  # noqa: F811
    pat = _person(db, "pat@example.test", "suggestions", "email")
    made = notifications.emit(db, [pat.id], "suggestions", "weekly", None, None, queue_emails=True)
    assert outbox.sent == [] and made[0].read_at is None
    db.rollback()
    assert run_jobs() == 0 and outbox.sent == []
    assert db.query(Notification).count() == 0 and db.query(Job).filter_by(kind=notifications.EMAIL_JOB).count() == 0
    notifications.emit(db, [pat.id], "suggestions", "weekly", None, None, queue_emails=True)
    db.commit()
    assert outbox.sent == [] and run_jobs() == 1
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]


def test_people_who_chose_the_register_only_cause_no_job(db):
    pat = _person(db, "pat@example.test", "suggestions", "app")
    notifications.emit(db, [pat.id], "suggestions", "weekly", None, None, queue_emails=True)
    db.commit()
    assert db.query(Notification).count() == 1 and db.query(Job).filter_by(kind=notifications.EMAIL_JOB).count() == 0


def test_a_comment_queues_its_mention_email_after_the_commit(db, outbox, run_jobs, make_asset):  # noqa: F811
    ed = User(email="ed@example.test", display_name="Ed", role="editor", is_active=True)
    db.add(ed)
    db.commit()
    pat = _person(db, "pat@example.test", "mention", "email")
    asset = make_asset()
    comments.add(db, ed, "asset", asset.id, "Hello @pat@example.test")
    assert outbox.sent == []
    db.commit()
    assert outbox.sent == [] and run_jobs() == 1
    assert [m[0] for m in outbox.sent] == [pat.email]


def test_the_weekly_suggestions_digest_queues_its_emails(db, outbox, run_jobs, make_asset):  # noqa: F811
    from app.collaboration.services import suggestion_inbox

    pat = _person(db, "pat@example.test", "suggestions", "email")
    make_asset(name="Digest laptop", owner_id=pat.id, warranty_end=today_utc() + timedelta(days=10))
    suggestion_inbox.evaluate(db)
    db.commit()
    assert suggestions.weekly(db) >= 1
    assert outbox.sent == []  # nothing was sent inside the transaction
    db.commit()
    assert db.query(Notification).filter_by(user_id=pat.id, kind="suggestions").count() == 1
    assert db.query(Job).filter_by(kind=notifications.EMAIL_JOB).count() == 1
    assert outbox.sent == [] and run_jobs() == 1
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]


def test_request_receipts_wait_for_full_delivery_and_notify_only_the_sender_once(db, world, transport, make_asset):
    request = _record(db, world, make_asset)
    events = db.query(Notification).filter_by(request_id=request.id).order_by(Notification.id)
    transport.down = {"Laptop 1)"}
    assert service_desk.deliver(db, request.id, "", _Brand()).failed == 1
    assert not events.count()
    transport.down.clear()
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 1
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 0
    receipt = events.one()
    assert receipt.event == "request_sent" and receipt.user_id == request.sender_id
    assert receipt.asset_id and receipt.actor_id is None
    assert "Your service desk request was sent" in notifications.describe(db, receipt)["sentence"]
    closer = world["people"]["other"]
    service_desk.close(db, closer, request.id)
    service_desk.close(db, closer, request.id)
    db.commit()
    assert [(n.user_id, n.event, n.actor_id) for n in events] == [
        (request.sender_id, "request_sent", None), (request.sender_id, "request_closed", closer.id)]


def test_request_receipts_obey_preferences_and_actor_exclusion(db, world, transport, make_asset):
    sender = world["people"]["editor"]
    request = _record(db, world, make_asset, 1)
    notifications.save_preferences(db, sender, {"service_desk": "off"})
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 1
    notifications.save_preferences(db, sender, {"service_desk": "app"})
    service_desk.close(db, sender, request.id)
    assert not db.query(Notification).filter_by(request_id=request.id).count()


def test_final_send_and_receipt_share_one_commit(db, world, transport, make_asset, monkeypatch):
    request = _record(db, world, make_asset, 1)
    commit = db.commit
    seen = []

    def track():
        db.flush()
        seen.append((db.query(ServiceRequestMail).filter_by(request_id=request.id, status="sent").count(),
                     db.query(Notification).filter_by(request_id=request.id, event="request_sent").count()))
        commit()

    monkeypatch.setattr(db, "commit", track)
    assert service_desk.deliver(db, request.id, "", _Brand()).sent == 1
    assert seen == [(1, 1)]
