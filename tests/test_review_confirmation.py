"""Fresh confirmation before an access review action (app/platform/services/review_auth.py): a work-account
confirmation counts once, for five minutes, for one person, session and action; a local account gives its password and,
where it has one, a code."""
import time
from http.cookies import SimpleCookie
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request, Response
from itsdangerous import TimestampSigner

from app import security
from app.models import User
from app.platform.services import local_mfa, review_auth
from tests.test_sso_foundation import ADMIN_PASSWORD, OID, TENANT, configure, fake_msal  # noqa: F401

ACTION = ["decision", "revision-1"]


@pytest.fixture
def actor(db):
    return db.query(User).filter_by(email="admin@example.test").one()


@pytest.fixture
def work(app, db, actor):
    """A signed-in work account that has just confirmed ACTION: ``request(**session changes)`` as its browser sends it."""
    assert configure(app, db) == []
    actor.entra_tenant_id, actor.entra_object_id = TENANT, OID
    db.commit()
    session = {"uid": actor.id, "via": "entra", security.SID_KEY: "session-1", review_auth.NONCE: "nonce-1"}

    def request(cookie=None, **changes):
        headers = [(b"cookie", f"{review_auth.COOKIE}={cookie}".encode())] if cookie else []
        return Request({"type": "http", "method": "POST", "path": review_auth.PATH, "headers": headers, "app": app,
                        "client": ("203.0.113.7", 1), "scheme": "https", "query_string": b"",
                        "session": {**session, **changes}})

    response = Response()
    asked = request()
    review_auth.confirm(response, asked, review_auth._binding(asked, actor, ACTION))
    cookie = SimpleCookie(response.headers["set-cookie"])[review_auth.COOKIE]
    return SimpleNamespace(request=request, cookie=cookie)


def refused(request, db, actor, target=ACTION, **form):
    with pytest.raises(HTTPException) as caught:
        review_auth.require(request, db, actor, target, form)
    return caught.value.status_code


def test_a_fresh_confirmation_counts_once(db, actor, work):
    request = work.request(work.cookie.value)
    review_auth.require(request, db, actor, ACTION, {})
    assert refused(request, db, actor) == 403  # the same cookie again, in the same session


def test_the_cookie_stays_on_the_review_pages_and_away_from_scripts(work):
    assert work.cookie["httponly"] and work.cookie["secure"]
    assert (work.cookie["path"], work.cookie["max-age"], work.cookie["samesite"]) == (review_auth.PATH, "300", "lax")


@pytest.mark.parametrize("age, accepted", [(0, True), (299, True), (302, False), (86400, False)])
def test_a_confirmation_expires_after_five_minutes(db, actor, work, monkeypatch, age, accepted):
    later = int(time.time()) + age
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: later)
    request = work.request(work.cookie.value)
    if accepted:
        review_auth.require(request, db, actor, ACTION, {})
    else:
        assert refused(request, db, actor) == 403


def test_a_confirmation_is_tied_to_its_action_person_session_and_request(db, actor, work):
    cookie = work.cookie.value
    other = User(email="second@example.test", display_name="Second", role="admin", is_active=True)
    db.add(other)
    db.flush()
    other.entra_tenant_id, other.entra_object_id = TENANT, "bbbbbbbb-1111-2222-3333-1234567890ab"
    db.commit()
    assert refused(work.request(cookie), db, actor, ["decision", "revision-2"]) == 403
    assert refused(work.request(cookie), db, other) == 403
    assert refused(work.request(cookie, **{security.SID_KEY: "session-2"}), db, actor) == 403
    assert refused(work.request(cookie, **{review_auth.NONCE: "nonce-2"}), db, actor) == 403
    assert refused(work.request(cookie[:-2] + "xx"), db, actor) == 403
    assert refused(work.request(), db, actor) == 403
    review_auth.require(work.request(cookie), db, actor, ACTION, {})


def test_a_session_the_policy_no_longer_allows_is_refused(app, db, actor, work):
    actor.entra_tenant_id = "cccccccc-1111-2222-3333-1234567890ab"  # a tenant that is not listed
    db.commit()
    assert refused(work.request(work.cookie.value), db, actor) == 403


def test_a_local_account_gives_its_password_and_its_code(db, actor, work, monkeypatch):
    local = {"via": "password", security.MFA_MARK: True}
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: False)
    review_auth.require(work.request(**local), db, actor, ACTION, {"password": ADMIN_PASSWORD})
    assert refused(work.request(work.cookie.value, **local), db, actor, password="not the password") == 403
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: True)
    monkeypatch.setattr(local_mfa, "check", lambda db, app, user, code: SimpleNamespace(ok=code == "123456"))
    assert refused(work.request(**local), db, actor, password=ADMIN_PASSWORD, code="000000") == 403
    review_auth.require(work.request(**local), db, actor, ACTION, {"password": ADMIN_PASSWORD, "code": "123456"})


def test_only_a_work_session_can_start_a_work_confirmation(db, actor, work, fake_msal):  # noqa: F811
    request = work.request()
    assert review_auth.begin(request, db, actor, ACTION, review_auth.PATH).status_code == 303
    assert request.session[review_auth.NONCE] != "nonce-1"  # so an earlier confirmation no longer counts
    for session in ({"via": "password"}, {security.SID_KEY: ""}):
        with pytest.raises(HTTPException) as caught:
            review_auth.begin(work.request(**session), db, actor, ACTION, review_auth.PATH)
        assert caught.value.status_code == 403
