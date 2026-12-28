"""API token expiry and service accounts (3.13.0, #540 "API token expiry and non-person service accounts for
integrations"; docs/WRITE-TOKENS-SPEC.md "Expiry and service accounts"): the 365 day cap and 90 day default, the
refusals of an expired token and of a disabled service account, a service account's own role, rotation, the audit
rows, the admin-only pages, the expiry warning and migration 0066.

Core's tests. Those that need ee/ are in ee/tests/test_token_expiry_service_accounts.py.
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

import pytest
from lxml.html import document_fromstring
from sqlalchemy import text

from app.models import ApiToken, AuditEvent, Notification, User, expiry_from, issue_token, utcnow
from app.platform.services import api_tokens
from tests.html_query import one, text as html_text  # noqa: F401


LOGGER = "assizio.security"


ASSET = {"name": "SA laptop", "category": "hardware", "classification": "Internal", "serial_number": "SN-SA-1"}


@pytest.fixture(autouse=True)
def _capture(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _post_token(admin_client, **fields):
    data = {"csrf_token": admin_client.csrf_token, "name": "Feed", "scope_read": "on", **fields}
    return admin_client.post("/admin/tokens/new", data=data)


def _events(caplog, event="bearer_refused"):
    return [r for r in caplog.records if r.name == LOGGER and r.event == event]


def _audit(db, action, entity_type="api_token"):
    db.rollback()
    return db.query(AuditEvent).filter_by(action=action, entity_type=entity_type).order_by(AuditEvent.id).all()


# ------------------------------------------------------------------ lifetime
def test_a_new_token_lasts_90_days_by_default(admin_client, db):
    before = utcnow()
    r = _post_token(admin_client)
    assert r.status_code == 303 and r.headers["location"] == "/admin/tokens"
    row = db.query(ApiToken).filter_by(name="Feed").one()
    assert timedelta(days=89, hours=23) < row.expires_at - before < timedelta(days=90, minutes=5)


@pytest.mark.parametrize("days", [30, 180, 365])
def test_the_creator_may_choose_a_lifetime_up_to_365_days(admin_client, db, days):
    r = _post_token(admin_client, lifetime=str(days))
    assert r.status_code == 303 and r.headers["location"] == "/admin/tokens"
    row = db.query(ApiToken).filter_by(name="Feed").one()
    assert abs((row.expires_at - utcnow()) - timedelta(days=days)) < timedelta(minutes=5)


@pytest.mark.parametrize("days", ["366", "400", "0", "-5", "abc", "99999999999"])
def test_a_forged_lifetime_over_the_cap_is_refused(admin_client, db, days):
    r = _post_token(admin_client, lifetime=days)
    assert r.status_code == 200
    doc = document_fromstring(r.text)
    error = one([node for node in doc.xpath("//*[@class]") if "errors" in node.classes], "token error")
    if days == "abc":
        assert html_text(error) == "Choose how long the token lasts."
    elif int(days) < 1:
        assert html_text(error) == "A token must last at least one day."
    else:
        assert html_text(error) == "A token can last at most 365 days."
    assert db.query(ApiToken).count() == 0


def test_the_form_offers_only_choices_within_the_cap(admin_client):
    page = admin_client.get("/admin/tokens").text
    form = one(document_fromstring(page).xpath("//form[@action='/admin/tokens/new']"), "new token form")
    lifetime = one(form.xpath(".//select[@name='lifetime']"), "token lifetime")
    label = one(form.xpath(".//label[@for=$id]", id=lifetime.get("id")), "lifetime label")
    assert html_text(label) == "Lasts for"
    options = lifetime.xpath(".//option")
    assert [option.get("value") for option in options] == ["30", "90", "180", "365"]
    assert [html_text(option) for option in options] == ["30 days", "90 days (standard)", "180 days", "365 days"]


def test_an_expiry_date_is_capped_at_365_days(admin_client, db):
    today = utcnow().date()
    r = _post_token(admin_client, expires_on=(today + timedelta(days=400)).isoformat())
    assert "at most 365 days" in r.text and db.query(ApiToken).count() == 0
    assert "must be in the future" in _post_token(admin_client, expires_on=(today - timedelta(days=1)).isoformat()).text
    assert "year-month-day" in _post_token(admin_client, expires_on="next week").text
    ok = _post_token(admin_client, expires_on=(today + timedelta(days=20)).isoformat(), lifetime="365")
    assert ok.status_code == 303 and ok.headers["location"] == "/admin/tokens"
    shown = admin_client.get("/admin/tokens")
    assert shown.status_code == 200 and "Token created" in shown.text
    row = db.query(ApiToken).one()
    assert row.expires_at.date() == today + timedelta(days=20)  # the date wins over the choice


def test_expiry_from_edges():
    now = utcnow()
    assert expiry_from(None, None, now) == now + timedelta(days=90)
    assert expiry_from(365, None, now) == now + timedelta(days=365)
    with pytest.raises(ValueError):
        expiry_from(366, None, now)
    with pytest.raises(ValueError):
        expiry_from(0, None, now)


def test_no_token_can_be_stored_without_an_expiry(db):
    with pytest.raises(Exception):
        db.execute(text("INSERT INTO api_tokens (name, token_sha256, created_by, created_at, is_active) "
                        "VALUES ('x', :h, :c, now(), true)"), {"h": "b" * 64, "c": _admin(db).id})
        db.commit()
    db.rollback()


# ------------------------------------------------------------------ an expired token
def test_an_expired_token_is_refused_with_the_event(client, db, caplog):
    row, secret = issue_token(db, "Old", _admin(db), ("read", "assets:create"))
    row.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 401
    assert client.post("/api/v1/assets", json=ASSET, headers=_bearer(secret)).status_code == 401
    lines = _events(caplog)
    assert [line.reason for line in lines] == ["expired", "expired"] and lines[0].family == "api"
    (refused,) = _audit(db, "bearer_refused")  # one audit row per quarter of an hour
    assert refused.entity_id == row.id and "expired" in refused.summary
    assert secret not in refused.summary


def test_the_end_of_a_token_is_audited_once(client, db):
    row, secret = issue_token(db, "Old", _admin(db))
    row.expires_at = utcnow() - timedelta(days=1)
    db.commit()
    for _ in range(3):
        client.get("/api/v1/assets", headers=_bearer(secret))
    (event,) = _audit(db, "expire")
    assert event.entity_id == row.id and event.actor == "system" and "Old" in event.summary
    api_tokens.sweep(db)
    db.commit()
    assert len(_audit(db, "expire")) == 1


def test_a_token_still_working_the_second_before_it_ends_and_refused_after(client, db):
    row, secret = issue_token(db, "Edge", _admin(db))
    row.expires_at = utcnow() + timedelta(seconds=30)
    db.commit()
    assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 200
    row.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert client.get("/api/v1/assets", headers=_bearer(secret)).status_code == 401


def test_the_sweep_audits_tokens_nobody_presented(db):
    row, _ = issue_token(db, "Idle", _admin(db))
    live, _ = issue_token(db, "Live", _admin(db))
    row.expires_at = utcnow() - timedelta(hours=1)
    db.commit()
    assert api_tokens.sweep(db) == 1
    db.commit()
    assert [e.entity_id for e in _audit(db, "expire")] == [row.id] and live.expiry_recorded_at is None


def test_a_person_token_still_needs_its_creator_to_be_an_editor(client, db):
    secret = issue_token(db, "Person", _admin(db), ("read", "assets:create"))[1]
    db.commit()
    admin = _admin(db)
    admin.is_owner = False
    admin.role = "viewer"
    db.commit()
    r = client.post("/api/v1/assets", json=ASSET, headers=_bearer(secret))
    assert r.status_code == 403 and "can no longer make changes" in r.json()["detail"]


def test_a_person_token_dies_with_its_creator(db):
    person = User(email="gone@example.test", display_name="Gone", role="editor", is_active=True)
    db.add(person)
    db.commit()
    issue_token(db, "Theirs", person)
    db.commit()
    db.delete(person)
    db.commit()
    assert db.query(ApiToken).filter_by(name="Theirs").count() == 0


# ------------------------------------------------------------------ rotation
def test_rotate_replaces_a_token_and_revokes_the_old_one(admin_client, db):
    old, old_secret = issue_token(db, "Nightly", _admin(db), ("read", "assets:update"), 180)
    db.commit()
    r = admin_client.post(f"/admin/tokens/{old.id}/rotate", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303 and r.headers["location"] == "/admin/tokens"  # #1009: shown once, after a redirect
    r = admin_client.get("/admin/tokens")
    assert "Token rotated" in r.text
    new_secret = re.search(r"asz_[A-Za-z0-9_\-]+", r.text).group(0)
    assert r.text.count(new_secret) == 1 and new_secret != old_secret
    db.expire_all()
    new = db.query(ApiToken).filter(ApiToken.id != old.id).one()
    assert (new.name, new.scopes, new.created_by, new.service_account_id) == ("Nightly", ["read", "assets:update"],
                                                                              _admin(db).id, None)
    assert old.is_active is False and new.is_active is True and new.token_sha256 != old.token_sha256
    assert abs((new.expires_at - utcnow()) - timedelta(days=180)) < timedelta(minutes=5)
    (event,) = _audit(db, "rotate")
    assert event.entity_id == new.id and str(old.id) in event.summary and new_secret not in event.summary
    from app.models import user_for_token

    assert user_for_token(db, old_secret) is None and user_for_token(db, new_secret) is not None
    assert admin_client.get("/admin/tokens").text.count(new_secret) == 0


def test_rotate_refuses_a_revoked_token_and_an_unknown_one(admin_client, db):
    old, _ = issue_token(db, "Dead", _admin(db))
    old.is_active = False
    db.commit()
    r = admin_client.post(f"/admin/tokens/{old.id}/rotate", data={"csrf_token": admin_client.csrf_token})
    assert r.status_code == 303 and db.query(ApiToken).count() == 1
    assert admin_client.post("/admin/tokens/999999/rotate", data={"csrf_token": admin_client.csrf_token}
                             ).status_code == 404


def test_an_expired_token_can_still_be_rotated(admin_client, db):
    old, _ = issue_token(db, "Lapsed", _admin(db))
    old.expires_at = utcnow() - timedelta(days=3)
    db.commit()
    assert admin_client.post(f"/admin/tokens/{old.id}/rotate", data={"csrf_token": admin_client.csrf_token}
                             ).status_code == 303
    db.expire_all()
    assert db.query(ApiToken).filter_by(is_active=True).one().expires_at > utcnow()


# ------------------------------------------------------------------ the warning
def _admin_notifications(db):
    db.rollback()
    return db.query(Notification).filter_by(kind="token_expiry").order_by(Notification.id).all()


def test_the_admins_are_told_once_per_threshold(db):
    token, _ = issue_token(db, "Warned", _admin(db))
    token.expires_at = utcnow() + timedelta(days=10)
    far, _ = issue_token(db, "Far away", _admin(db), ("read",), 365)
    db.commit()
    assert api_tokens.run_daily(db) == (0, 1)
    db.commit()
    first = _admin_notifications(db)
    assert len(first) == 1 and first[0].user_id == _admin(db).id and first[0].event == "expiring"
    assert api_tokens.run_daily(db) == (0, 0)  # the same day, and the next, add nothing
    db.commit()
    token.expires_at = utcnow() + timedelta(days=2)  # inside the second threshold: one more
    db.commit()
    assert api_tokens.run_daily(db)[1] == 1
    assert api_tokens.run_daily(db)[1] == 0
    db.commit()
    assert len(_admin_notifications(db)) == 2 and far.warned_days is None
    assert len(_audit(db, "expiry_warning")) == 2


def test_only_admins_are_warned_and_a_revoked_or_expired_token_is_not(db):
    viewer = User(email="v@example.test", display_name="V", role="viewer", is_active=True)
    db.add(viewer)
    revoked, _ = issue_token(db, "Revoked", _admin(db))
    revoked.expires_at = utcnow() + timedelta(days=5)
    revoked.is_active = False
    expired, _ = issue_token(db, "Expired", _admin(db))
    expired.expires_at = utcnow() - timedelta(days=1)
    soon, _ = issue_token(db, "Soon", _admin(db))
    soon.expires_at = utcnow() + timedelta(days=5)
    db.commit()
    assert api_tokens.run_daily(db) == (1, 1)
    db.commit()
    assert [n.user_id for n in _admin_notifications(db)] == [_admin(db).id]


def test_a_rotated_token_is_warned_about_afresh(admin_client, db):
    old, _ = issue_token(db, "Cycle", _admin(db))
    old.expires_at = utcnow() + timedelta(days=5)
    db.commit()
    api_tokens.run_daily(db)
    db.commit()
    admin_client.post(f"/admin/tokens/{old.id}/rotate", data={"csrf_token": admin_client.csrf_token})
    assert api_tokens.run_daily(db)[1] == 0  # the new token has 90 days; the old one is revoked
    db.commit()
    assert len(_admin_notifications(db)) == 1


def test_the_warning_reads_well_in_the_notification_centre(admin_client, db):
    token, _ = issue_token(db, "Warned", _admin(db))
    token.expires_at = utcnow() + timedelta(days=3)
    db.commit()
    api_tokens.run_daily(db)
    db.commit()
    page = admin_client.get("/notifications").text
    doc = document_fromstring(page)
    warning = "An API token expires within 14 days"
    messages = [node for node in doc.xpath("//ol/li//*[@class]") if "notif-row__text" in node.classes]
    message = one([node for node in messages if warning in html_text(node)], "token expiry notification")
    row = one(message.xpath("ancestor::li[1]"), "notification row")
    link = one(row.xpath(".//a[@href='/admin/tokens']"), "token expiry link")
    assert html_text(link) == "API tokens"


def test_the_daily_housekeeping_runs_the_expiry_check(app, db, capsys):
    from app import cli

    token, _ = issue_token(db, "Daily", _admin(db))
    token.expires_at = utcnow() + timedelta(days=4)
    gone, _ = issue_token(db, "Lapsed", _admin(db))
    gone.expires_at = utcnow() - timedelta(days=1)
    db.commit()
    assert cli.run_notifications_housekeeping(app) == 0
    assert "1 API token expiries noted, 1 expiry warnings sent" in capsys.readouterr().out
    assert len(_audit(db, "expire")) == 1 and len(_admin_notifications(db)) == 1


def test_rotating_someone_elses_token_keeps_its_owner(admin_client, db):
    other = User(email="owner@example.test", display_name="Owner", role="editor", is_active=True)
    db.add(other)
    db.commit()
    old, _ = issue_token(db, "Theirs", other, ("read",))
    db.commit()
    assert admin_client.post(f"/admin/tokens/{old.id}/rotate", data={"csrf_token": admin_client.csrf_token}
                             ).status_code == 303
    db.expire_all()
    assert db.query(ApiToken).filter(ApiToken.id != old.id).one().created_by == other.id
