"""#391 and #347: the "Email" channel never silently drops a notification, and What's new announces once.

An email-only notification is read on arrival only when its email was sent; when email is off, incomplete or refused
it stays unread in the register. Every source that emits a notification sends through the register's own mailer.
What's new is announced by one request, however many open the page at once, and in bulk.
"""

from __future__ import annotations

import threading
from datetime import datetime

import pytest

from app.collaboration.services import notifications
from app.models import AppSetting, Notification, NotificationPreference, User
from app.platform.services import whats_new
from tests.helpers_email_alerts_foundation import outbox  # noqa: F401


NOW = datetime(2026, 12, 5, 12, 0, 0)


def _user(db, email, role="viewer"):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def _choose(db, user, kind, channel):
    db.add(NotificationPreference(user_id=user.id, kind=kind, channel=channel))
    db.commit()


def _rows(db, user, kind):
    db.expire_all()
    return db.query(Notification).filter_by(user_id=user.id, kind=kind).all()


def _nothing_announced(db):
    """A register from before announcements were kept. A new one starts with its own version marked (#1006)."""
    db.query(AppSetting).filter_by(key=whats_new.ANNOUNCED_KEY).delete()
    db.commit()


# ------------------------------------------------------------------ the channel
def test_email_only_with_email_switched_off_stays_unread_in_the_register(db):
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "email")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    assert len(made) == 1 and made[0].read_at is None
    assert notifications.unread_count(db, person) == 1


def test_email_only_is_sent_and_then_read(db, outbox):  # noqa: F811
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "email")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]
    assert made[0].read_at == NOW


def test_email_only_refused_by_the_mail_server_stays_unread(db, outbox):  # noqa: F811
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "email")
    outbox.refuse.add("pat@example.test")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    assert outbox.sent == [] and made[0].read_at is None
    assert notifications.unread_count(db, person) == 1


def test_both_is_sent_and_stays_unread(db, outbox):  # noqa: F811
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "both")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    assert len(outbox.sent) == 1 and made[0].read_at is None


def test_a_mailer_that_raises_never_loses_the_notification(db):
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "email")

    def boom(user, row):
        raise RuntimeError("smtp down")

    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW, mailer=boom)
    db.commit()
    assert len(made) == 1 and made[0].read_at is None


def test_the_alert_jobs_that_send_their_own_email_still_read_it_on_arrival(db):
    person = _user(db, "pat@example.test", "editor")
    _choose(db, person, "whats_new", "email")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW, emailed_by_caller=True)
    assert made[0].read_at == NOW


def test_the_organisation_default_and_each_persons_own_choice_are_both_honoured(db, outbox):  # noqa: F811
    a, b, c = (_user(db, f"{n}@example.test", "editor") for n in "abc")
    _choose(db, b, "whats_new", "off")
    _choose(db, c, "whats_new", "email")
    made = notifications.emit(db, [a.id, b.id, c.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    assert {m.user_id for m in made} == {a.id, c.id}  # b is off; a has the default (in the register)
    assert [m[0] for m in outbox.sent] == ["c@example.test"]


# ------------------------------------------------------------------ the seven emitters send through the mailer
def test_a_check_out_chosen_as_email_is_emailed(db, outbox, make_asset, run_jobs):  # noqa: F811
    from app.collaboration.services import checkouts

    ed = _user(db, "ed@example.test", "editor")
    vi = _user(db, "vi@example.test", "viewer")
    _choose(db, vi, "checkout", "both")
    checkouts.check_out(db, make_asset(name="Laptop A"), vi, ed, {}, now=NOW)
    assert outbox.sent == []  # #489: nothing leaves before the commit
    db.commit()
    assert outbox.sent == []  # nor in the request: the queued job sends
    assert run_jobs() == 1
    assert [m[0] for m in outbox.sent] == ["vi@example.test"]


def test_a_problem_report_reply_chosen_as_email_is_emailed(db, outbox, run_jobs):  # noqa: F811
    from app.models import SupportOperator
    from app.platform.services import problem_reports as pr

    sam = _user(db, "sam@example.test", "staff")
    _choose(db, sam, "problem_reply", "email")
    op = SupportOperator(email="support-op@example.test", display_name="Support op", password_hash="x", mfa_secret="x")
    db.add(op)
    db.commit()
    report, errors = pr.create(db, sam, "problem", "", "It broke", "/assets")
    assert errors == []
    db.commit()
    assert pr.reply(db, report, op, "We are looking into it") == []
    db.commit()
    assert outbox.sent == [] and run_jobs() == 1
    assert [m[0] for m in outbox.sent] == ["sam@example.test"]
    assert all(r.read_at is not None for r in _rows(db, sam, "problem_reply"))


def test_connector_failures_and_weekly_suggestions_chosen_as_email_are_emailed(db, outbox, run_jobs):  # noqa: F811
    from app.collaboration.services import notify_sources

    admin = db.query(User).filter_by(email="admin@example.test").one()
    pat = _user(db, "pat@example.test", "editor")
    _choose(db, admin, "connector_failure", "email")
    _choose(db, pat, "suggestions", "email")
    notify_sources.connector_failure(db, "someone@example.test")
    notifications.emit(db, [pat.id], "suggestions", "weekly", None, None, now=NOW, queue_emails=True)
    db.commit()
    assert outbox.sent == [] and run_jobs() == 2
    assert sorted(m[0] for m in outbox.sent) == ["admin@example.test", "pat@example.test"]


def test_a_comment_edit_that_adds_a_mention_chosen_as_email_is_emailed(db, outbox, make_asset, run_jobs):  # noqa: F811
    from app.collaboration.services import comments

    ed = _user(db, "ed@example.test", "editor")
    pat = _user(db, "pat@example.test", "editor")
    _choose(db, pat, "mention", "email")
    asset = make_asset()
    comment = comments.add(db, ed, "asset", asset.id, "Hello")
    db.commit()
    comments.edit(db, ed, comment.id, "Hello @pat@example.test")
    db.commit()
    assert len(_rows(db, pat, "mention")) == 1
    assert outbox.sent == [] and run_jobs() == 1
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]


# ------------------------------------------------------------------ #347 What's new
def test_the_first_ever_announcement_and_a_second_one_make_one_set_of_notifications(db):
    _nothing_announced(db)
    _user(db, "ed@example.test", "editor")
    assert db.get(AppSetting, whats_new.ANNOUNCED_KEY) is None
    assert whats_new.announce(db, version="9.9.9", now=NOW) == 2
    db.commit()
    assert whats_new.announce(db, version="9.9.9", now=NOW) == 0
    db.commit()
    assert db.query(Notification).filter_by(kind="whats_new").count() == 2


def test_two_parallel_visits_announce_once(app, db):
    _user(db, "ed@example.test", "editor")
    gate = threading.Barrier(2)
    results: list[int] = []
    errors: list[BaseException] = []

    def visit():
        session = app.state.session_factory()
        try:
            gate.wait(timeout=10)
            made = whats_new.announce(session, version="9.9.9", now=NOW)
            session.commit()
            results.append(made)
        except BaseException as exc:  # noqa: BLE001 - the test reports it
            errors.append(exc)
            session.rollback()
        finally:
            session.close()

    threads = [threading.Thread(target=visit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert sorted(results) == [0, 2]  # one request announced to the admin and the editor, the other did nothing
    assert db.query(Notification).filter_by(kind="whats_new").count() == 2


def test_the_announcement_lock_id_is_in_the_registry_and_unique():
    from app.platform.services import lock_ids

    values = [v for k, v in vars(lock_ids).items() if k.endswith(("LOCK_ID", "LOCK_KEY", "LOCK_CLASS"))]
    assert whats_new.ANNOUNCE_LOCK_ID == lock_ids.WHATS_NEW_ANNOUNCE_LOCK_ID
    assert values.count(whats_new.ANNOUNCE_LOCK_ID) == 1


def test_emitting_to_many_people_does_not_query_per_person(db):
    from sqlalchemy import event

    people = [_user(db, f"p{n}@example.test", "editor") for n in range(30)]
    count = 0

    def tick(*args, **kwargs):
        nonlocal count
        count += 1

    event.listen(db.get_bind(), "before_cursor_execute", tick)
    try:
        made = notifications.emit(db, [p.id for p in people], "whats_new", "released", None, None, now=NOW)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", tick)
    assert len(made) == 30
    assert count < 15, count


# ------------------------------------------------------------------ #347 the emails are the worker's
def test_announcing_queues_one_email_job_and_sends_nothing(db, outbox):  # noqa: F811
    from app.models import Job

    pat = _user(db, "pat@example.test", "editor")
    _choose(db, pat, "whats_new", "email")
    assert whats_new.announce(db, version="9.9.9", now=NOW) == 2
    db.commit()
    assert outbox.sent == []
    assert [r.read_at for r in _rows(db, pat, "whats_new")] == [None]  # email-only stays unread until it goes out
    jobs_ = db.query(Job).filter_by(kind=whats_new.EMAIL_JOB).all()
    assert len(jobs_) == 1 and jobs_[0].state == "queued"
    assert whats_new.announce(db, version="9.9.9", now=NOW) == 0
    db.commit()
    assert db.query(Job).filter_by(kind=whats_new.EMAIL_JOB).count() == 1


def test_opening_whats_new_sends_no_email_and_the_worker_sends_it_once(admin_client, app, db, outbox, run_jobs):  # noqa: F811
    from app.models import Job

    _nothing_announced(db)
    pat = _user(db, "pat@example.test", "editor")
    _choose(db, pat, "whats_new", "email")
    assert admin_client.get("/whats-new").status_code == 200
    assert outbox.sent == []
    assert db.query(Job).filter_by(kind=whats_new.EMAIL_JOB, state="queued").count() == 1
    run_jobs()
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]
    assert all(r.read_at is not None for r in _rows(db, pat, "whats_new"))
    assert db.query(Job).filter_by(kind=whats_new.EMAIL_JOB).one().state == "succeeded"
    admin_client.get("/whats-new")
    run_jobs()
    assert len(outbox.sent) == 1


def test_the_email_job_run_again_does_not_resend_email_only_and_leaves_failures_unread(db, outbox):  # noqa: F811
    pat = _user(db, "pat@example.test", "editor")
    bob = _user(db, "bob@example.test", "editor")
    _choose(db, pat, "whats_new", "email")
    _choose(db, bob, "whats_new", "email")
    outbox.refuse.add("bob@example.test")
    made = notifications.emit(db, [pat.id, bob.id], "whats_new", "released", None, None, now=NOW, defer_email=True)
    db.commit()
    ids = [n.id for n in made]
    assert notifications.send_emails(db, ids, now=NOW) == 1
    db.commit()
    assert [m[0] for m in outbox.sent] == ["pat@example.test"]
    assert _rows(db, pat, "whats_new")[0].read_at is not None and _rows(db, bob, "whats_new")[0].read_at is None
    outbox.refuse.clear()
    assert notifications.send_emails(db, ids, now=NOW) == 1  # pat is skipped, bob is tried again
    db.commit()
    assert [m[0] for m in outbox.sent] == ["pat@example.test", "bob@example.test"]


def test_the_email_job_with_email_off_leaves_email_only_unread(db):
    pat = _user(db, "pat@example.test", "editor")
    _choose(db, pat, "whats_new", "email")
    made = notifications.emit(db, [pat.id], "whats_new", "released", None, None, now=NOW, defer_email=True)
    db.commit()
    assert notifications.send_emails(db, [n.id for n in made], now=NOW) == 0
    assert _rows(db, pat, "whats_new")[0].read_at is None


# ------------------------------------------------------------------ #477: send_digests lock + per-user commit
def test_send_digests_skips_when_advisory_lock_is_held_and_commits_per_user(db, outbox, settings, monkeypatch):  # noqa: F811
    from app.collaboration.services import notification_mail
    from app.platform.services import branding as branding_service, lock_ids, run_lock

    a = _user(db, "a.digest@example.test", "editor")
    b = _user(db, "b.digest@example.test", "editor")
    for person in (a, b):
        _choose(db, person, "whats_new", "digest")
    notifications.emit(db, [a.id, b.id], "whats_new", "released", None, None, now=NOW)
    db.commit()
    brand = branding_service.load(db, settings, check_files=False)

    # 1. While another connection holds NOTIFICATIONS_DIGEST_LOCK_ID, send_digests returns (0, 0) and sends nothing.
    with run_lock.held(db, lock_ids.NOTIFICATIONS_DIGEST_LOCK_ID) as held:
        assert held is True
        assert notification_mail.send_digests(db, settings.encryption_key, brand) == (0, 0)
        assert outbox.sent == []

    # 2. If user 2 blows up mid-run after user 1 succeeded, user 1 is already committed (digest=False) and not resent.
    real_send = notification_mail.mail.send_message
    calls = [0]

    def boom_on_second(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 2:
            raise RuntimeError("smtp crashed mid-run")
        return real_send(*args, **kwargs)

    monkeypatch.setattr(notification_mail.mail, "send_message", boom_on_second)
    with pytest.raises(RuntimeError, match="smtp crashed"):
        notification_mail.send_digests(db, settings.encryption_key, brand)
    db.rollback()
    assert [m[0] for m in outbox.sent] == ["a.digest@example.test"]
    assert _rows(db, a, "whats_new")[0].digest is False
    assert _rows(db, b, "whats_new")[0].digest is True

    monkeypatch.setattr(notification_mail.mail, "send_message", real_send)
    assert notification_mail.send_digests(db, settings.encryption_key, brand) == (1, 0)
    assert [m[0] for m in outbox.sent] == ["a.digest@example.test", "b.digest@example.test"]
    assert _rows(db, b, "whats_new")[0].digest is False


# ------------------------------------------------------------------ #429 the release in the notification
def test_a_whats_new_notification_names_its_release_and_summary(db):
    _nothing_announced(db)
    newest = whats_new.load()[0][0]
    _user(db, "ed@example.test", "editor")
    assert whats_new.announce(db, version=newest.version, now=NOW) == 2
    db.commit()
    row = db.query(Notification).filter_by(kind="whats_new").first()
    assert row.release_version == newest.version
    seen = notifications.describe(db, row)
    assert seen["sentence"] == f"Version {newest.version} is available. {newest.summary}"
    assert seen["link"] == f"/whats-new#{newest.anchor}" and seen["link_label"] == "What's new"


def test_an_older_notification_takes_the_release_of_its_day(db):
    releases = whats_new.load()[0]
    older = releases[1]
    person = _user(db, "pat@example.test")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None,
                              now=datetime.combine(older.date, datetime.min.time()), defer_email=True)
    db.commit()
    assert made[0].release_version is None
    seen = notifications.describe(db, made[0])
    expected = next(r for r in releases if r.date <= older.date)
    assert seen["sentence"].startswith(f"Version {expected.version} is available.")


def test_an_unknown_release_keeps_the_plain_sentence(db):
    person = _user(db, "pat@example.test")
    made = notifications.emit(db, [person.id], "whats_new", "released", None, None, now=NOW, defer_email=True,
                              release_version="9.9.9")
    db.commit()
    seen = notifications.describe(db, made[0])
    assert seen["sentence"] == "A new version is available. See what is new." and seen["link"] == "/whats-new"
