"""Product usage telemetry (2.51.0, #269; docs/HOSTED-SERVICE-SPEC.md, design calls 15 to 24).

Recorded in each register's own database, read by our support accounts only (the telemetry page under /support and
``python -m app.cli telemetry-export``). No outside service.

What one event holds, and nothing else: the feature and action ids from app/platform/services/feature_catalogue.py, the time, the
person's role, the outcome (ok, denied or error), the duration in milliseconds, the app version and a pseudonymous
person id. Never contents, names, email addresses, search text, filter values, record ids, paths or addresses: the
event table has no column that could hold them, and every value written is checked against a fixed shape first.

- Off unless the server sets ``TELEMETRY=on`` and ``TELEMETRY_PERSON_KEY`` (at least 32 characters). The legitimate interests
  assessment and the privacy notice and terms wording were approved on 10 Dec 2026 (#303).
- An organisation can switch it off for itself (3.12.0, #303: "Not per person. Organisational only."): an admin
  turns it off under Settings, Backups and usage, Usage information (the audited setting ``ORGANISATION_KEY``).
  While it is off the writer drops what was queued instead of writing it, so nothing new is stored; there is no
  exclusion for one person.
- ``person_ref(user_id)``: HMAC-SHA256 of the account's id under the person key, cut to 32 hex characters. The key is
  a server setting, one per organisation, never stored in the database, so the events alone cannot be tied to anyone.
- Events are queued in memory and written in batches by a background thread with a session of its own, every few
  seconds or every ``BATCH`` events, never inside the request's own database transaction; when the queue is full,
  new events are dropped and counted rather than slowing a request.
- Unhandled errors are recorded with the feature, the version, the exception's type and the stack's file, line and
  function names only (logging_setup.frames), never the exception's message or request data.
- Raw events are kept 90 days, then rolled into daily totals kept two years (``python -m app.cli telemetry-housekeeping``,
  nightly).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func

from app import __version__
from app.logging_setup import frames
from app.models import TelemetryDaily, TelemetryError, TelemetryEvent, utcnow
from app.platform.services import feature_catalogue

log = logging.getLogger("assizio.telemetry")

RAW_DAYS = 90
DAILY_DAYS = 730
BATCH = 200
FLUSH_SECONDS = 5.0
QUEUE_MAX = 20_000
ROLES = frozenset({"staff", "viewer", "editor", "admin", "owner", "custom", "support", "anonymous", "token"})
OUTCOMES = frozenset({"ok", "denied", "error"})
_ID = re.compile(r"[a-z0-9_.]{1,80}")
_VERSION = re.compile(r"[0-9][0-9A-Za-z.+-]{0,19}")
_PERSON = re.compile(r"[0-9a-f]{32}")
ORGANISATION_KEY = "telemetry.organisation_off"  # True when the organisation has switched usage information off


def organisation_allows(db) -> bool:
    """False once an admin has switched usage information off for the organisation (#303)."""
    from app.platform.services import app_settings

    return app_settings.get(db, ORGANISATION_KEY, False) is not True


def set_organisation_choice(db, record: bool, actor: str) -> bool:
    """Switch usage information on or off for the organisation; audited. Flushes; the caller commits."""
    from app.platform.services import app_settings

    summary = ("Switched usage information on for the organisation" if record
               else "Switched usage information off for the organisation")
    return app_settings.set(db, ORGANISATION_KEY, not record, actor, summary)


def recording(db) -> bool:
    """Whether usage information is being recorded now: the server allows it and the organisation has not said no."""
    return enabled() and organisation_allows(db)


def enabled() -> bool:
    return ((os.environ.get("TELEMETRY") or "").strip().lower() in {"1", "true", "yes", "on"}
            and len(os.environ.get("TELEMETRY_PERSON_KEY") or "") >= 32)


def notice_available(settings: Any) -> bool:
    """Whether the admin Usage information tab and notice page are shown.

    On a self-hosted register with HOSTED_MODE, SUPPORT_ACCESS and TELEMETRY all off, usage
    information is never recorded and no support accounts exist to read it, so Settings shows
    plain Backups only.
    """
    from app import hosting
    from app.platform.services import support_access

    return hosting.hosted() or support_access.enabled(settings) or enabled()


def person_ref(user_id: int | None) -> str | None:
    """The keyed pseudonymous id of an account, or None (no key, no account)."""
    key = os.environ.get("TELEMETRY_PERSON_KEY") or ""
    if user_id is None or len(key) < 32:
        return None
    return hmac.new(key.encode(), f"account:{int(user_id)}".encode(), hashlib.sha256).hexdigest()[:32]


@dataclass(frozen=True)
class Event:
    at: datetime
    feature: str
    action: str
    role: str
    outcome: str
    duration_ms: int
    version: str
    person: str | None

    def valid(self) -> bool:
        """Every value has the fixed shape its column allows; anything else is never written."""
        return (bool(_ID.fullmatch(self.feature)) and bool(_ID.fullmatch(self.action))
                and self.action.startswith(self.feature + ".") and self.role in ROLES and self.outcome in OUTCOMES
                and 0 <= self.duration_ms <= 86_400_000 and bool(_VERSION.fullmatch(self.version))
                and (self.person is None or bool(_PERSON.fullmatch(self.person))))


def role_of(user) -> str:
    if user is None:
        return "anonymous"
    if getattr(user, "is_owner", False):
        return "owner"
    role = getattr(user, "role", None)
    return role if role in ROLES else "custom"


def outcome_of(status: int) -> str:
    if status >= 500:
        return "error"
    if status in (401, 403, 429):
        return "denied"
    return "ok"


class Recorder:
    """The in-memory queue and the background writer for one app."""

    def __init__(self, session_factory) -> None:
        self.session_factory = session_factory
        self.queue: deque = deque()
        self.errors: deque = deque()
        self.dropped = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -------------------------------------------------------------- recording (request threads)
    def event(self, method: str, route_path: str | None, user, status: int, duration_ms: float,
              role: str | None = None) -> None:
        if not enabled() or not route_path:
            return
        named = feature_catalogue.classify(method, route_path)
        if named is None:
            return
        feature, action = named
        item = Event(utcnow(), feature, action, role or role_of(user), outcome_of(status),
                     int(max(0, duration_ms)), __version__, person_ref(getattr(user, "id", None)))
        if not item.valid():
            return
        self._push(self.queue, item)

    def error(self, method: str, route_path: str | None, exc_info) -> None:
        if not enabled() or exc_info is None or exc_info[0] is None:
            return
        named = feature_catalogue.classify(method, route_path or "")
        if named is None:
            return
        self._push(self.errors, (utcnow(), named[0], named[1], __version__, exc_info[0].__name__[:100],
                                 frames(exc_info)))

    def _push(self, queue: deque, item) -> None:
        with self._lock:
            if len(self.queue) + len(self.errors) >= QUEUE_MAX:
                self.dropped += 1
                return
            queue.append(item)
            if len(self.queue) >= BATCH:
                self._wake.set()
        self._ensure_thread()

    # -------------------------------------------------------------- writing (background thread)
    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            with self._lock:
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(target=self._run, name="telemetry-writer", daemon=True)
                    self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(FLUSH_SECONDS)
            self._wake.clear()
            try:
                self.flush()
            except Exception:  # noqa: BLE001 - telemetry must never take the app down
                log.warning("telemetry: a batch could not be written", exc_info=True)

    def flush(self) -> int:
        """Write everything queued, in one transaction of its own. Returns the number of rows written."""
        with self._lock:
            events = list(self.queue)
            errors = list(self.errors)
            self.queue.clear()
            self.errors.clear()
        if not events and not errors:
            return 0
        with self.session_factory() as db:
            if not organisation_allows(db):  # #303: switched off by the organisation, so dropped unwritten
                return 0
            db.add_all(TelemetryEvent(at=e.at, feature=e.feature, action=e.action, role=e.role, outcome=e.outcome,
                                      duration_ms=e.duration_ms, version=e.version, person=e.person) for e in events)
            db.add_all(TelemetryError(at=at, feature=f, action=a, version=v, error_type=t, stack=s)
                       for at, f, a, v, t, s in errors)
            db.commit()
        return len(events) + len(errors)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()


# ------------------------------------------------------------------ retention
def housekeeping(db, today: date | None = None) -> tuple[int, int, int]:
    """Roll raw events older than RAW_DAYS into daily totals and delete them; delete daily totals older than
    DAILY_DAYS and errors older than RAW_DAYS. Returns (events rolled up, daily rows deleted, errors deleted). Flushes."""
    today = today or utcnow().date()
    cutoff = datetime.combine(today - timedelta(days=RAW_DAYS), datetime.min.time())
    day = func.date(TelemetryEvent.at)
    rows = (db.query(day, TelemetryEvent.feature, TelemetryEvent.action, TelemetryEvent.role, TelemetryEvent.outcome,
                     TelemetryEvent.version, func.count(), func.coalesce(func.sum(TelemetryEvent.duration_ms), 0),
                     func.coalesce(func.max(TelemetryEvent.duration_ms), 0),
                     func.count(func.distinct(TelemetryEvent.person)))
            .filter(TelemetryEvent.at < cutoff)
            .group_by(day, TelemetryEvent.feature, TelemetryEvent.action, TelemetryEvent.role, TelemetryEvent.outcome,
                      TelemetryEvent.version).all())
    rolled = 0
    for d, feature, action, role, outcome, version, count, total, peak, people in rows:
        existing = (db.query(TelemetryDaily).filter_by(day=d, feature=feature, action=action, role=role,
                                                       outcome=outcome, version=version).one_or_none())
        if existing is None:
            db.add(TelemetryDaily(day=d, feature=feature, action=action, role=role, outcome=outcome, version=version,
                                  count=count, total_ms=total, max_ms=peak, people=people))
        else:
            existing.count += count
            existing.total_ms += total
            existing.max_ms = max(existing.max_ms, peak)
            existing.people = max(existing.people, people)
        rolled += count
    db.flush()
    db.query(TelemetryEvent).filter(TelemetryEvent.at < cutoff).delete(synchronize_session=False)
    daily_gone = db.query(TelemetryDaily).filter(TelemetryDaily.day < today - timedelta(days=DAILY_DAYS)).delete(
        synchronize_session=False)
    errors_gone = db.query(TelemetryError).filter(TelemetryError.at < cutoff).delete(synchronize_session=False)
    db.flush()
    return rolled, daily_gone, errors_gone


class TelemetryMiddleware:
    """Pure ASGI middleware: one event per request once the response has started, from the route's pattern, the
    person on ``request.state.user`` (set by the role dependencies) and the status; an unhandled error is recorded and
    raised on. Nothing from the request itself (path, query, headers, body) is read."""

    QUIET_PREFIXES = ("/static/",)

    def __init__(self, app, recorder_of) -> None:
        self.app = app
        self.recorder_of = recorder_of

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not enabled() or scope.get("path", "").startswith(self.QUIET_PREFIXES):
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = {"code": 500}

        async def watch(message):
            if message.get("type") == "http.response.start":
                status["code"] = message.get("status", 500)
            await send(message)

        recorder = self.recorder_of(scope)
        try:
            await self.app(scope, receive, watch)
        except Exception:
            import sys

            route, state, role = self._who(scope)
            recorder.error(scope.get("method", "GET"), route, sys.exc_info())
            recorder.event(scope.get("method", "GET"), route, state.get("user"), 500,
                           (time.perf_counter() - started) * 1000, role=role)
            raise
        route, state, role = self._who(scope)
        recorder.event(scope.get("method", "GET"), route, state.get("user"), status["code"],
                       (time.perf_counter() - started) * 1000, role=role)

    @staticmethod
    def _who(scope) -> tuple[str | None, dict, str | None]:
        """The route pattern, the request state, and the role when it is not the person's own: support pages are
        recorded as support and API token calls as token, on the normal and the error path alike."""
        route = getattr(scope.get("route"), "path", None)
        state = scope.get("state") or {}
        role = "support" if route and route.startswith("/support") else ("token" if state.get("api_token") else None)
        return route, state, role
