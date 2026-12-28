"""The visitor's address behind the tunnel (2.50.0, #107; docs/HOSTING-READINESS-SPEC.md design calls 2 to 4).

Pins: every throttle (the code step, password reset and support sign-in, plus the sign-in throttle the foundation
tests already cover) keys on the visitor, so failures from one visitor through the tunnel never pause another; a
spoofed header from outside the tunnel cannot move failures onto someone else; the rule in
services/client_address.resolve (the normalised address, the scheme only from the tunnel, the length and encoding
limits, nothing changes outside hosted mode); TunnelHeaders keeps the connection's own address; and the checks on
TUNNEL_PEERS and FORWARDED_ALLOW_IPS in app/hosting.py.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app import hosting, security
from app.main import create_app
from app.models import User
from app.security import LoginThrottle
from app.platform.services import app_settings, local_mfa, sso, totp
from app.platform.services.client_address import TunnelHeaders, resolve
from tests.hosting_fixtures import (  # noqa: F401  (the fixtures are used by name)
    OUTSIDE,
    TUNNEL,
    hosted_app,
    hosted_env,
    hosted_settings,
    outside_client,
    tunnel_client,
)
from tests.test_auth_dashboard import csrf_from

PASSWORD = "viewer password 123"
WRONG = "wrong password here"
NOBODY = "nobody@example.test"


# ------------------------------------------------------------------ helpers
def _from(ip: str) -> dict[str, str]:
    """The header the tunnel sends with a request from this visitor."""
    return {"CF-Connecting-IP": ip}


def _scope(peer: str, headers=()) -> dict:
    return {"type": "http", "client": (peer, 50000), "headers": list(headers)}


def _viewer_with_app(app, email: str = "viewer@example.org") -> None:
    """A viewer whose authenticator app is set up, so a password sign-in goes to the code step."""
    with app.state.session_factory() as db:
        user = User(email=email, display_name="Viewer", role="viewer", is_active=True,
                    password_hash=security.hash_password(PASSWORD))
        db.add(user)
        db.commit()
        request = SimpleNamespace(app=app, session={})
        shown = local_mfa.begin_enrolment(request, user, "Assizio")
        secret = totp.from_base32(shown.secret_text.replace(" ", ""))
        local_mfa.confirm_enrolment(db, request, user, totp.code_at(secret, totp.step_at(time.time())))
        db.commit()


def _password_sign_in(client, ip: str, email: str) -> None:
    """Sign in with the right password from this visitor; the code step is next."""
    page = client.get("/login", headers=_from(ip)).text
    response = client.post("/login", data={"csrf_token": csrf_from(page, "/login"), "email": email, "password": PASSWORD},
                           headers=_from(ip))
    assert response.status_code == 303 and response.headers["location"] == "/login/code"


# ------------------------------------------------------------------ throttles over HTTP
def test_failed_code_steps_pause_only_the_visitor_who_failed(hosted_app):
    hosted_app.state.login_throttle = LoginThrottle(max_failures=2)
    _viewer_with_app(hosted_app)
    attacker, other = tunnel_client(hosted_app), tunnel_client(hosted_app)
    _password_sign_in(attacker, "203.0.113.66", "viewer@example.org")
    _password_sign_in(other, "203.0.113.77", "viewer@example.org")

    csrf = csrf_from(attacker.get("/login/code", headers=_from("203.0.113.66")).text, "/login/code")
    for _ in range(2):  # a wrong authenticator code is a failure (app/platform/routes/mfa.py code_submit)
        wrong = attacker.post("/login/code", data={"csrf_token": csrf, "code": "12345x"},
                              headers=_from("203.0.113.66"))
        assert wrong.status_code == 200
    assert attacker.post("/login/code", data={"csrf_token": csrf, "code": "12345x"},
                         headers=_from("203.0.113.66")).status_code == 429

    other_csrf = csrf_from(other.get("/login/code", headers=_from("203.0.113.77")).text, "/login/code")
    response = other.post("/login/code", data={"csrf_token": other_csrf, "code": "12345x"},
                          headers=_from("203.0.113.77"))
    assert response.status_code == 200  # the other visitor's wrong code is answered, not throttled


def test_password_reset_requests_pause_only_the_visitor_who_asked(hosted_app):
    hosted_app.state.reset_throttle = LoginThrottle(max_failures=2)
    with hosted_app.state.session_factory() as db:  # the switch on the sign-in page (app/platform/routes/password_reset.py)
        raw = app_settings.get(db, sso.SETTINGS_KEY, {}) or {}
        app_settings.set(db, sso.SETTINGS_KEY, {**sso.DEFAULTS, **raw, "password_reset": True}, "tests")
        db.commit()
    attacker, other = tunnel_client(hosted_app), tunnel_client(hosted_app)
    csrf = csrf_from(attacker.get("/password/forgot", headers=_from("203.0.113.66")).text, "/password/forgot")
    for _ in range(2):  # every request counts, whatever the answer (forgot_submit)
        sent = attacker.post("/password/forgot", data={"csrf_token": csrf, "email": NOBODY},
                             headers=_from("203.0.113.66"))
        assert sent.status_code == 200
    assert attacker.post("/password/forgot", data={"csrf_token": csrf, "email": NOBODY},
                         headers=_from("203.0.113.66")).status_code == 429

    other_csrf = csrf_from(other.get("/password/forgot", headers=_from("203.0.113.77")).text, "/password/forgot")
    response = other.post("/password/forgot", data={"csrf_token": other_csrf, "email": NOBODY},
                          headers=_from("203.0.113.77"))
    assert response.status_code == 200


def test_guessed_reset_links_pause_only_the_visitor_who_guessed(hosted_app):
    hosted_app.state.reset_throttle = LoginThrottle(max_failures=2)
    guess = "G" * 43  # not a reset link: each look-up is a failure (app/platform/routes/password_reset.py reset_page)
    attacker, other = tunnel_client(hosted_app), tunnel_client(hosted_app)
    for _ in range(2):
        assert attacker.get(f"/password/reset/{guess}", headers=_from("203.0.113.66")).status_code == 404
    assert attacker.get(f"/password/reset/{guess}", headers=_from("203.0.113.66")).status_code == 429
    assert other.get(f"/password/reset/{guess}", headers=_from("203.0.113.77")).status_code == 404


@pytest.fixture()
def support_app(hosted_settings):
    """A hosted app with support access switched on (the install setting SUPPORT_ACCESS)."""
    application = create_app(replace(hosted_settings, support_access=True))
    yield application
    application.state.engine.dispose()


def test_failed_support_sign_ins_pause_only_the_visitor_who_failed(support_app):
    support_app.state.support_throttle = LoginThrottle(max_failures=2)
    attacker, other = tunnel_client(support_app), tunnel_client(support_app)

    def form(page: str) -> dict[str, str]:
        return {"csrf_token": csrf_from(page, "/support/login"), "email": NOBODY, "password": WRONG, "code": ""}

    attacker_form = form(attacker.get("/support/login", headers=_from("203.0.113.66")).text)
    for _ in range(2):  # one answer for every failure (app/platform/services/support_access.py authenticate)
        assert attacker.post("/support/login", data=attacker_form,
                             headers=_from("203.0.113.66")).status_code == 400
    assert attacker.post("/support/login", data=attacker_form,
                         headers=_from("203.0.113.66")).status_code == 429

    other_form = form(other.get("/support/login", headers=_from("203.0.113.77")).text)
    assert other.post("/support/login", data=other_form, headers=_from("203.0.113.77")).status_code == 400


# ------------------------------------------------------------------ spoofing from outside
def test_spoofed_headers_from_outside_count_against_the_outside_address(hosted_app):
    client = outside_client(hosted_app)
    csrf = csrf_from(client.get("/login").text, "/login")
    statuses = []
    for n in range(1, 22):  # 21 sign-ins, each claiming a different visitor
        response = client.post("/login", data={"csrf_token": csrf, "email": NOBODY, "password": WRONG},
                               headers={"CF-Connecting-IP": f"203.0.113.{n}"})
        statuses.append(response.status_code)
    assert statuses == [200] * 20 + [429]  # all counted against the outside address: the 21st is refused

    # A real visitor through the tunnel who carries one of the spoofed addresses is not paused by them.
    victim = tunnel_client(hosted_app)
    victim_csrf = csrf_from(victim.get("/login", headers=_from("203.0.113.1")).text, "/login")
    response = victim.post("/login", data={"csrf_token": victim_csrf, "email": NOBODY, "password": WRONG},
                           headers=_from("203.0.113.1"))
    assert response.status_code == 200


# ------------------------------------------------------------------ resolve(scope)
def test_a_tunnel_header_gives_the_normalised_address(hosted_env):
    scope = _scope(TUNNEL, [(b"cf-connecting-ip", b"2001:DB8:0:0:0:0:0:1")])
    assert resolve(scope) == ("2001:db8::1", None)


def test_the_scheme_comes_from_the_tunnel_only(hosted_env):
    from_tunnel = _scope(TUNNEL, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"https")])
    assert resolve(from_tunnel) == ("203.0.113.9", "https")
    spoofed = _scope(OUTSIDE, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"https")])
    assert resolve(spoofed) == (OUTSIDE, None)


def test_an_unknown_scheme_is_ignored(hosted_env):
    scope = _scope(TUNNEL, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"gopher")])
    assert resolve(scope) == ("203.0.113.9", None)


def test_outside_hosted_mode_nothing_changes(monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    monkeypatch.setenv("TUNNEL_PEERS", TUNNEL)
    scope = _scope(TUNNEL, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"https")])
    assert resolve(scope) == (TUNNEL, None)


def test_a_header_of_46_characters_or_more_is_ignored(hosted_env):
    # Valid to ipaddress once the scope id is counted, so only the length limit refuses it.
    too_long = "2001:db8::1%" + "a" * 34
    assert len(too_long) == 46
    assert resolve(_scope(TUNNEL, [(b"cf-connecting-ip", too_long.encode())])) == (TUNNEL, None)


def test_a_non_ascii_header_value_is_ignored(hosted_env):
    scope = _scope(TUNNEL, [(b"cf-connecting-ip", "203.0.113.9\u00e9".encode("utf-8"))])
    assert resolve(scope) == (TUNNEL, None)


# ------------------------------------------------------------------ TunnelHeaders
def test_tunnel_headers_keeps_the_connection_address_in_the_scope(hosted_env):
    seen: list[dict] = []

    async def recorder(scope, receive, send):
        seen.append(scope)

    scope = _scope(TUNNEL, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"https")])
    asyncio.run(TunnelHeaders(recorder)(scope, None, None))
    [recorded] = seen
    assert recorded["state"] == {"socket_peer": TUNNEL}
    assert recorded["client"] == ("203.0.113.9", 0)
    assert recorded["scheme"] == "https"


def test_tunnel_headers_leaves_an_outside_connection_as_it_arrived(hosted_env):
    seen: list[dict] = []

    async def recorder(scope, receive, send):
        seen.append(scope)

    scope = _scope(OUTSIDE, [(b"cf-connecting-ip", b"203.0.113.9"), (b"x-forwarded-proto", b"https")])
    asyncio.run(TunnelHeaders(recorder)(scope, None, None))
    [recorded] = seen
    assert recorded["state"] == {"socket_peer": OUTSIDE}
    assert recorded["client"] == (OUTSIDE, 50000)
    assert "scheme" not in recorded


# ------------------------------------------------------------------ TUNNEL_PEERS and FORWARDED_ALLOW_IPS
def test_parse_peers_accepts_single_addresses():
    assert hosting.parse_peers("172.30.80.1, ::1") == (frozenset({"172.30.80.1", "::1"}), [])


@pytest.mark.parametrize("raw", ["172.30.80.0/24", "host.example", "*"])
def test_parse_peers_refuses_networks_names_and_wildcards(raw):
    assert hosting.parse_peers(raw) == (frozenset(), [f"TUNNEL_PEERS: {raw!r} is not a single IP address."])


@pytest.mark.parametrize("raw", ["*", "172.30.80.0/24", "172.30.80.1", "127.0.0.1,172.30.80.0/24"])
def test_forwarded_allow_ips_that_trust_the_tunnel_are_seen(raw):
    assert hosting._forwarded_trusts(raw, frozenset({"172.30.80.1"})) is True


@pytest.mark.parametrize("raw", ["127.0.0.1", "", None])
def test_forwarded_allow_ips_that_do_not_trust_the_tunnel_are_allowed(raw):
    # None means uvicorn's default, 127.0.0.1,::1, which does not contain the tunnel's address.
    assert hosting._forwarded_trusts(raw, frozenset({"172.30.80.1"})) is False
