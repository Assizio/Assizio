"""Audit trail helpers: append-only event rows and field diffs."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import AuditEvent


def record(
    db: Session,
    actor: str,
    action: str,
    entity_type: str,
    entity_id: int | None,
    summary: str,
    changes: dict | None = None,
) -> AuditEvent:
    """Add an AuditEvent (flushed, not committed; the caller commits)."""
    event = AuditEvent(
        actor=actor[:254] if actor else actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        summary=summary[:500] if summary else summary,  # the column holds 500: a long list must not block the save (#380)
        changes=changes,
    )
    db.add(event)
    db.flush()
    return event


def seal(db: Session, **kwargs) -> int:
    """Seal the audit rows not yet in the hash chain; commits (#541, app/platform/services/audit_chain.py)."""
    from app.platform.services import audit_chain

    return audit_chain.seal(db, **kwargs)


def _as_storable(value) -> object:
    """Dates and datetimes become ISO strings so stored diffs stay plain text."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):  # exact money (2.14.0): kept exact as text, "0.10"
        return str(value)
    return value


def diff(old: dict, new: dict) -> dict[str, list]:
    """{field: [old, new]} for keys whose values differ; dates as ISO strings."""
    out: dict[str, list] = {}
    for key in set(old) | set(new):
        old_value = _as_storable(old.get(key))
        new_value = _as_storable(new.get(key))
        if old_value != new_value:
            out[key] = [old_value, new_value]
    return out
