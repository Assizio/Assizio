"""Fresh confirmation before an access review action (app/platform/services/review_auth.py): a work-account
confirmation counts once, for five minutes, for one person, session and action; a local account gives its password and,
where it has one, a code."""
import time
from dataclasses import replace
from http.cookies import SimpleCookie
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request, Response
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

from app import security
from app.models import User
from app.platform.services import local_mfa, review_auth, sso
from app.product import SSO_FLOW_COOKIE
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


CAMPAIGN = "/reports/certifications/42"
ITEM = CAMPAIGN + "/items/5"


@pytest.mark.parametrize("back", [
    "/", "/admin/access-reviews-extra", "/admin/access-reviews/../users", "//external.example.test",
    "/reports/certifications", "/reports/certifications/2147483648", "/reports/certifications/0",
    CAMPAIGN + "/items/٠", CAMPAIGN + "/items/0", CAMPAIGN + "/items/%2e%2e",
    CAMPAIGN + "?next=/account", ITEM + "/edit", ITEM + "#fragment", ITEM + "\\other", ITEM + "\n",
])
def test_confirmation_destination_is_allow_listed(back):
    with pytest.raises(sso.SsoError):
        sso.begin(None, "", sso.INTENT_REVIEW, back, object(), "stamp", confirmation="test")
    with pytest.raises(sso.SsoError):
        sso._complete(None, "", {"intent": sso.INTENT_REVIEW, "next": back}, {}, None)


def test_access_review_filters_and_campaign_item_return_paths():
    assert sso.review_cookie_path("/admin/access-reviews?company_id=1&kind=service&id=7") == review_auth.PATH
    assert sso.review_cookie_path(CAMPAIGN) == sso.review_cookie_path(ITEM) == CAMPAIGN


@pytest.fixture
def campaign_request(work, actor):
    def make(via="entra"):
        request = work.request()
        security.start_session(request, actor, via=via)
        security.mark_mfa(request)
        return request

    return make


def _refuse_campaign(request, db, actor, campaign=42, export="", **form):
    with pytest.raises(HTTPException) as caught:
        review_auth.require_campaign(request, db, actor, campaign, form, export=export)
    assert caught.value.status_code == 403


def test_campaign_local_password_and_mfa_open_a_fixed_window(db, actor, campaign_request, monkeypatch):
    request = campaign_request("password")
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: True)
    monkeypatch.setattr(local_mfa, "check", lambda db, app, user, code: SimpleNamespace(ok=code == "123456"))
    _refuse_campaign(request, db, actor, password="wrong", code="123456")
    _refuse_campaign(request, db, actor, password=ADMIN_PASSWORD, code="wrong")
    assert review_auth.CAMPAIGN_WINDOW not in request.session
    form = {"password": ADMIN_PASSWORD, "code": "123456"}
    start = int(time.time())
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: start)
    review_auth.require_campaign(request, db, actor, 42, form)
    assert review_auth.campaign_context(request, actor, 42)["checked"]
    assert not review_auth.campaign_context(request, actor, 43)["checked"]
    assert not review_auth.campaign_context(request, actor, 42, export="csv")["checked"]
    _refuse_campaign(request, db, actor, export="csv")
    review_auth.require_campaign(request, db, actor, 42, form, export="csv")
    _refuse_campaign(request, db, actor, export="csv")
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: start + 299)
    review_auth.require_campaign(request, db, actor, 42, {})
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: start + 301)
    _refuse_campaign(request, db, actor)


def test_campaign_window_fails_closed_on_session_company_or_policy_change(db, actor, campaign_request, monkeypatch):
    request = campaign_request("password")
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: False)
    review_auth.require_campaign(request, db, actor, 42, {"password": ADMIN_PASSWORD})
    company = actor.company_id
    actor.company_id += 1
    assert not review_auth.campaign_context(request, actor, 42)["checked"]
    actor.company_id = company
    for key, value in ((security.SID_KEY, "other"), (review_auth.CAMPAIGN_WINDOW, "tampered")):
        with monkeypatch.context() as patch:
            patch.setitem(request.session, key, value)
            assert not review_auth.campaign_context(request, actor, 42)["checked"]
    for key, value in (("uid", actor.id + 1), (security.SID_KEY, ""), ("cred", "stale")):
        with monkeypatch.context() as patch:
            patch.setitem(request.session, key, value)
            _refuse_campaign(request, db, actor, password=ADMIN_PASSWORD)
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: True)
    assert not review_auth.campaign_context(request, actor, 42)["checked"]
    monkeypatch.setattr(local_mfa, "needs_code", lambda app, user: False)
    security.end_session(db, request)
    _refuse_campaign(request, db, actor, password=ADMIN_PASSWORD)


def _work_callback(app, db, actor, work, request, fake_msal, back=ITEM, export=""):
    started = review_auth.begin_campaign(request, db, actor, 42, back, export=export)
    _refuse_campaign(request, db, actor, export=export)
    # A signed pending request cannot stand in for Microsoft's response.
    _refuse_campaign(work.request(request.session[review_auth.CAMPAIGN_WINDOW], **request.session),
                     db, actor, export=export)
    flow = SimpleCookie(started.headers["set-cookie"])[SSO_FLOW_COOKIE].value
    payload = sso.read_flow_cookie(app.state.settings.encryption_key, flow)
    fake_msal.claims.update(auth_time=int(time.time()))
    client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    client.cookies.set(SSO_FLOW_COOKIE, flow)
    result = client.post("/auth/entra/callback", data={"state": payload["flow"]["state"], "code": "answer"})
    assert result.status_code == 303 and result.headers["location"] == back
    cookie, = [c for c in result.cookies.jar if c.name == review_auth.COOKIE]
    assert cookie.path == CAMPAIGN and cookie.secure and cookie.has_nonstandard_attr("HttpOnly")
    return work.request(cookie.value, **request.session)


def test_work_confirmation_for_a_campaign_is_reusable_only_inside_that_campaign(
        app, db, actor, work, campaign_request, fake_msal, monkeypatch):
    request = campaign_request()
    for back in ("/reports/certifications/43", "/admin/access-reviews", ITEM + "/edit"):
        with pytest.raises(HTTPException) as caught:
            review_auth.begin_campaign(request, db, actor, 42, back)
        assert caught.value.status_code == 400
    checked = _work_callback(app, db, actor, work, request, fake_msal)
    assert review_auth.campaign_context(checked, actor, 42)["checked"]
    with monkeypatch.context() as policy_patch:
        policy = sso.current_policy(app)
        policy_patch.setattr(sso, "current_policy", lambda app: replace(policy, require_mfa=not policy.require_mfa))
        _refuse_campaign(checked, db, actor)
    _refuse_campaign(checked, db, actor, campaign=43)
    _refuse_campaign(checked, db, actor, export="csv")
    review_auth.require_campaign(checked, db, actor, 42, {})
    review_auth.require_campaign(checked, db, actor, 42, {})
    assert refused(checked, db, actor) == 403
    checked = _work_callback(app, db, actor, work, request, fake_msal, CAMPAIGN, "csv")
    _refuse_campaign(checked, db, actor)
    _refuse_campaign(checked, db, actor, export="print")
    replay = work.request(checked.cookies[review_auth.COOKIE], **checked.session)
    review_auth.require_campaign(checked, db, actor, 42, {}, export="csv")
    _refuse_campaign(checked, db, actor, export="csv")
    # Restoring both cookies, even on another worker, cannot restore a spent confirmation.
    assert review_auth.campaign_context(replay, actor, 42, export="csv")["checked"]
    with app.state.session_factory() as other_worker:
        _refuse_campaign(replay, other_worker, other_worker.get(User, actor.id), export="csv")
    fresh = _work_callback(app, db, actor, work, request, fake_msal, CAMPAIGN, "csv")
    review_auth.require_campaign(fresh, db, actor, 42, {}, export="csv")
    checked = _work_callback(app, db, actor, work, request, fake_msal)
    later = int(time.time()) + 301
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: later)
    _refuse_campaign(checked, db, actor)
