"""Shared test fixtures: app, client, admin_client, db and row helpers.

The suite needs a PostgreSQL server (2.0.0 runs on PostgreSQL only): set TEST_DATABASE_URL to a
login that may create databases, for example
    TEST_DATABASE_URL=postgresql://postgres:<password>@127.0.0.1:5433/postgres
Each test gets its own database, copied from a migrated template and dropped afterwards.
"""
from __future__ import annotations

import importlib.util
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app import security
from app.config import Settings
from app.main import create_app
from app.models import Asset, Contract, User
from app.register.services.assets import next_asset_tag


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()

# The app hashes passwords and recovery codes with scrypt at N=2**15 (about 100 ms each); the suite
# makes over 800 of them. Tests hash at N=2**10 instead. Each hash records its own N and
# verify_password reads it from there, so hashing and checking work as in production;
# tests/test_services.py pins the production value.
PRODUCTION_SCRYPT_N = security._N
security._N = 2**10


@pytest.hookimpl(optionalhook=True)  # a pytest-xdist hook: pytest only knows it when xdist is installed
def pytest_xdist_auto_num_workers(config) -> int | None:
    """Workers for -n auto (pytest.ini): no more than the container's CPU quota.

    pytest-xdist counts the CPUs it can see, which in a Docker container with a CPU limit is more
    than the tests may use, so the extra workers would only queue for CPU time. None keeps xdist's own count.
    """
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        limit = max(1, int(quota) // int(period))
    except (OSError, ValueError):  # no cgroup v2 file, or "max" (no limit)
        return None
    return min(limit, len(os.sched_getaffinity(0)))


def pytest_sessionstart(session) -> None:
    if not TEST_DATABASE_URL:
        pytest.exit("Set TEST_DATABASE_URL to a PostgreSQL server login that may create databases "
                    "(see tests/conftest.py).", returncode=4)


def _make_test_keypair_and_token() -> tuple[str, str]:
    import base64
    import json

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    priv = Ed25519PrivateKey.generate()
    pub_raw = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pub_b64 = base64.urlsafe_b64encode(pub_raw).rstrip(b"=").decode("ascii")
    payload = {
        "v": 1,
        "kid": "test",
        "id": "lic_pytest",
        "org": "Test Suite",
        "modules": ["intelligence", "identity"],
        "issued_at": "2026-01-01",
        "expires_at": "2099-12-31",
        "grace_days": 30,
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sig = priv.sign(body)
    token = (
        "ASZLIC1."
        + base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")
        + "."
        + base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    )
    return pub_b64, token


# The public tree has no commercial packages and must never mint a test licence.
if importlib.util.find_spec("ee") is None:
    _TEST_LICENCE_PUB_B64 = _TEST_LICENCE_TOKEN = ""
else:
    _TEST_LICENCE_PUB_B64, _TEST_LICENCE_TOKEN = _make_test_keypair_and_token()


@pytest.fixture(autouse=True)
def _register_test_licence_key(monkeypatch):
    """Allow the session-scoped ephemeral test licence key when ``ee.licensing`` is installed."""
    try:
        from ee.licensing import service as licensing_service
    except ModuleNotFoundError:
        return

    monkeypatch.setattr(
        licensing_service,
        "PRODUCTION_PUBLIC_KEYS",
        {**licensing_service.PRODUCTION_PUBLIC_KEYS, "test": _TEST_LICENCE_PUB_B64},
    )


def _settings() -> Settings:
    """The spec's test settings: known bootstrap admin. The `settings` fixture adds the database."""
    return Settings(
        database_url="",
        secret_key="x" * 40,
        encryption_key=Fernet.generate_key().decode(),
        bootstrap_admin_email="admin@example.test",
        bootstrap_admin_password="correct horse battery staple",
        session_https_only=False,
        graph_live_links=False,  # 3.11.0: tests/test_register_graph_links.py switches it on
        licence_key=_TEST_LICENCE_TOKEN,  # #957: signed test licence; test_entitlements tests Core & gating
    )


# The auth routes are stubs in this task, so sign-in is faked with a test-only
# endpoint: it puts the user id (and a fresh CSRF token) into the session.
_test_router = APIRouter()


@_test_router.post("/test/sign-in/{user_id}")
def _test_sign_in(request: Request, user_id: int, via: str = "password", mfa: bool = True):
    """Test-only sign-in: stores the uid and a CSRF token in the session cookie.

    ``via`` (2.2.0) is the sign-in method recorded in the session: "password" or "entra". ``mfa`` (2.18.0)
    stands for a passed authenticator code step, as a full password sign-in would give; ``mfa=false`` leaves
    the session without it.
    """
    db = request.state.db
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "No such user")
    from app.security import start_session

    start_session(request, user, via=via)
    if mfa:
        request.session["mfa"] = True
    token = secrets.token_urlsafe(32)
    request.session["csrf"] = token
    return JSONResponse({"csrf": token})


@pytest.fixture(autouse=True)
def _isolated_import_dir(tmp_path, monkeypatch):
    """Pending CSV imports go to a per-test temp directory, not the shared system one."""
    from app.platform.services import csvio

    monkeypatch.setattr(csvio, "PENDING_DIR", tmp_path / "imports")


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch):
    """DATA_DIR (branding files) is a per-test temp directory for every Settings built in a test."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))


@pytest.fixture(autouse=True)
def _sign_in_policy_stays_loaded(monkeypatch):
    """The app reads its sign-in policy again after 5 seconds. On a slow runner that fell in the middle of a test that
    counts a page's statements, as one statement too many. The tests of the reload set the policy's age themselves."""
    from app.platform.services import sso

    monkeypatch.setattr(sso, "POLICY_TTL_SECONDS", 3600.0)


def _prepare_template(engine) -> None:
    from sqlalchemy.orm import Session as _Session

    from app import migrate
    from app.platform import extensions
    from app.platform.services.bootstrap import ensure_bootstrap_admin

    migrate.upgrade(engine)
    for package in extensions.load().migrations():  # none in Core; every test app finds them already run
        migrate.upgrade_package(engine, package.migrations_dir, package.version_table)
    # Seed the bootstrap admin once in the template, so create_app finds it and skips the scrypt hash.
    with _Session(engine) as seed_session:
        ensure_bootstrap_admin(seed_session, _settings())


@contextmanager
def template_database(prepare=_prepare_template):
    """A prepared template database, dropped on the way out even when preparing it fails (#737)."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    admin_url = make_url(TEST_DATABASE_URL)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    # One template per pytest process (2.12.0): two runs side by side used to drop each other's. The random part keeps
    # the name clear of a database an earlier process with the same number left behind.
    template = f"areg_test_template_{os.getpid()}_{secrets.token_hex(4)}"

    def drop() -> None:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{template}" WITH (FORCE)'))

    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{template}"'))
        try:
            engine = create_engine(admin_url.set(database=template))
            try:
                prepare(engine)
            finally:
                engine.dispose()
            yield {"admin": admin, "url": admin_url, "template": template}
        except BaseException as error:
            try:
                drop()
            except Exception as cleanup:  # report the first failure, not this one
                error.add_note(f"The template database {template} could not be dropped: {type(cleanup).__name__}")
            raise
        drop()
    finally:
        admin.dispose()


@pytest.fixture(scope="session")
def _pg_template():
    """A migrated template database to copy per test.

    Creating each test's database from the template (CREATE DATABASE ... TEMPLATE) is far
    quicker than migrating every time.
    """
    with template_database() as template:
        yield template


@pytest.fixture()
def settings(tmp_path, _pg_template):
    """Settings used to build the test app: its own database (dropped afterwards) and DATA_DIR
    in the test's temp directory."""
    from dataclasses import replace

    base = replace(_settings(), data_dir=str(tmp_path / "data"))
    from sqlalchemy import text

    name = "areg_t_" + secrets.token_hex(6)
    with _pg_template["admin"].connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{_pg_template["template"]}"'))
    url = _pg_template["url"].set(database=name).render_as_string(hide_password=False)
    yield replace(base, database_url=url)
    with _pg_template["admin"].connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture()
def app(settings: Settings):
    """A fully created app on a fresh database of its own."""
    application = create_app(settings)
    application.include_router(_test_router)
    engine = application.state.engine  # a test may swap in a fake engine; dispose the real one
    yield application
    engine.dispose()  # release PostgreSQL connections before the database is dropped


@pytest.fixture()
def local_mfa_off(app):
    """Switch the authenticator app requirement off (2.18.0), for tests of the password sign-in that came before
    it. The requirement itself is tested in tests/test_local_mfa_foundation.py."""
    from app.platform.services import app_settings, sso

    with app.state.session_factory() as session:
        raw = app_settings.get(session, sso.SETTINGS_KEY, {}) or {}
        app_settings.set(session, sso.SETTINGS_KEY, {**sso.DEFAULTS, **raw, "local_mfa": "off"}, "tests")
        session.commit()
        sso.refresh_policy(app, session)
    return app


@pytest.fixture()
def client(app) -> TestClient:
    """Anonymous test client. Redirects are not followed so tests can assert on 303s."""
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def db(app):
    """A session on the same engine the app uses."""
    session = app.state.session_factory()
    yield session
    session.close()


@pytest.fixture()
def modules_on(db):
    """3.10.0 (#520): every optional module turned on (app/platform/services/modules.py), for the tests of the
    check-out, stock-take, software request and new contract pages, which a fresh register hides by default."""
    from app.platform.services import modules

    modules.save(db, {key: True for key in modules.MODULES}, "tests")
    db.commit()


@pytest.fixture()
def admin_client(app, db) -> TestClient:
    """Signed-in test client for the bootstrap admin; csrf_token attribute holds the CSRF token."""
    c = TestClient(app, follow_redirects=False)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    response = c.post(f"/test/sign-in/{admin.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c


@pytest.fixture()
def make_asset(db):
    """Create and commit an Asset with sensible defaults; asset_tag via next_asset_tag."""

    def _make(**kw: Any) -> Asset:
        name = kw.pop("name", "Test asset")
        category = kw.pop("category", "hardware")
        kw.setdefault("classification", "Internal")
        asset = Asset(asset_tag=next_asset_tag(db, category), name=name, category=category, **kw)
        db.add(asset)
        db.commit()
        return asset

    return _make


@pytest.fixture()
def make_contract(db):
    """Create and commit a Contract with sensible defaults."""

    def _make(**kw: Any) -> Contract:
        name = kw.pop("name", "Test contract")
        kind = kw.pop("kind", "subscription")
        kw.setdefault("status", "upcoming")
        contract = Contract(name=name, kind=kind, **kw)
        db.add(contract)
        db.commit()
        return contract

    return _make


@pytest.fixture()
def make_empty_engine():
    """Factory for empty, unmigrated databases (migration tests); each is dropped afterwards."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    from app.db import make_engine

    admin = create_engine(make_url(TEST_DATABASE_URL), isolation_level="AUTOCOMMIT")
    made: list[tuple[str, object | None]] = []

    def _make():
        name = "areg_e_" + secrets.token_hex(6)
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        made.append((name, None))  # recorded first, so a failure below still drops it
        engine = make_engine(make_url(TEST_DATABASE_URL).set(database=name).render_as_string(hide_password=False))
        made[-1] = (name, engine)
        return engine

    yield _make
    for name, engine in made:
        if engine is not None:
            engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture()
def empty_engine(make_empty_engine):
    """One empty, unmigrated database."""
    return make_empty_engine()



@pytest.fixture()
def run_jobs(app):
    """Run the queued background jobs now, as the worker would (#411): ``run_jobs()`` returns how many ran."""
    from app import worker

    def run(limit: int = 1000) -> int:
        return worker.run_pending(app, "test-worker", limit=limit)

    return run
