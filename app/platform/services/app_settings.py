"""Instance-wide settings stored in the app_settings table, with an audit event per change."""

from __future__ import annotations

import copy
from typing import Any

from sqlalchemy.orm import Session

from app.models import AppSetting, utcnow
from app.platform.services import audit

MAX_KEY_LENGTH = 100


def _check_key(key: str) -> None:
    """Keys are short code-defined names, never user input; refuse anything else loudly."""
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
        raise ValueError(f"bad setting key: {key!r}")


def get(db: Session, key: str, default: Any = None) -> Any:
    """The stored value for `key` (a deep copy, safe to mutate), or `default` when unset or null."""
    _check_key(key)
    row = db.get(AppSetting, key)
    if row is None or row.value is None:
        return default
    return copy.deepcopy(row.value)


def set(  # noqa: A001 - the spec names this service's API get/set
    db: Session,
    key: str,
    value: Any,
    actor: str,
    summary: str | None = None,
) -> bool:
    """Store `value` under `key` and audit it (entity_type "settings"). Flushes; the caller commits.

    Returns False and writes nothing when the value is unchanged, so a save without edits
    leaves no audit entry. Dict values are audited field by field.
    """
    _check_key(key)
    row = db.get(AppSetting, key)
    old = None if row is None else row.value
    if old == value:
        return False
    if isinstance(old, dict) or isinstance(value, dict):
        changes = audit.diff(old if isinstance(old, dict) else {}, value if isinstance(value, dict) else {})
    else:
        changes = {key: [old, value]}
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = copy.deepcopy(value)
    row.updated_at = utcnow()
    row.updated_by = actor[:254]
    audit.record(db, actor, "update", "settings", None, (summary or f"Changed setting {key}")[:500], changes)
    db.flush()
    return True
