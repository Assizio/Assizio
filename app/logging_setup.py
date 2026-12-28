"""Logging (2.50.0, #110; docs/HOSTING-READINESS-SPEC.md, design calls 20 to 23).

Every process (the web app and each ``app.cli`` job) writes one JSON object per line to standard output, which the
container runtime hands to the server's journal (kept 30 days on the server; no outside log service). Each line holds:
``time`` (UTC, ISO 8601), ``level``, ``logger``, ``org`` (the server's ORGANISATION_LABEL), ``request_id`` (set for
the length of a web request), ``route`` (the route's path pattern, such as ``/assets/{asset_id}``, never the real path),
``duration_ms`` (request lines), ``job`` (job lines) and ``message``.

What never reaches a line: request bodies, query strings, headers, cookies, visitor addresses, secrets and personal
data. A security event (app/platform/services/security_events.py, 3.7.0) adds ``event``, ``family``, ``reason`` and
``subject`` (a stored object's type and ID); never the visitor's address, a token, a key or a password. The message passes through ``scrub()``, which masks email addresses, anything that looks like a token or key
(long runs of letters, digits and url-safe symbols), URLs' query strings, and IP addresses. An exception is written as
its type and the stack's file, line and function names only: the exception's own text can carry SQL parameters or a
vendor's answer, so it is left out.
"""
from __future__ import annotations

import contextvars
import ipaddress
import json
import logging
import re
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any

REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")
JOB: contextvars.ContextVar[str] = contextvars.ContextVar("job", default="")

_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TOKEN = re.compile(r"[A-Za-z0-9_\-+/=]{24,}")
_QUERY = re.compile(r"(https?://[^\s?#]+)\?[^\s]*")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6 = re.compile(r"[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*(?:%[0-9A-Za-z]+)?")
_PATH_ID = re.compile(r"(/(?:invite|password/reset|support/reports|api/v1/[a-z-]+)/)[^\s/?#]+")
MAX_MESSAGE = 2000


def _mask_ipv6(match: re.Match) -> str:
    """Mask a run of hex digits and colons only when it really is an IPv6 address (any compressed form), so times
    such as 21:47:31 stay as they are."""
    token = match.group(0)
    try:
        ipaddress.ip_address(token.split("%", 1)[0])
    except ValueError:
        return token
    return "<address>"


def scrub(text: str) -> str:
    """Mask personal data and anything secret-looking in a log message."""
    text = str(text)
    text = _QUERY.sub(r"\1?<query>", text)
    text = _PATH_ID.sub(r"\1<id>", text)
    text = _EMAIL.sub("<email>", text)
    text = _TOKEN.sub("<hidden>", text)
    text = _IPV6.sub(_mask_ipv6, text)
    text = _IPV4.sub("<address>", text)
    return text[:MAX_MESSAGE]


def frames(exc_info) -> list[str]:
    """``file:line function`` for each frame of an exception, without its message or local values."""
    if not exc_info or exc_info[0] is None:
        return []
    out = []
    for frame in traceback.extract_tb(exc_info[2])[-20:]:
        name = frame.filename.replace("\\", "/")
        marker = name.rfind("/app/")
        name = name[marker + 1:] if marker != -1 else name.rsplit("/", 1)[-1]
        out.append(f"{name}:{frame.lineno} {frame.name}")
    return out


class JsonFormatter(logging.Formatter):
    """One JSON object per record (see the module docstring)."""

    def __init__(self, organisation: str = "") -> None:
        super().__init__()
        self.organisation = organisation

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad format string must not lose the line
            message = str(record.msg)
        line: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "org": self.organisation,
            "message": scrub(message),
        }
        request_id = REQUEST_ID.get()
        if request_id:
            line["request_id"] = request_id
        job = JOB.get()
        if job:
            line["job"] = job
        for key in ("route", "method", "status", "duration_ms", "outcome", "event", "family", "reason", "subject"):
            value = getattr(record, key, None)
            if value is not None:
                line[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            line["error"] = record.exc_info[0].__name__
            line["stack"] = frames(record.exc_info)
        return json.dumps(line, ensure_ascii=False, separators=(",", ":"))


_HANDLER_MARK = "_assizio_json"


def configure(organisation: str = "", level: int = logging.INFO, stream=None) -> None:
    """Send every logger's records through one JSON handler on standard output (idempotent).

    uvicorn's own access log is silenced: it prints the visitor's address and the full path with its query string.
    The app writes its own request line instead (RequestLog)."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stdout)
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(JsonFormatter(organisation))
    root.addHandler(handler)
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers = []
    access.propagate = False
    access.disabled = True


def new_request_id() -> str:
    return uuid.uuid4().hex


request_log = logging.getLogger("assizio.request")


class RequestLog:
    """Pure ASGI middleware: a request id for every request (also sent back as X-Request-ID) and one log line when it
    ends, with the route's pattern, the status and the time taken. Health checks are not logged."""

    QUIET = {"/healthz", "/readyz"}

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = new_request_id()
        token = REQUEST_ID.set(request_id)
        started = time.perf_counter()
        status_holder = {"status": 500}

        async def send_with_id(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = message.get("status", 500)
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", request_id.encode()))
                message = dict(message, headers=headers)
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            path = scope.get("path", "")
            if path not in self.QUIET:
                route = scope.get("route")
                pattern = getattr(route, "path", None) or ("/static" if path.startswith("/static/") else "<unmatched>")
                request_log.info("request", extra={
                    "route": pattern, "method": scope.get("method", ""), "status": status_holder["status"],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1)})
            REQUEST_ID.reset(token)
