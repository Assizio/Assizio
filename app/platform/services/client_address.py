"""The visitor's address (2.50.0, #107; docs/HOSTING-READINESS-SPEC.md, design calls 1 to 3).

``visitor_address(request)`` is the one place the register asks who is connecting: the sign-in, code-step, reset and
support throttles key on it. It returns the connection's address, except in hosted mode, where a connection that comes
from the tunnel on the same server (an address listed in ``TUNNEL_PEERS``) carries the visitor's address in the
``CF-Connecting-IP`` header. The header is believed only from those addresses and only when it holds exactly one IP
address; from anywhere else, or when malformed, it is ignored and the connection's own address is used.

``throttle_address(request)`` is what the throttles key on (3.6.1, #485): the same address, except that an IPv6 address
counts as its /64 prefix (one household or hosting allocation is one visitor, however many addresses it rotates through)
and an IPv4-mapped IPv6 address counts as the IPv4 address. Logs and audit records keep using ``visitor_address``.

``TunnelHeaders`` is the pure ASGI middleware that applies the same rule once per request, before anything else runs:
for a tunnel connection it puts the visitor's address in the scope's client (so every later reader agrees) and takes
the scheme from ``X-Forwarded-Proto`` (http or https only), and it keeps the connection's own address in
``scope["state"]["socket_peer"]``. Outside hosted mode it does nothing: uvicorn's own ``FORWARDED_ALLOW_IPS`` handling
stays as it was.
"""
from __future__ import annotations

import ipaddress

from fastapi import Request

from app import hosting

UNKNOWN = "unknown"
HEADER = b"cf-connecting-ip"
PROTO_HEADER = b"x-forwarded-proto"


def parse_ip(value: str | bytes | None) -> str | None:
    """The address in a header value, normalised, or None unless it is exactly one IP address."""
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    value = value.strip()
    if not value or len(value) > 45 or "," in value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _header(scope, name: bytes) -> bytes | None:
    values = [v for k, v in scope.get("headers") or [] if k == name]
    return values[0] if len(values) == 1 else None  # two copies of the header: believe neither


def resolve(scope) -> tuple[str, str | None]:
    """(visitor address, scheme to use or None) for an ASGI scope under the hosted rule."""
    client = scope.get("client")
    peer = client[0] if client else UNKNOWN
    if not hosting.hosted():
        return peer, None
    if peer not in hosting.tunnel_peers():
        return peer, None
    visitor = parse_ip(_header(scope, HEADER)) or peer
    proto = _header(scope, PROTO_HEADER)
    scheme = proto.decode("latin-1").strip().lower() if proto else None
    return visitor, scheme if scheme in ("http", "https") else None


class TunnelHeaders:
    """Apply the hosted visitor-address rule to every HTTP request (see the module docstring)."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and hosting.hosted():
            client = scope.get("client")
            scope.setdefault("state", {})["socket_peer"] = client[0] if client else UNKNOWN
            visitor, scheme = resolve(scope)
            if client and visitor != client[0]:
                scope["client"] = (visitor, 0)
            if scheme:
                scope["scheme"] = scheme
        await self.app(scope, receive, send)


def throttle_key(address: str) -> str:
    """The key a throttle counts this address under: IPv4 as it is, IPv4-mapped IPv6 as IPv4, other IPv6 as its /64."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def throttle_address(request: Request) -> str:
    """The visitor's address bucketed for a throttle (see ``throttle_key``)."""
    return throttle_key(visitor_address(request))


def visitor_address(request: Request) -> str:
    """The visitor's address for throttles and logs. TunnelHeaders has already applied the hosted rule to the scope;
    resolving again here keeps the answer right for an app built without the middleware (tests, tools)."""
    state = request.scope.get("state") or {}
    if "socket_peer" in state:
        return request.client.host if request.client else UNKNOWN
    visitor, _scheme = resolve(request.scope)
    return visitor
