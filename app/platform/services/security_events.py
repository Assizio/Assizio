"""Security events (3.7.0, issue #492; docs/AI-ACCESS-SPEC.md "Security events").

One shared helper for what the register notices about its own doors: a bad bearer token on the API, MCP, collector or
Exchange worker routes, an account lockout, an Exchange key claim, a throttled sign-in or MCP call.

``record`` always writes one structured warning line (logger ``assizio.security``, fields ``event``, ``family``,
``reason`` and ``subject``; never the visitor's address, docs/HOSTING-READINESS-SPEC.md call 21). When the object concerned is known (a stored API token, collector, assistant
grant or person) it also writes an audit row through ``audit.record``, so the Audit log page shows it. An unknown
token has no object: it is a log line only, never an audit row, and so is the sign-in throttle, so a stranger cannot
fill the audit table.

A secret never appears in either place: not the token, key or password, and not a fingerprint of an unknown one. A known
object is named by its stored ID. A repeated refusal for the same object writes one audit row per ``AUDIT_ONCE_MINUTES``
(the log line is written every time), so a revoked token tried in a loop cannot fill the table either.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta

from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.platform.models import utcnow
from app.platform.services import audit

log = logging.getLogger("assizio.security")

# The route families.
API, MCP, COLLECTOR, WORKER, SIGN_IN = "api", "mcp", "collector", "exchange worker", "sign-in"

ACTOR_UNAUTHENTICATED = "unauthenticated client"
ACTOR_SYSTEM = "system"
ACTOR_WORKER = "exchange worker"
AUDIT_ONCE_MINUTES = 15


def known_object(db: Session, family: str, token: str) -> tuple[str | None, int | None]:
    """(entity type, ID) of the stored object a presented bearer token belongs to, even when it is no longer usable
    (revoked, expired, retired), or (None, None) for a token the register has never issued. The token is only hashed
    for the lookup; nothing about it is kept."""
    from app.models import ApiToken, Collector, hash_token
    from app.platform import extensions

    if not token or len(token) > 200:
        return None, None
    if family == COLLECTOR:
        hash_fn = extensions.load().capability("collectors.hash_secret")
        if not callable(hash_fn):
            return None, None
        digest = hash_fn(token)
        row = db.query(Collector.id).filter((Collector.token_sha256 == digest)
                                            | (Collector.old_token_sha256 == digest)).first()
        return ("collector", row.id) if row else (None, None)
    if family == MCP:
        mcp_lookup = extensions.load().capability("ai.known_mcp_token")
        if mcp_lookup is not None:
            found = mcp_lookup(db, token)
            if found is not None:
                return found
    if family in (API, MCP):
        row = db.query(ApiToken.id).filter(ApiToken.token_sha256 == hash_token(token)).first()
        return ("api_token", row.id) if row else (None, None)
    return None, None


def record(
    db: Session | None,
    event: str,
    *,
    family: str,
    reason: str,
    actor: str = ACTOR_SYSTEM,
    entity_type: str | None = None,
    entity_id: int | None = None,
    summary: str | None = None,
    once: bool = False,
) -> AuditEvent | None:
    """Log one security event and, for a known object, add its audit row (flushed, not committed: the caller commits).

    ``event`` is also the audit action, so keep it short (40 characters at most). ``reason`` is a fixed phrase, never
    anything the visitor sent. With ``once`` the audit row is skipped when the
    same event for the same object was already audited in the last ``AUDIT_ONCE_MINUTES``."""
    known = entity_type is not None and entity_id is not None
    extra = {"event": event, "family": family, "reason": reason}
    if known:
        extra["subject"] = f"{entity_type} {entity_id}"
    log.warning("security event: %s", event, extra=extra)
    if db is None or entity_type is None or entity_id is None:
        return None
    if once:
        since = utcnow() - timedelta(minutes=AUDIT_ONCE_MINUTES)
        if db.query(AuditEvent.id).filter(AuditEvent.action == event, AuditEvent.entity_type == entity_type,
                                          AuditEvent.entity_id == entity_id, AuditEvent.at >= since).first():
            return None
    return audit.record(db, actor, event, entity_type, entity_id, summary or f"{family}: {reason}")


def refuse_bearer(db: Session | None, family: str, reason: str, token: str | None = None) -> None:
    """Record a refused bearer token and commit the audit row. Call it just before answering 401 or 403. ``token`` is
    only looked up (to find its stored object), never logged."""
    entity_type, entity_id = known_object(db, family, token) if db is not None and token else (None, None)
    record(db, "bearer_refused", family=family, reason=reason, actor=ACTOR_UNAUTHENTICATED, entity_type=entity_type,
           entity_id=entity_id, once=True, summary=f"A {family} request was refused: {reason}")
    if db is not None:
        db.commit()


ACTOR_UNKNOWN_SIGN_IN = "unknown sign-in"
_ADDRESS_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def typed_actor(typed: str, db: Session | None = None) -> str:
    """The audit actor for a failed sign-in: the address only when it matches an existing User in ``db``
    (or is address-shaped when no session is supplied), else a fixed placeholder (#1064 / F076).
    The box may hold an email-shaped password pasted into the wrong place, which must never reach audit_events."""
    value = (typed or "").strip().lower()
    if len(value) <= 254 and _ADDRESS_SHAPE.match(value):
        if db is None:
            return value
        from app.models import User

        if db.query(User.id).filter(User.email == value).first() is not None:
            return value
    return ACTOR_UNKNOWN_SIGN_IN
