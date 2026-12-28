"""Sign-in and session fixes after 3.1.0: #340 (the current-password checks count failures), #341 (signing out ends
that session, and sessions have an absolute age), #329 (emailed links use the stored register address) and #330
(invitations). The camera header (#367) is tested in tests/test_stocktake_pages.py."""
from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app import security
from app.models import EndedSession, User, UserInvitation, utcnow
from app.security import LoginThrottle
from app.platform.services import site
from tests.test_auth_dashboard import csrf_from
from tests.test_invitations_foundation import _person, _sent_link, mail_on, fake_smtp  # noqa: F401
from tests.test_password_reset_foundation import _enrol, _user

PW = "a long enough passphrase 1"
NEW_PW = "another long passphrase 22"


def _sign_in(app, email, password=PW) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    page = client.get("/login").text
    response = client.post("/login", data={"csrf_token": csrf_from(page, "/login"), "email": email, "password": password})
    assert response.status_code == 303 and response.headers["location"] == "/"
    return client


def _change_password(client, current, new=NEW_PW):
    token = csrf_from(client.get("/account").text, "/account/password")
    return client.post("/account/password", data={"csrf_token": token, "current_password": current,
                                                  "new_password": new, "confirm_password": new})


# ------------------------------------------------------------------------------------------- #340
def test_wrong_current_passwords_lock_the_account(app, db):
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    for _ in range(security.LOCKOUT_THRESHOLD):
        assert "current password is incorrect" in _change_password(client, "wrong password 123").text
    db.expire_all()
    assert db.get(User, user.id).locked_until is not None
    # Locked: even the right current password is refused now, and nothing changes.
    assert "Too many wrong passwords" in _change_password(client, PW).text
    db.expire_all()
    assert security.verify_password(PW, db.get(User, user.id).password_hash)
    # and signing in is refused until the lock ends
    other = TestClient(app, follow_redirects=False)
    login = other.get("/login").text
    refused = other.post("/login", data={"csrf_token": csrf_from(login, "/login"), "email": user.email, "password": PW})
    assert refused.status_code == 200


def test_wrong_current_passwords_count_towards_the_network_throttle(app, db):
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    app.state.login_throttle = LoginThrottle(max_failures=2)
    _change_password(client, "wrong one 1234")
    _change_password(client, "wrong two 1234")
    assert "Too many wrong passwords" in _change_password(client, PW).text
    db.expire_all()
    assert security.verify_password(PW, db.get(User, user.id).password_hash)


def test_a_right_current_password_still_changes_it(app, db):
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    assert _change_password(client, PW).status_code == 303
    db.expire_all()
    assert security.verify_password(NEW_PW, db.get(User, user.id).password_hash)


def test_removing_the_authenticator_app_counts_wrong_passwords(app, db):
    user = _user(db, "own@example.test", password=PW)
    _enrol(app, db, user)
    client = TestClient(app, follow_redirects=False)
    client.post(f"/test/sign-in/{user.id}")
    app.state.login_throttle = LoginThrottle(max_failures=2)
    for _ in range(2):
        token = csrf_from(client.get("/account/mfa").text, "/account/mfa/remove")
        page = client.post("/account/mfa/remove", data={"csrf_token": token, "password": "wrong 12345678",
                                                        "code": "000000"}).text
        assert "Your password is not right." in page
    token = csrf_from(client.get("/account/mfa").text, "/account/mfa/remove")
    page = client.post("/account/mfa/remove", data={"csrf_token": token, "password": PW, "code": "000000"}).text
    assert "Too many wrong passwords" in page


# ------------------------------------------------------------------------------------------- #341
def test_signing_out_ends_a_copied_cookie(app, db):
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    cookie = client.cookies.get("assizio_session")
    token = csrf_from(client.get("/account").text, "/logout")
    assert client.post("/logout", data={"csrf_token": token}).status_code == 303
    assert db.query(EndedSession).count() == 1
    copy = TestClient(app, follow_redirects=False)
    copy.cookies.set("assizio_session", cookie)
    response = copy.get("/account")
    assert response.status_code == 303 and "/login" in response.headers["location"]


def test_signing_out_leaves_the_other_devices_alone(app, db):
    user = _user(db, "own@example.test", password=PW)
    first, second = _sign_in(app, user.email), _sign_in(app, user.email)
    first.post("/logout", data={"csrf_token": csrf_from(first.get("/account").text, "/logout")})
    assert second.get("/account").status_code == 200


def test_old_ended_rows_are_pruned_at_sign_out(app, db):
    db.add(EndedSession(sid="old", expires_at=utcnow() - timedelta(minutes=1)))
    db.commit()
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    client.post("/logout", data={"csrf_token": csrf_from(client.get("/account").text, "/logout")})
    assert db.query(EndedSession).filter_by(sid="old").count() == 0


def test_a_session_has_an_absolute_age(app, db, monkeypatch):
    user = _user(db, "own@example.test", password=PW)
    client = _sign_in(app, user.email)
    assert client.get("/account").status_code == 200
    real = time.time
    monkeypatch.setattr(security.time, "time", lambda: real() + security.SESSION_ABSOLUTE_SECONDS + 60)
    assert client.get("/account").status_code == 303


def test_a_cookie_without_an_id_keeps_working_and_gets_a_start_time(db):
    """Sessions from before this change carry neither an id nor a start time: they carry on, and now age out."""
    request = SimpleNamespace(session={})
    assert security.session_expired(db, request) is False
    assert isinstance(request.session[security.STARTED_KEY], int)
    request.session[security.STARTED_KEY] = int(time.time()) - security.SESSION_ABSOLUTE_SECONDS - 5
    assert security.session_expired(db, request) is True


def test_double_logout_with_same_sid_does_not_raise_integrity_error(app, db):
    """#475(3): concurrent or double-clicked /logout with the same sid uses ON CONFLICT DO NOTHING."""
    import threading

    req_session = {security.SID_KEY: "double-click-sid-123"}
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def sign_out() -> None:
        try:
            with app.state.session_factory() as session:
                barrier.wait(timeout=10)
                security.end_session(session, SimpleNamespace(session=dict(req_session)))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=sign_out) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    assert db.query(EndedSession).filter_by(sid="double-click-sid-123").count() == 1



# ------------------------------------------------------------------------------------------- #329
def test_mention_emails_link_only_to_the_stored_address(app, db, monkeypatch):
    """Since 3.7.0 (#489) a job sends the emails of mentions and replies after the request's commit. Its mailer is
    given the stored register address and nothing a request said about itself."""
    from app.collaboration.services import notification_mail
    from app.models import Job
    from app.platform.services import job_handlers

    seen = []
    monkeypatch.setattr(notification_mail, "mailer", lambda *a, **k: seen.append(a[3]) or None)
    send = job_handlers.HANDLERS["notifications.emails"]
    assert send(app, Job(kind="notifications.emails", payload={"ids": []})).ok
    assert seen == [""]  # no address stored: no link
    assert site.save_register_address(db, "https://assets.example.org", False, "test") == []
    db.commit()
    assert send(app, Job(kind="notifications.emails", payload={"ids": []})).ok
    assert seen[-1] == "https://assets.example.org"


def test_notification_emails_carry_no_link_without_an_address(app, db, mail_on, make_asset):
    from app.models import Notification
    from app.platform.services import branding
    from app.collaboration.services import notification_mail

    # mail_on stores an address; the mailer itself must not invent one when it is given none.
    user = db.query(User).filter_by(email="admin@example.test").one()
    row = Notification(user_id=user.id, kind="mention", event="mentioned", asset_id=make_asset(name="Laptop").id)
    db.add(row)
    db.flush()
    send = notification_mail.mailer(db, app.state.settings.encryption_key, branding.load(db, app.state.settings), "")
    send(user, row)
    messages = [c[1] for c in mail_on["smtp"].calls if c[0] == "send"]
    text = messages[-1].get_body(preferencelist=("plain",)).get_content()
    assert "Open it:" not in text


# ------------------------------------------------------------------------------------------- #330
def test_invitation_link_uses_the_stored_address_not_the_host(app, db, admin_client, mail_on):
    user = _person(db)
    response = admin_client.post(f"/admin/users/{user.id}/invite", data={"csrf_token": admin_client.csrf_token},
                                 headers={"Host": "evil.example"})
    assert response.status_code == 303
    assert _sent_link(mail_on).startswith("https://assets.example.org/invite/")


def test_invitation_without_an_address_sends_nothing(app, db, admin_client, mail_on):
    from app.platform.services import app_settings

    app_settings.set(db, site.REGISTER_ADDRESS_KEY, "", "test", "cleared")
    db.commit()
    user = _person(db)
    admin_client.post(f"/admin/users/{user.id}/invite", data={"csrf_token": admin_client.csrf_token})
    assert db.query(UserInvitation).filter_by(user_id=user.id).count() == 0
    assert "address is not set" in admin_client.get(f"/admin/users/{user.id}/edit").text


def test_only_an_owner_sends_an_owner_an_invitation(app, db, mail_on):
    owner = _person(db, email="owner@example.test", role="admin", is_owner=True)
    other_admin = _person(db, email="second@example.test", role="admin")
    client = TestClient(app, follow_redirects=False)
    token = client.post(f"/test/sign-in/{other_admin.id}").json()["csrf"]
    assert client.post(f"/admin/users/{owner.id}/invite", data={"csrf_token": token}).status_code == 403
    assert db.query(UserInvitation).filter_by(user_id=owner.id).count() == 0
