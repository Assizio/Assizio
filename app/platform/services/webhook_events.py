"""Core-safe outbound webhook event emitter (Wave 23, Item 25).

Core never imports ``ee.intelligence``. When Assizio Intelligence is enabled, it registers the
``webhooks.emit`` capability which enqueues signed outbound deliveries for matching subscriptions.
In Core-only installs or when Intelligence is disabled, ``emit`` is a clean zero-overhead no-op.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.platform import extensions


def emit(
    db: Session,
    company_id: int | None,
    event_type: str,
    data: dict[str, Any],
    *,
    event_id: str | None = None,
) -> int:
    """Emit a domain event to any subscribed outbound webhooks. Returns queued delivery count."""
    if company_id is None:
        return 0
    fn = extensions.load().capability("webhooks.emit")
    if not callable(fn):
        return 0
    return int(fn(db, company_id, event_type, data, event_id=event_id) or 0)


def emit_many(db: Session, company_id: int | None, event_type: str, events: list[dict[str, Any]]) -> int:
    """Deliver independent events from one run using one snapshot of subscriptions."""
    if company_id is None or not events:
        return 0
    fn = extensions.load().capability("webhooks.emit_many")
    if callable(fn):
        return int(fn(db, company_id, event_type, events) or 0)
    return sum(emit(db, company_id, event_type, data) for data in events)


def asset_edits(db: Session, field: str, originals: list[tuple[int, int, object]]) -> None:
    """Track SQL changes outside the ORM flush by company, asset ID and previous value."""
    if not originals:
        return
    fn = extensions.load().capability("webhooks.asset_edits")
    if not callable(fn):
        return
    fn(db, field, originals)
