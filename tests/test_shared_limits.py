"""Rate limits shared through PostgreSQL, the pool sizing and the worker count (#412, #352).

Core's tests. Those that need ee/ are in ee/tests/test_shared_limits.py.
"""

from __future__ import annotations

import threading
from datetime import timedelta

from sqlalchemy import text

from app import security
from app.config import Settings
from app.db import make_engine
from app.models import RateLimit, utcnow
from app.platform.services import sso


def _limiter(app, **kw):
    return security.LoginThrottle(factory=app.state.session_factory, scope="login", **kw)


def test_two_limiters_on_one_database_share_the_count(app):
    """Two web workers are two LoginThrottle objects: a failure counted by one is seen by the other."""
    one, two = _limiter(app, max_failures=3), _limiter(app, max_failures=3)
    for _ in range(3):
        assert two.allow("203.0.113.9")
        one.record_failure("203.0.113.9")
    assert not two.allow("203.0.113.9")
    assert two.allow("203.0.113.10")  # another key is untouched


def test_scopes_are_separate(app):
    login, support = _limiter(app, max_failures=1), security.LoginThrottle(
        max_failures=1, scope="support", factory=app.state.session_factory)
    login.record_failure("198.51.100.1")
    assert not login.allow("198.51.100.1") and support.allow("198.51.100.1")


def test_the_window_slides(app, db):
    limiter = _limiter(app, max_failures=2, window=300)
    limiter.record_failure("a")
    limiter.record_failure("a")
    assert not limiter.allow("a")
    old = utcnow() - timedelta(seconds=301)
    db.execute(text("UPDATE rate_limits SET hits = ARRAY[:t, :t]::timestamp[]"), {"t": old})
    db.commit()
    assert limiter.allow("a")
    limiter.record_failure("a")  # drops the two old hits, keeps the new one
    assert db.query(RateLimit).one().hits.__len__() == 1


def test_concurrent_failures_are_all_counted(app, db):
    limiter = _limiter(app, max_failures=50)
    threads = [threading.Thread(target=limiter.record_failure, args=("race",)) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(db.query(RateLimit).one().hits) == 12


def test_the_row_never_holds_more_than_the_limit(app, db):
    limiter = _limiter(app, max_failures=3)
    for _ in range(10):
        limiter.record_failure("burst")
    assert len(db.query(RateLimit).one().hits) == 3


def test_a_long_key_is_stored_hashed(app, db):
    limiter = _limiter(app, max_failures=1)
    limiter.record_failure("x" * 500)
    assert not limiter.allow("x" * 500)
    assert db.query(RateLimit).one().key.startswith("h:")


def test_purge_removes_only_rows_past_their_window(app, db):
    limiter = _limiter(app, max_failures=5, window=60)
    limiter.record_failure("fresh")
    limiter.record_failure("stale")
    db.execute(text("UPDATE rate_limits SET expires_at = :t WHERE key = 'stale'"), {"t": utcnow() - timedelta(seconds=1)})
    db.commit()
    assert security.purge_rate_limits(db) == 1
    db.commit()
    assert [r.key for r in db.query(RateLimit)] == ["fresh"]


def test_the_app_binds_its_throttles_to_its_database(app, client):
    client.get("/login")
    limiter = security.throttle(type("R", (), {"app": app})(), "login_throttle")
    assert limiter.factory is app.state.session_factory and limiter.scope == "login"


def test_policy_change_reaches_another_worker(app, db, monkeypatch):
    """A second worker's cached sign-in policy is read again once it is older than the TTL."""
    sso.refresh_policy(app, db)
    stored = app.state.sign_in_policy
    reads = []
    monkeypatch.setattr(sso, "policy_from", lambda config: (reads.append(1), stored)[1])
    sso.current_policy(app)
    assert reads == []  # fresh: no database read
    policy, at = app.state.sign_in_policy_loaded
    app.state.sign_in_policy_loaded = (policy, at - sso.POLICY_TTL_SECONDS - 1)
    sso.current_policy(app)
    assert reads == [1]


def test_a_policy_set_by_hand_is_not_overwritten(app):
    mine = sso.SignInPolicy(sso_enabled=True)
    app.state.sign_in_policy = mine
    app.state.sign_in_policy_loaded = (sso.SignInPolicy(), 0.0)
    assert sso.current_policy(app) is mine


# -------------------------------------------------------------- pool and threads (#352)
def test_settings_defaults_keep_the_pool_larger_than_the_thread_limit(monkeypatch):
    for name in ("WEB_THREADS", "DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    s = Settings()
    assert (s.web_threads, s.db_pool_size, s.db_max_overflow, s.db_pool_timeout) == (24, 10, 20, 30)
    assert s.db_pool_size + s.db_max_overflow > s.web_threads


def test_settings_read_the_environment_and_ignore_nonsense(monkeypatch):
    monkeypatch.setenv("WEB_THREADS", "8")
    monkeypatch.setenv("DB_POOL_SIZE", "many")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "5000")
    s = Settings()
    assert s.web_threads == 8 and s.db_pool_size == 10 and s.db_max_overflow == 200


def test_make_engine_applies_the_pool_settings(settings):
    engine = make_engine(settings.database_url, 3, 4, 7)
    try:
        pool = engine.pool
        assert (pool.size(), pool._max_overflow, pool._timeout) == (3, 4, 7)
    finally:
        engine.dispose()


def test_the_app_sets_the_thread_limiter_and_uses_the_pool_settings(settings):
    import anyio.to_thread
    from dataclasses import replace
    from fastapi.testclient import TestClient

    from app.main import create_app

    custom = replace(settings, web_threads=6, db_pool_size=2, db_max_overflow=3)
    app = create_app(custom)
    with TestClient(app) as client:  # the context manager runs the lifespan
        assert client.get("/healthz").text == "ok"

        async def tokens():
            return anyio.to_thread.current_default_thread_limiter().total_tokens

        assert client.portal.call(tokens) == 6
    assert app.state.engine.pool.size() == 2 and app.state.engine.pool._max_overflow == 3


def test_the_dockerfile_reads_the_worker_count():
    from pathlib import Path

    text_ = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    assert "--workers ${WEB_WORKERS:-1}" in text_ and '"sh", "-c", "exec uvicorn' in text_
