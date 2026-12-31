"""Home's suggestion counts and priority preview — powered by unified stored Suggestion rows (Wave 17, Item 15)."""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy.orm import Session

from app.collaboration.services import inbox_view, suggestion_rules, suggestions
from app.models import Suggestion as StoredSuggestion, User, utcnow


def preview(db: Session, user: User, today: date, limit: int, *, now: datetime | None = None):
    """Return counts by rule_key and up to ``limit`` most urgent stored deterministic findings visible to ``user``.

    Honours tag limits, #1009 related-record withholding, work filters, and module entitlements.
    """
    now = now or utcnow()
    if user is None or not getattr(user, "is_active", False) or getattr(user, "role", None) in (None, "staff"):
        return {}, []
    work_filter_active = bool(db.info.get("work_filter_active"))
    totals: dict[str, int] = {}
    urgent_rows: list[StoredSuggestion] = []
    for row in inbox_view.fetch(db, user, today, now, ai=False, open_only=True, stream=True):
        if work_filter_active and row.entity_type not in {"asset", "certificate"}:
            continue
        totals[row.rule_key] = totals.get(row.rule_key, 0) + 1
        if len(urgent_rows) < limit:
            urgent_rows.append(row)
    withheld = inbox_view.withheld_row_ids(db, user, urgent_rows)
    urgent = [suggestions._stored_to_summary(r, withheld=r.id in withheld) for r in urgent_rows]
    return totals, urgent


def rule_labels(totals: dict[str, int]) -> list[dict]:
    """Ordered list of ``{key, label, count}`` for Home's Suggestions panel."""
    return [
        {"key": key, "label": suggestion_rules.rule_label(key), "count": count}
        for key, count in sorted(totals.items(), key=lambda kv: (-kv[1], suggestion_rules.rule_label(kv[0])))
        if count
    ]
