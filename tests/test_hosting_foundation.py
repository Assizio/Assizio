"""Foundation tests for hosted mode (2.50.0, docs/HOSTING-READINESS-SPEC.md design calls 1 to 5, 13 to 17)."""
from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from fastapi import Request
from fastapi.responses import PlainTextResponse

from app import hosting
from app.main import create_app
from app.models import AppSetting, User
from app.platform.services import keyring
from app.platform.services.client_address import visitor_address
from tests.hosting_fixtures import OUTSIDE, TUNNEL, hosted_app, hosted_env, hosted_settings, outside_client, tunnel_client  # noqa: F401
from tests.test_auth_dashboard import csrf_from
from tests.template_files import product_code

ROOT = Path(__file__).resolve().parents[1]


def _whoami_route(app):
    @app.get("/test/whoami")
    def whoami(request: Request):
        return PlainTextResponse(f"{visitor_address(request)}|{request.url.scheme}")


def test_the_tunnel_header_is_believed_only_from_the_tunnel(hosted_app):
    _whoami_route(hosted_app)
    headers = {"CF-Connecting-IP": "203.0.113.9", "X-Forwarded-Proto": "https"}
    assert tunnel_client(hosted_app).get("/test/whoami", headers=headers).text == "203.0.113.9|https"
    # The same header from any other address is ignored: the connection's own address is used.
    assert outside_client(hosted_app).get("/test/whoami", headers=headers).text.startswith(f"{OUTSIDE}|")


@pytest.mark.parametrize("value", ["203.0.113.9, 10.0.0.1", "not-an-ip", "", "203.0.113.9 x", "999.1.1.1"])
def test_a_malformed_tunnel_header_falls_back_to_the_connection(hosted_app, value):
    _whoami_route(hosted_app)
    assert tunnel_client(hosted_app).get("/test/whoami", headers={"CF-Connecting-IP": value}).text.startswith(
        f"{TUNNEL}|")


def test_two_copies_of_the_header_are_both_ignored(hosted_app):
    _whoami_route(hosted_app)
    response = tunnel_client(hosted_app).get("/test/whoami", headers=[("CF-Connecting-IP", "203.0.113.9"),
                                                                       ("CF-Connecting-IP", "203.0.113.10")])
    assert response.text.startswith(f"{TUNNEL}|")


def test_outside_hosted_mode_the_header_means_nothing(app):
    _whoami_route(app)
    from fastapi.testclient import TestClient

    c = TestClient(app, client=(TUNNEL, 1))
    assert c.get("/test/whoami", headers={"CF-Connecting-IP": "203.0.113.9"}).text.startswith(f"{TUNNEL}|")


def test_twenty_wrong_passwords_from_one_visitor_never_lock_out_another(hosted_app):
    with hosted_app.state.session_factory() as db:
        from app.platform.services import app_settings, sso

        raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
        app_settings.set(db, sso.SETTINGS_KEY, {**sso.DEFAULTS, **raw, "local_mfa": "off"}, "tests")
        db.commit()
        sso.refresh_policy(hosted_app, db)
    def token(c, ip):
        html = c.get("/login", headers={"CF-Connecting-IP": ip}).text
        return csrf_from(html, "/login")

    attacker = tunnel_client(hosted_app)
    csrf = token(attacker, "203.0.113.66")
    for _ in range(21):
        attacker.post("/login", data={"email": "nobody@example.test", "password": "wrong password here",
                                      "csrf_token": csrf}, headers={"CF-Connecting-IP": "203.0.113.66"})
    blocked = attacker.post("/login", data={"email": "nobody@example.test", "password": "wrong password here",
                                            "csrf_token": csrf}, headers={"CF-Connecting-IP": "203.0.113.66"})
    assert blocked.status_code == 429
    other = tunnel_client(hosted_app)
    csrf2 = token(other, "203.0.113.77")
    response = other.post("/login", data={"email": "admin@example.test", "password": "correct horse battery staple",
                                          "csrf_token": csrf2}, headers={"CF-Connecting-IP": "203.0.113.77"})
    assert response.status_code == 303  # the other visitor signs in: 20 failures elsewhere did not lock them out


def test_every_socket_address_read_goes_through_the_helper():
    offenders = []
    for path in product_code(".py"):
        if path.name == "client_address.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if "request.client" in line or 'scope["client"]' in line or "scope.get(\"client\")" in line:
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert offenders == []


# ------------------------------------------------------------------ start-up refusals
def test_hosted_mode_comes_from_the_environment_only(monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    assert hosting.hosted() is False
    for value in ("off", "0", "no", "false", "maybe", ""):
        monkeypatch.setenv("HOSTED_MODE", value)
        assert hosting.hosted() is False, value
    monkeypatch.setenv("HOSTED_MODE", "on")
    assert hosting.hosted() is True
    # Nothing in the app writes it: no assignment to the variable and no stored setting reads it.
    for path in product_code(".py"):
        text = path.read_text()
        assert not re.search(r"environ\[\s*[\"']HOSTED_MODE", text), path
        assert "putenv" not in text, path
        assert "setenv" not in text, path


@pytest.mark.parametrize("env,change,needle", [
    ({"TUNNEL_PEERS": ""}, {}, "TUNNEL_PEERS must name"),
    ({"TUNNEL_PEERS": "172.30.80.0/24"}, {}, "not a single IP address"),
    ({"FORWARDED_ALLOW_IPS": "127.0.0.1,172.30.80.0/24"}, {}, "FORWARDED_ALLOW_IPS must not include"),
    ({"FORWARDED_ALLOW_IPS": "*"}, {}, "FORWARDED_ALLOW_IPS must not include"),
    ({}, {"bootstrap_admin_password": "a long password here"}, "BOOTSTRAP_ADMIN_PASSWORD must not be set"),
    ({}, {"encryption_key": ""}, "ENCRYPTION_KEY must be set"),
    ({}, {"encryption_key": "not a key"}, "not a valid key"),
    ({}, {"session_https_only": False}, "SESSION_HTTPS_ONLY must stay on"),
])
def test_a_hosted_register_refuses_to_start(hosted_settings, monkeypatch, env, change, needle):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(RuntimeError, match=re.escape(needle)):
        create_app(replace(hosted_settings, **change))


def test_settings_built_hosted_without_the_environment_refuse(settings, monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    with pytest.raises(RuntimeError, match="HOSTED_MODE is not on"):
        create_app(replace(settings, hosted=True, bootstrap_admin_password=""))


def test_a_key_that_cannot_decrypt_the_stored_check_value_refuses_to_start(hosted_settings):
    first = create_app(hosted_settings)  # writes the check value with this register's key
    with first.state.session_factory() as db:
        assert db.get(AppSetting, keyring.CHECK_SETTING).value
    first.state.engine.dispose()
    other = Fernet.generate_key().decode()
    with pytest.raises(RuntimeError, match="cannot decrypt this register's stored check value"):
        create_app(replace(hosted_settings, encryption_key=other))
    # With the old key kept in the ring behind the new one, it starts.
    started = create_app(replace(hosted_settings, encryption_key=keyring.join(other, hosted_settings.encryption_key)))
    started.state.engine.dispose()


def test_outside_hosted_mode_a_wrong_key_still_starts_but_says_so(settings, caplog):
    first = create_app(settings)
    first.state.engine.dispose()
    app = create_app(replace(settings, encryption_key=Fernet.generate_key().decode()))
    app.state.engine.dispose()
    assert "cannot decrypt this register's stored check value" in caplog.text


def test_health_answers_carry_nothing_about_the_server(hosted_app, monkeypatch):
    c = tunnel_client(hosted_app)
    assert c.get("/healthz").text == "ok"
    assert c.get("/readyz").text == "ok"
    with hosted_app.state.session_factory() as db:
        db.get(AppSetting, keyring.CHECK_SETTING).value = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
        db.commit()
    response = c.get("/readyz")
    assert response.status_code == 503 and response.text == "not ready"
