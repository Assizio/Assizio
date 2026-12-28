"""The sign-in throttle (3.6.1, #485, AUTH-007): IPv6 counts by /64, an attempt is counted before its hash runs, and a
hash that cannot get a slot in time answers 429 instead of waiting for ever."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import security
from app.main import create_app
from app.models import SupportOperator, User
from app.platform.services import local_mfa, password_reset, sso, support_access, totp
from app.platform.services.client_address import throttle_key
from app.security import LoginThrottle
from tests.html_query import one, text as html_text
from tests.test_auth_dashboard import csrf_from, post_input
from tests.test_local_mfa_foundation import _enrol

ADMIN_EMAIL = "admin@example.test"
ADMIN_PASSWORD = "correct horse battery staple"


def _post(client, email=ADMIN_EMAIL, password="wrong password x"):
    token = csrf_from(client.get("/login").text, "/login")
    return client.post("/login", data={"email": email, "password": password, "csrf_token": token})


# ------------------------------------------------------------------ the key
def test_ipv6_addresses_in_one_64_share_a_key_and_other_64s_do_not():
    assert throttle_key("2001:db8:1:2:aaaa::1") == throttle_key("2001:db8:1:2:bbbb:cccc:dddd:eeee") == "2001:db8:1:2::/64"
    assert throttle_key("2001:db8:1:3::1") != throttle_key("2001:db8:1:2::1")


def test_ipv4_is_unchanged_and_ipv4_mapped_ipv6_is_ipv4():
    assert throttle_key("203.0.113.9") == "203.0.113.9"
    assert throttle_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert throttle_key("unknown") == "unknown"


def test_rotating_addresses_inside_one_64_still_hit_the_throttle(app, db):
    app.state.login_throttle = LoginThrottle(max_failures=3)
    for i in range(3):
        client = TestClient(app, follow_redirects=False, client=(f"2001:db8:5:5::{i + 1:x}", 40000))
        assert _post(client).status_code == 200
    again = TestClient(app, follow_redirects=False, client=("2001:db8:5:5:ffff::9", 40000))
    assert _post(again).status_code == 429
    elsewhere = TestClient(app, follow_redirects=False, client=("2001:db8:5:6::1", 40000))
    assert _post(elsewhere).status_code == 200


def test_the_full_address_is_still_available_for_logs():
    from starlette.requests import Request
    from app.platform.services.client_address import throttle_address, visitor_address

    request = Request({"type": "http", "client": ("2001:db8:1:2:aaaa::1", 1), "headers": []})
    assert visitor_address(request) == "2001:db8:1:2:aaaa::1"
    assert throttle_address(request) == "2001:db8:1:2::/64"


# ------------------------------------------------------------------ counted before the hash
def _hits(db) -> int:
    db.rollback()
    return db.execute(text("SELECT coalesce(sum(cardinality(hits)), 0) FROM rate_limits WHERE scope = 'login'")).scalar()


def test_an_attempt_is_counted_before_the_hash_runs(app, client, db, monkeypatch):
    app.state.login_throttle = LoginThrottle(max_failures=5, scope="login", factory=app.state.session_factory)
    seen: list[int] = []

    def spy(_db, email, password, **_kwargs):
        seen.append(_hits(db))  # when the hash is about to run, this attempt is already in the count
        raise security.HashBusy()

    monkeypatch.setattr(security, "authenticate", spy)
    response = _post(client)
    assert seen == [1]
    assert response.status_code == 429
    assert _hits(db) == 1  # still counted after the refusal


def test_a_throttled_client_never_reaches_the_hash(app, client, monkeypatch):
    app.state.login_throttle = LoginThrottle(max_failures=2)
    _post(client), _post(client)
    calls = []
    monkeypatch.setattr(security, "authenticate", lambda *a, **kw: calls.append(a))
    assert _post(client, password=ADMIN_PASSWORD).status_code == 429
    assert calls == []


def test_a_right_password_gives_its_count_back(app, db):
    app.state.login_throttle = LoginThrottle(max_failures=2, scope="login", factory=app.state.session_factory)
    for _ in range(5):
        client = TestClient(app, follow_redirects=False)
        response = _post(client, password=ADMIN_PASSWORD)
        assert response.status_code == 303 and not response.headers["location"].startswith("/login?")
    assert _hits(db) == 0


def test_release_takes_back_the_newest_count_in_the_database(app):
    limiter = LoginThrottle(max_failures=3, scope="login", factory=app.state.session_factory)
    limiter.record_failure("k")
    limiter.record_failure("k")
    limiter.release("k")
    limiter.record_failure("k")
    assert limiter.allow("k")  # two counts, not three
    limiter.record_failure("k")
    assert not limiter.allow("k")


# ------------------------------------------------------------------ the slot timeout
def test_verify_password_times_out_waiting_for_a_slot(monkeypatch):
    monkeypatch.setattr(security, "_HASH_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(security, "HASH_WAIT_SECONDS", 0.05)
    security._HASH_SLOTS.acquire()
    with pytest.raises(security.HashBusy) as raised:
        security.verify_password("x", None)
    assert raised.value.status_code == 429
    security._HASH_SLOTS.release()
    assert security.verify_password("x", None) is False  # and the slot works again


def test_sign_in_answers_429_on_the_form_when_no_slot_comes_free(app, client, monkeypatch):
    monkeypatch.setattr(security, "_HASH_SLOTS", threading.BoundedSemaphore(1))
    monkeypatch.setattr(security, "HASH_WAIT_SECONDS", 0.05)
    security._HASH_SLOTS.acquire()
    response = _post(client, password=ADMIN_PASSWORD)
    assert response.status_code == 429
    assert "busy checking passwords" in response.text
    email = post_input(response.text, "/login", "email")
    assert email.get("type") == "email" and email.get("id")
    label = one(email.xpath("ancestor::form//label[@for=$id]", id=email.get("id")), "email label")
    assert html_text(label) == "Email"


# ------------------------------------------------------------------ requests sent together (after 3.19.1)
def _together(n, call):
    """Run ``call(i)`` on ``n`` threads released at the same moment; returns their results."""
    gate = threading.Barrier(n, timeout=30)

    def go(i):
        gate.wait()
        return call(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(go, range(n)))


def _slow_hash(monkeypatch, checked: list, hold=None):
    """Record each check of a stored hash and keep it running long enough for every other request to arrive."""
    real = security.verify_password

    def spy(password, stored):
        if stored:
            checked.append(password)
            if hold is None or not hold(password):
                time.sleep(0.5)
        return real(password, stored)

    monkeypatch.setattr(security, "verify_password", spy)


def _account(db) -> User:
    user = User(email="together@example.test", display_name="Together", role="viewer", is_active=True,
                password_hash=security.hash_password("correct-horse-battery"))
    db.add(user)
    db.commit()
    return user


def _sign_in(app, email, password):
    with app.state.session_factory() as session:
        return security.authenticate(session, email, password)


@pytest.mark.parametrize("database", [False, True])
def test_the_throttle_hands_out_no_more_than_its_limit_to_requests_sent_together(app, db, database):
    limiter = LoginThrottle(max_failures=5, scope="login", factory=app.state.session_factory if database else None)
    taken = _together(24, lambda _i: limiter.acquire("k"))
    assert taken.count(True) == 5
    limiter.release("k")
    assert limiter.acquire("k") and not limiter.acquire("k")


def test_wrong_passwords_sent_together_are_checked_no_more_than_the_lockout_allows(app, db, monkeypatch):
    user = _account(db)
    checked: list[str] = []
    _slow_hash(monkeypatch, checked)
    results = _together(20, lambda i: _sign_in(app, user.email, f"wrong-{i:02d}"))
    assert results == [None] * 20
    assert len(checked) == security.LOCKOUT_THRESHOLD
    db.expire_all()
    assert db.get(User, user.id).locked_until is not None
    assert db.execute(text("SELECT coalesce(sum(cardinality(hits)), 0) FROM rate_limits "
                           "WHERE scope = 'account_attempt'")).scalar() == 0  # every try was given back


def test_a_right_password_that_arrives_first_is_not_shut_out_by_wrong_ones(app, db, monkeypatch):
    user = _account(db)
    checked: list[str] = []
    running, finish = threading.Event(), threading.Event()

    def hold(password):
        if password != "correct-horse-battery":
            return False
        running.set()
        finish.wait(30)
        return True

    _slow_hash(monkeypatch, checked, hold)
    with ThreadPoolExecutor(1) as first:
        right = first.submit(_sign_in, app, user.email, "correct-horse-battery")
        assert running.wait(30)
        wrong = _together(12, lambda i: _sign_in(app, user.email, f"wrong-{i:02d}"))
        finish.set()
        assert right.result(30) is not None
    assert wrong == [None] * 12 and len(checked) == security.LOCKOUT_THRESHOLD  # its own try and four others
    db.expire_all()
    assert db.get(User, user.id).locked_until is None and db.get(User, user.id).failed_logins == 0


def test_an_account_with_no_try_left_answers_like_an_unknown_one(app, db, client):
    user = _account(db)
    for _ in range(security.LOCKOUT_THRESHOLD):
        assert security.reserve_attempt(db, user.id)
    held = _post(client, email=user.email, password="correct-horse-battery")
    unknown = _post(client, email="nobody@example.test", password="correct-horse-battery")
    assert (held.status_code, unknown.status_code) == (200, 200)
    assert "Incorrect email or password." in held.text and "Incorrect email or password." in unknown.text


def test_a_hash_that_never_runs_gives_the_try_back(app, db, monkeypatch):
    user = _account(db)

    def busy(_password, _stored):
        raise security.HashBusy()

    monkeypatch.setattr(security, "verify_password", busy)
    for _ in range(security.LOCKOUT_THRESHOLD + 2):
        with pytest.raises(security.HashBusy):
            _sign_in(app, user.email, "wrong")
    assert security.reserve_attempt(db, user.id)


def test_wrong_codes_sent_together_are_checked_no_more_than_the_lockout_allows(app, db, monkeypatch):
    user = _account(db)
    _enrol(app, db, user)
    checked: list[str] = []

    def spy(_secret, code, _now, _last):
        checked.append(code)
        time.sleep(0.5)
        return None

    monkeypatch.setattr(totp, "verify", spy)

    def check(i):
        with app.state.session_factory() as session:
            return local_mfa.check(session, app, session.get(User, user.id), f"{i:06d}").ok

    assert _together(20, check) == [False] * 20
    assert len(checked) == security.LOCKOUT_THRESHOLD
    db.expire_all()
    assert db.get(User, user.id).locked_until is not None
    assert db.get(User, user.id).mfa_failures == security.LOCKOUT_THRESHOLD


# ------------------------------------------------------------------ the other sign-in throttles (after 3.19.1)
def _support_app(settings):
    return create_app(replace(settings, support_access=True))


def _limited(app, name, scope):
    setattr(app.state, name, LoginThrottle(max_failures=5, scope=scope, factory=app.state.session_factory))


def _slow(calls: list, answer):
    """A stand-in for a check: records the call and takes long enough for every other request to arrive."""
    def check(*_args, **_kwargs):
        calls.append(1)
        time.sleep(0.5)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return check


def _posts(app, page, path, data, n=20):
    """``n`` posts sent together, each from its own browser with its own CSRF token (when ``page`` gives one)."""
    browsers = [TestClient(app, follow_redirects=False) for _ in range(n)]
    tokens = [csrf_from(b.get(page).text, page) if page else "" for b in browsers]
    return _together(n, lambda i: browsers[i].post(path, data={**data, "csrf_token": tokens[i]}).status_code)


def test_wrong_support_sign_ins_sent_together_are_checked_no_more_than_the_lockout_allows(settings, db, monkeypatch):
    app = _support_app(settings)
    try:
        op, _uri = support_access.add_operator(db, "help@example.test", "Help", "a long support password",
                                               app.state.settings.encryption_key, 12)
        db.commit()
        checked: list[str] = []
        _slow_hash(monkeypatch, checked)

        def sign_in(i):
            with app.state.session_factory() as session:
                return support_access.authenticate(session, app.state.settings, op.email, f"wrong-{i:02d}", "000000")

        assert _together(20, sign_in) == [None] * 20
        assert len(checked) == security.LOCKOUT_THRESHOLD
        db.expire_all()
        assert db.get(SupportOperator, op.id).locked_until is not None
        assert db.execute(text("SELECT coalesce(sum(cardinality(hits)), 0) FROM rate_limits "
                               "WHERE scope = 'support_attempt'")).scalar() == 0
    finally:
        app.state.engine.dispose()


def test_support_sign_ins_sent_together_stop_at_the_network_limit(settings, monkeypatch):
    app = _support_app(settings)
    try:
        _limited(app, "support_throttle", "support")
        calls: list[int] = []
        monkeypatch.setattr(support_access, "authenticate", _slow(calls, None))
        codes = _posts(app, "/support/login", "/support/login", {"email": "x@example.test", "password": "x"})
        assert len(calls) == 5 and codes.count(429) == 15
    finally:
        app.state.engine.dispose()


def test_microsoft_sign_ins_sent_together_stop_at_the_network_limit(app, monkeypatch):
    _limited(app, "login_throttle", "login")
    calls: list[int] = []
    monkeypatch.setattr(sso, "complete", _slow(calls, sso.SsoError("Refused.", "test")))
    _posts(app, None, "/auth/entra/callback", {"state": "x"})
    assert len(calls) == 5


@pytest.mark.parametrize("path, page, check, answer", [
    ("/password/forgot", "/password/forgot", "request", None),
    ("/password/reset/" + "x" * 43, "/login", "complete", password_reset.ResetError("Refused.")),
])
def test_password_reset_posts_sent_together_stop_at_the_network_limit(app, monkeypatch, path, page, check, answer):
    _limited(app, "reset_throttle", "reset")
    calls: list[int] = []
    monkeypatch.setattr(password_reset, "setting_on", lambda _db: True)
    monkeypatch.setattr(password_reset, check, _slow(calls, answer))
    codes = _posts(app, page, path, {"email": "x@example.test"})
    assert len(calls) == 5 and codes.count(429) == 15


def test_guessed_reset_links_sent_together_stop_at_the_network_limit(app, monkeypatch):
    _limited(app, "reset_throttle", "reset")
    calls: list[int] = []
    monkeypatch.setattr(password_reset, "find", _slow(calls, None))
    codes = _together(20, lambda _i: TestClient(app).get("/password/reset/" + "x" * 43).status_code)
    assert len(calls) == 5 and codes.count(429) == 15


def test_a_good_reset_link_is_not_counted_however_often_it_is_opened(app, db, monkeypatch):
    _limited(app, "reset_throttle", "reset")
    user = _account(db)
    monkeypatch.setattr(password_reset, "find", lambda *_a, **_k: (None, user))
    for _ in range(8):
        assert TestClient(app).get("/password/reset/" + "x" * 43).status_code == 200
