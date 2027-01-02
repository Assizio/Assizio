"""Hosted mode (2.50.0, docs/HOSTING-READINESS-SPEC.md).

Every organisation's register runs on its own server that we look after. Hosted mode is switched on by the server's
environment (``HOSTED_MODE=on``) and by nothing else: no page, form, API or command writes it, and the app reads it
from the environment each time it is asked, so nothing an organisation's admin does inside the register can switch
it off. In hosted mode:

- the visitor's address is read from the tunnel's ``CF-Connecting-IP`` header, but only for connections that come
  from an address listed in ``TUNNEL_PEERS`` (app/platform/services/client_address.py);
- connectors and email may reach only public addresses over encrypted connections (connectors/base.py,
  app/platform/services/mail.py), and the ``ALLOW_HTTP_CONNECTORS`` setting is ignored;
- the app refuses to start without a valid encryption key that decrypts the register's stored check value
  (app/platform/services/keyring.py), with a bootstrap admin password in the environment (the first admin comes by invitation,
  ``python -m app.cli first-admin``), or with a reverse-proxy setting that would let uvicorn rewrite the visitor's
  address before the app sees the tunnel's connection.
"""
from __future__ import annotations

import ipaddress
import os

HOSTED_ENV = "HOSTED_MODE"
TUNNEL_PEERS_ENV = "TUNNEL_PEERS"
_TRUE = {"1", "true", "yes", "on"}


def hosted() -> bool:
    """True when this server runs the register as part of the hosted service. Read from the environment only."""
    return (os.environ.get(HOSTED_ENV) or "").strip().lower() in _TRUE


def parse_peers(raw: str) -> tuple[frozenset[str], list[str]]:
    """(addresses, problems) for a ``TUNNEL_PEERS`` value: a comma-separated list of single IP addresses.

    Networks, host names and wildcards are refused: the tunnel is one known process on the same server, so trusting a
    range would let anything else in that range claim any visitor address."""
    peers: set[str] = set()
    problems: list[str] = []
    for part in (raw or "").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            peers.add(str(ipaddress.ip_address(item)))
        except ValueError:
            problems.append(f"TUNNEL_PEERS: {item[:60]!r} is not a single IP address.")
    return frozenset(peers), problems


def tunnel_peers() -> frozenset[str]:
    """The addresses whose connections count as the tunnel on this server (empty when unset or not hosted)."""
    peers, _problems = parse_peers(os.environ.get(TUNNEL_PEERS_ENV, ""))
    return peers


def _forwarded_trusts(raw: str | None, peers: frozenset[str]) -> bool:
    """Whether uvicorn's FORWARDED_ALLOW_IPS (``raw``; None means uvicorn's default) trusts any tunnel peer.

    uvicorn rewrites the connection's client address from X-Forwarded-For for trusted peers before the app sees the
    request, which would hide the tunnel's own address from app/platform/services/client_address.py."""
    value = "127.0.0.1,::1" if raw is None else raw
    for part in value.split(","):
        item = part.strip()
        if not item:
            continue
        if item == "*":
            return True
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            continue
        if any(ipaddress.ip_address(peer) in network for peer in peers):
            return True
    return False


def startup_problems(settings) -> list[str]:
    """Why a hosted register must not start (empty when it may, and always empty outside hosted mode).

    The encryption key's own checks (valid key, stored check value) are in app/platform/services/keyring.py and run once the
    database is reachable."""
    if not hosted():
        return []
    problems: list[str] = []
    if not getattr(settings, "hosted", False):
        problems.append("HOSTED_MODE is on in the environment but the settings were built without it.")
    peers, peer_problems = parse_peers(os.environ.get(TUNNEL_PEERS_ENV, ""))
    problems += peer_problems
    if not peers:
        problems.append("TUNNEL_PEERS must name the address the tunnel connects from (hosted mode).")
    elif _forwarded_trusts(os.environ.get("FORWARDED_ALLOW_IPS"), peers):
        problems.append("FORWARDED_ALLOW_IPS must not include a TUNNEL_PEERS address in hosted mode: the register reads "
                        "the visitor's address from the tunnel itself.")
    if not (settings.encryption_key or "").strip():
        problems.append("ENCRYPTION_KEY must be set in hosted mode.")
    if (settings.bootstrap_admin_password or "").strip():
        problems.append("BOOTSTRAP_ADMIN_PASSWORD must not be set in hosted mode: the first admin is invited with "
                        "python -m app.cli first-admin.")
    if getattr(settings, "bootstrap_demo_data", False):
        problems.append("BOOTSTRAP_DEMO_DATA must not be enabled in hosted mode.")
    if not settings.session_https_only:
        problems.append("SESSION_HTTPS_ONLY must stay on in hosted mode.")
    return problems
