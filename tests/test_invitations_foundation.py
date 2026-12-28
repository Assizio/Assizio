"""Invitation emails (2.16.0): app/platform/services/invitations.py, app/platform/routes/invitations.py, the invitation email and the
New user choice (docs/INVITATIONS-SPEC.md; FINAL)."""
from __future__ import annotations

import hashlib
import re
from datetime import timedelta

import pytest

from app.models import AuditEvent, EmailLog, User, UserInvitation, utcnow
from app.platform.services import invitations, mail, site, sso
from tests.test_auth_dashboard import csrf_from
from tests.test_mail_foundation import FakeSMTP, fake_smtp, saved, smtp_form  # noqa: F401

BASE = "https://assets.example.org/"
PASSWORD = "a long enough passphrase 9"


@pytest.fixture
def mail_on(db, settings, fake_smtp):  # noqa: F811
    saved(db, settings, smtp_form())
    assert site.save_register_address(db, "https://assets.example.org", False, "test") == []  # #330
    db.commit()
    return fake_smtp


@pytest.fixture
def admin(db):
    return db.query(User).filter_by(email="admin@example.test").one()


def _person(db, email="new@example.test", **kw):
    fields = {"display_name": "New Person", "role": "viewer", "is_active": True, **kw}
    user = User(email=email, **fields)
    db.add(user)
    db.commit()
    return user


def _sent_link(fake) -> str:
    message = [c for c in fake["smtp"].calls if c[0] == "send"][-1][1]
    text = message.get_body(preferencelist=("plain",)).get_content()
    return re.search(r"https://assets\.example\.org/invite/[A-Za-z0-9_-]+", text).group(0)


def _send(db, app, user, admin, base=BASE):
    from app.platform.services import branding
    result = invitations.send(db, app, user, base, admin, branding.load(db, app.state.settings))
    db.commit()
    return result


# ------------------------------------------------------------------ sending
def test_send_stores_only_the_hash_and_emails_the_link(app, db, admin, mail_on):
    user = _person(db)
    result = _send(db, app, user, admin)
    assert result.ok and "Invitation sent to new@example.test" in result.message
    link = _sent_link(mail_on)
    token = link.rsplit("/", 1)[1]
    row = db.query(UserInvitation).one()
    assert row.token_sha256 == hashlib.sha256(token.encode()).hexdigest() and token not in row.token_sha256
    assert row.expires_at - row.created_at == timedelta(hours=invitations.VALID_HOURS)
    log = db.query(EmailLog).one()
    assert log.template_key == "invitation" and log.status == "sent" and token not in (log.subject + (log.error or ""))
    audit_text = " ".join(f"{e.summary} {e.changes}" for e in db.query(AuditEvent).all())
    assert token not in audit_text and "Sent an invitation to new@example.test" in audit_text


@pytest.mark.parametrize("change,message", [
    ({"is_active": False}, "Only an active account"),
    ({"password_hash": "x"}, "already has a password"),
])
def test_who_cannot_be_invited(app, db, admin, mail_on, change, message):
    user = _person(db, **change)
    result = _send(db, app, user, admin)
    assert not result.ok and message in result.message and db.query(UserInvitation).count() == 0


def test_no_invitation_without_email_sending(app, db, admin):
    result = _send(db, app, _person(db), admin)
    assert not result.ok and "Email sending is not set up" in result.message


def test_no_invitation_when_password_sign_in_is_off(app, db, admin, mail_on, monkeypatch):
    monkeypatch.setattr(sso, "password_allowed", lambda policy, user: False)
    result = _send(db, app, _person(db), admin)
    assert not result.ok and "signs in with Microsoft" in result.message


def test_links_must_be_https_when_cookies_are_secure(app, db, admin, mail_on):
    import dataclasses
    plain = app.state.settings
    app.state.settings = dataclasses.replace(plain, session_https_only=True)
    try:
        result = _send(db, app, _person(db), admin, base="http://assets.example.org/")
    finally:
        app.state.settings = plain
    assert not result.ok and "must use https" in result.message


def test_a_new_invitation_cancels_the_old_one(app, db, admin, mail_on):
    user = _person(db)
    _send(db, app, user, admin)
    first = _sent_link(mail_on).rsplit("/", 1)[1]
    _send(db, app, user, admin)
    second = _sent_link(mail_on).rsplit("/", 1)[1]
    assert invitations.find(db, first) is None and invitations.find(db, second) is not None


def test_a_failed_send_leaves_no_usable_link(app, db, admin, mail_on):
    import smtplib
    mail_on["smtp"].fail = {"send": smtplib.SMTPRecipientsRefused({"new@example.test": (550, b"no")})}
    result = _send(db, app, _person(db), admin)
    assert not result.ok and "was not sent" in result.message
    assert db.query(UserInvitation).one().cancelled_at is not None


# ------------------------------------------------------------------ using the link
def _token(db, app, admin, mail_on, **kw):
    user = _person(db, **kw)
    _send(db, app, user, admin)
    return user, _sent_link(mail_on).rsplit("/", 1)[1]


def test_accept_sets_the_password_once(app, db, admin, mail_on):
    user, token = _token(db, app, admin, mail_on)
    invitations.accept(db, token, PASSWORD, PASSWORD, 12)
    db.commit()
    db.refresh(user)
    from app import security
    assert security.verify_password(PASSWORD, user.password_hash)
    with pytest.raises(invitations.InvitationError, match="not valid or has expired"):
        invitations.accept(db, token, PASSWORD, PASSWORD, 12)
    assert db.query(AuditEvent).filter_by(action="password_set", entity_id=user.id).count() == 1


@pytest.mark.parametrize("password,confirm,message", [("short", "short", "at least"),
                                                     (PASSWORD, PASSWORD + "x", "do not match")])
def test_accept_checks_the_password(app, db, admin, mail_on, password, confirm, message):
    user, token = _token(db, app, admin, mail_on)
    with pytest.raises(invitations.InvitationError, match=message):
        invitations.accept(db, token, password, confirm, 12)
    db.rollback()
    assert invitations.find(db, token) is not None  # still usable after a refused password


def test_expired_cancelled_and_deactivated_links_are_refused(app, db, admin, mail_on):
    user, token = _token(db, app, admin, mail_on)
    assert invitations.find(db, token, now=utcnow() + timedelta(hours=invitations.VALID_HOURS + 1)) is None
    user.is_active = False
    db.commit()
    assert invitations.find(db, token) is None
    user.is_active, user.password_hash = True, "set elsewhere"
    db.commit()
    assert invitations.find(db, token) is None  # a password set another way cancels it


@pytest.mark.parametrize("token", ["", "short", "x" * 43 + "/", "../../etc", "a" * 200])
def test_malformed_tokens_never_reach_the_database(db, token):
    assert invitations.find(db, token) is None


# ------------------------------------------------------------------ routes
def test_invite_page_is_public_and_private(app, client, db, admin, mail_on):
    _user, token = _token(db, app, admin, mail_on)
    page = client.get(f"/invite/{token}")
    assert page.status_code == 200 and "new@example.test" in page.text
    assert page.headers["referrer-policy"] == "no-referrer" and page.headers["cache-control"] == "no-store"
    bad = client.get("/invite/" + "A" * 43)
    assert bad.status_code == 404 and invitations.INVALID in bad.text and "new@example.test" not in bad.text


def test_invite_post_sets_the_password_and_sends_to_sign_in(app, client, db, admin, mail_on):
    user, token = _token(db, app, admin, mail_on)
    page = client.get(f"/invite/{token}").text
    csrf = csrf_from(page, f"/invite/{token}")
    response = client.post(f"/invite/{token}", data={"csrf_token": csrf, "password": PASSWORD,
                                                     "confirm_password": PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    db.refresh(user)
    assert user.password_hash and client.get("/").status_code == 303  # not signed in by the link
    login = client.get("/login").text
    csrf = csrf_from(login, "/login")
    signed_in = client.post("/login", data={"csrf_token": csrf, "email": user.email, "password": PASSWORD})
    assert signed_in.status_code == 303 and signed_in.headers["location"] == "/"


def test_invite_post_needs_the_csrf_token(app, client, db, admin, mail_on):
    _user, token = _token(db, app, admin, mail_on)
    client.get(f"/invite/{token}")
    response = client.post(f"/invite/{token}", data={"password": PASSWORD, "confirm_password": PASSWORD})
    assert response.status_code == 403


def test_admin_route_sends_and_others_cannot(app, admin_client, client, db, mail_on):
    user = _person(db)
    response = admin_client.post(f"/admin/users/{user.id}/invite", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303 and db.query(UserInvitation).count() == 1
    editor = _person(db, email="ed@example.test", role="editor")
    token = client.post(f"/test/sign-in/{editor.id}").json()["csrf"]
    assert client.post(f"/admin/users/{user.id}/invite", data={"csrf_token": token}).status_code == 403
    assert admin_client.post("/admin/users/99999999999/invite",
                             data={"csrf_token": admin_client.csrf_token}).status_code == 404


def test_new_user_with_an_invitation_has_no_password(app, admin_client, db, mail_on):
    response = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "fresh@example.test", "display_name": "Fresh",
        "role": "viewer", "invite": "yes"})
    assert response.status_code == 303
    user = db.query(User).filter_by(email="fresh@example.test").one()
    assert user.password_hash is None and db.query(UserInvitation).filter_by(user_id=user.id).count() == 1


def test_new_user_invitation_refused_without_email(admin_client, db):
    page = admin_client.post("/admin/users/new", data={
        "csrf_token": admin_client.csrf_token, "email": "fresh@example.test", "display_name": "Fresh",
        "role": "viewer", "invite": "yes"})
    assert page.status_code == 200 and "Email sending is not set up" in page.text
    assert db.query(User).filter_by(email="fresh@example.test").count() == 0


def test_a_used_link_stays_used_even_if_the_password_goes(app, db, admin, mail_on):
    """The used mark decides, not only the password: a link used once never works again."""
    user, token = _token(db, app, admin, mail_on)
    invitations.accept(db, token, PASSWORD, PASSWORD, 12)
    db.commit()
    user.password_hash = None  # however the password went, the old link must not come back to life
    db.commit()
    assert invitations.find(db, token) is None


def test_a_malformed_token_runs_no_query(app, db):
    from sqlalchemy import event
    seen = []
    listener = lambda *args: seen.append(args[2])  # noqa: E731
    event.listen(app.state.engine, "before_cursor_execute", listener)
    try:
        for token in ("", "../../etc", "a" * 200, "x" * 43 + "/"):
            assert invitations.find(db, token) is None
    finally:
        event.remove(app.state.engine, "before_cursor_execute", listener)
    assert seen == []


def test_access_log_masks_invitation_tokens(app):
    import logging
    from app.main import MaskInvitationLinks
    assert any(isinstance(f, MaskInvitationLinks) for f in logging.getLogger("uvicorn.access").filters)
    record = logging.LogRecord("uvicorn.access", logging.INFO, "x", 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/invite/SECRETTOKENVALUE123?x=1", "1.1", 200), None)
    MaskInvitationLinks().filter(record)
    assert "SECRETTOKENVALUE123" not in record.getMessage() and "/invite/<hidden>?x=1" in record.getMessage()
    other = logging.LogRecord("uvicorn.access", logging.INFO, "x", 1, '%s - "%s %s HTTP/%s" %d',
                              ("127.0.0.1:5000", "GET", "/assets", "1.1", 200), None)
    MaskInvitationLinks().filter(other)
    assert "/assets" in other.getMessage()
