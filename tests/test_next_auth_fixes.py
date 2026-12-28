"""Sign-in, SSO, invitation, admin-user and audit fixes from the 3.3.0 "Next" list (#377, #378, #380 to #383)."""
from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import security
from app.models import AuditEvent, SignInAccount, User, UserInvitation, utcnow
from app.platform.services import audit, invitations, sso
from app.register.services import tags as tag_service
from tests.test_local_mfa_pages import _enrol, _password_sign_in, _user
from tests.test_sso_pages import (ADMIN_EMAIL, configure, form_for, hidden_fields, link_microsoft,
                                  re_sign_in)

PASSWORD = "a long enough passphrase 9"


def _microsoft_only(app, db):
    admin = db.query(User).filter_by(email=ADMIN_EMAIL).one()
    admin.is_break_glass = True
    db.commit()
    return configure(app, db, password_sign_in=None)


# ------------------------------------------------------------------ #377 safe_next
@pytest.mark.parametrize("bad", ["/\t/evil.example", "/\n/evil.example", "/\r/evil.example", "/\x7f/x",
                                 "/a\\b", "//evil.example", "/\\evil.example"])
def test_safe_next_refuses_control_characters(bad):
    assert sso.safe_next(bad) == "/"


@pytest.mark.parametrize("raw", ["/%09/evil.example", "/%0a/evil.example", "/%0d/evil.example"])
def test_a_login_link_with_an_encoded_control_character_does_not_reach_the_enrolment_link(app, db, raw):
    from app.platform.routes.auth import safe_next
    from urllib.parse import unquote

    assert safe_next(unquote(raw)) == "/"
    assert safe_next("/assets?q=1") == "/assets?q=1"


# ------------------------------------------------------------------ #378 people without register access
def test_admin_user_routes_refuse_a_person_without_a_sign_in_account(app, db, admin_client):
    person = User(email="nobody@example.test", display_name="No Body", sign_in=False)
    db.add(person)
    db.commit()
    assert person.account is None
    token = {"csrf_token": admin_client.csrf_token}
    for path, data in [("edit", {"display_name": "X", "role": "viewer"}),
                       ("password", {"new_password": PASSWORD, "confirm_password": PASSWORD}),
                       ("unlock", {}), ("deactivate", {}), ("limits", {}), ("owner", {"owner": "1"}), ("invite", {})]:
        r = admin_client.post(f"/admin/users/{person.id}/{path}", data={**token, **data})
        assert r.status_code == 404, (path, r.status_code)
    assert admin_client.get(f"/admin/users/{person.id}/edit").status_code == 404


# ------------------------------------------------------------------ #380 audit summary length
def test_audit_record_truncates_long_text(db):
    event = audit.record(db, "x" * 400, "update", "tag", None, "y" * 900)
    db.commit()
    assert len(event.summary) == 500 and len(event.actor) == 254


# ------------------------------------------------------------------ #381 last sign-in and MFA
def test_a_refused_password_sign_in_does_not_record_a_last_sign_in(app, db):
    user = _user(db, password=PASSWORD)
    assert _microsoft_only(app, db) == []  # Microsoft only: the password is refused
    c = TestClient(app, follow_redirects=False)
    r = _password_sign_in(c, user.email, PASSWORD)
    assert r.status_code == 200  # the form again
    db.expire_all()
    assert db.get(User, user.id).last_sign_in_at is None


def test_a_complete_password_sign_in_records_a_last_sign_in(app, db):
    user = _user(db, password=PASSWORD)
    c = TestClient(app, follow_redirects=False)
    assert _password_sign_in(c, user.email, PASSWORD).status_code == 303
    db.expire_all()
    assert db.get(User, user.id).last_sign_in_at is not None


def test_an_unfinished_code_step_does_not_record_a_last_sign_in(app, db):
    user = _user(db, password=PASSWORD)
    _enrol(app, db, user)
    c = TestClient(app, follow_redirects=False)
    r = _password_sign_in(c, user.email, PASSWORD)
    assert r.headers["location"] == "/login/code"
    db.expire_all()
    assert db.get(User, user.id).last_sign_in_at is None


def test_unlinking_microsoft_keeps_a_session_that_passed_the_code_step(app, db):
    configure(app, db)
    admin = link_microsoft(db)
    _enrol(app, db, admin)
    c = TestClient(app, follow_redirects=False)
    re_sign_in(c, db)  # a password session with the authenticator mark
    page = c.get("/account")
    r = c.post("/account/entra/unlink", data=hidden_fields(form_for(page.text, "/account/entra/unlink")))
    assert r.headers["location"] == "/account"
    after = c.get("/account")
    assert after.status_code == 200 and "Your Microsoft account is disconnected." in after.text


def test_unlinking_from_a_microsoft_session_explains_the_sign_out(app, db):
    configure(app, db)
    admin = link_microsoft(db)
    _enrol(app, db, admin)
    c = TestClient(app, follow_redirects=False)
    token = c.post(f"/test/sign-in/{admin.id}?via=entra&mfa=false").json()["csrf"]
    r = c.post("/account/entra/unlink", data={"csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    page = c.get("/login")
    assert "Your Microsoft account is disconnected." in page.text and "authenticator" in page.text


# ------------------------------------------------------------------ #382 support sign-in hands the connection back
def test_support_sign_in_ends_the_read_transaction_before_hashing(app, db):
    from dataclasses import replace
    from app.platform.services import support_access as sa
    from tests.test_support_access import PASSWORD as SUPPORT_PASSWORD, _code, _operator

    app.state.settings = replace(app.state.settings, support_access=True)
    op, secret = _operator(db, app)
    seen = []
    real = security.verify_password

    def spy(password, hashed):
        seen.append(db.in_transaction())
        return real(password, hashed)

    with patch.object(security, "verify_password", spy):
        got = sa.authenticate(db, app.state.settings, op.email, SUPPORT_PASSWORD, _code(secret))
    assert got is not None and seen == [False]


# ------------------------------------------------------------------ #383 invitations
def _invite(db, **kw):
    user = User(email="new@example.test", display_name="New", role="viewer", is_active=True, **kw)
    db.add(user)
    db.flush()
    token = "T" * 43
    db.add(UserInvitation(user_id=user.id, token_sha256=invitations.token_hash(token),
                          expires_at=utcnow() + timedelta(hours=1), created_by="t@x"))
    db.commit()
    return user, token


def test_accept_refuses_a_link_cancelled_after_it_was_found(db):
    user, token = _invite(db)
    real = invitations.find

    def find_then_cancel(*a, **k):
        found = real(*a, **k)
        db.query(UserInvitation).update({UserInvitation.cancelled_at: utcnow()})  # an admin cancels meanwhile
        return found

    with patch.object(invitations, "find", find_then_cancel):
        with pytest.raises(invitations.InvitationError):
            invitations.accept(db, token, PASSWORD, PASSWORD, 12)
    db.rollback()
    assert db.get(User, user.id).password_hash is None


def test_accept_refuses_a_link_that_expired_after_it_was_found(db):
    user, token = _invite(db)
    later = utcnow() + timedelta(hours=2)
    with patch.object(invitations, "find", lambda *a, **k: (db.query(UserInvitation).one(), user)):
        with pytest.raises(invitations.InvitationError):
            invitations.accept(db, token, PASSWORD, PASSWORD, 12, now=later)


def test_the_link_is_dead_once_password_sign_in_is_switched_off(app, db):
    user, token = _invite(db)
    assert invitations.find(db, token, policy=sso.current_policy(app)) is not None
    assert _microsoft_only(app, db) == []
    policy = sso.current_policy(app)
    assert invitations.find(db, token, policy=policy) is None
    with pytest.raises(invitations.InvitationError):
        invitations.accept(db, token, PASSWORD, PASSWORD, 12, policy=policy)
    c = TestClient(app, follow_redirects=False)
    assert c.get(f"/invite/{token}").status_code == 404


def test_the_link_of_a_person_without_an_account_is_refused(db):
    person = User(email="una@example.test", display_name="Una", sign_in=False)
    db.add(person)
    db.flush()
    token = "U" * 43
    db.add(UserInvitation(user_id=person.id, token_sha256=invitations.token_hash(token),
                          expires_at=utcnow() + timedelta(hours=1), created_by="t@x"))
    db.commit()
    assert invitations.find(db, token) is None
