"""Hosted-mode fixtures for tests (2.50.0, docs/HOSTING-READINESS-SPEC.md). Import what a test file needs:

    from tests.hosting_fixtures import hosted_env, hosted_settings, hosted_app, TUNNEL  # noqa: F401

``hosted_env`` switches hosted mode on for the test (HOSTED_MODE, TUNNEL_PEERS, FORWARDED_ALLOW_IPS) and off again
afterwards; ``hosted_settings`` are the test's own settings with hosted on and no bootstrap password; ``hosted_app``
is a hosted app on the test's own database (the template's bootstrap admin is already in it). ``tunnel_client(app)``
is a TestClient whose connections come from the tunnel's address; ``outside_client(app)`` one whose connections come
from somewhere else.
"""
from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

TUNNEL = "172.30.80.1"
OUTSIDE = "198.51.100.23"


@pytest.fixture()
def hosted_env(monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")
    monkeypatch.setenv("TUNNEL_PEERS", TUNNEL)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    yield


@pytest.fixture()
def hosted_settings(settings, hosted_env):
    return replace(settings, hosted=True, bootstrap_admin_password="", session_https_only=True)


@pytest.fixture()
def hosted_app(hosted_settings):
    from app.main import create_app
    from tests.conftest import _test_router

    application = create_app(hosted_settings)
    application.include_router(_test_router)
    engine = application.state.engine
    yield application
    engine.dispose()


def tunnel_client(app, **kw) -> TestClient:
    return TestClient(app, base_url="https://testserver", follow_redirects=False, client=(TUNNEL, 50000), **kw)


def outside_client(app, **kw) -> TestClient:
    return TestClient(app, base_url="https://testserver", follow_redirects=False, client=(OUTSIDE, 50000), **kw)
