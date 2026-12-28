"""Audit log page: a filterable, paginated, newest-first list of AuditEvent rows."""
from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import false
from sqlalchemy.orm import Query as OrmQuery, Session
from starlette.responses import Response

from app.models import AuditEvent, User
from app.deps import get_db, user_dep
from app.platform.services import admin_lists, audit_scope
from app.templating import render

router = APIRouter()

PERSON_TYPES = ("user", "person")  # #149: one account, two entity type names in the log
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_day(raw: str | None) -> date | None:
    """Parse a YYYY-MM-DD form value; anything invalid is ignored (returns None)."""
    if not raw:
        return None
    raw = raw.strip()
    if not _DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _audit_query(
    db: Session,
    user: User,
    entity_type: str | None,
    actor: str | None,
    action: str | None,
    from_raw: str | None,
    to_raw: str | None,
) -> OrmQuery[AuditEvent]:
    """Build the filtered, newest-first AuditEvent query, within the reader's company (#851). Everything on the page
    (search, sorting, the total) starts from it."""
    query = db.query(AuditEvent)
    theirs = audit_scope.clause(db, user)
    if theirs is not None:
        query = query.filter(theirs)
    entity_type = entity_type.strip() if entity_type else ""
    actor = actor.strip() if actor else ""
    action = action.strip() if action else ""
    if entity_type.lower() in PERSON_TYPES:
        # #149: a person's changes are recorded as "user" from Settings and as "person" from People; both are the
        # same account (users.id), so either word finds the whole history.
        query = query.filter(AuditEvent.entity_type.in_(PERSON_TYPES))
    elif entity_type:
        query = query.filter(AuditEvent.entity_type == entity_type)
    if actor:
        query = query.filter(AuditEvent.actor.icontains(actor, autoescape=True))  # #1009: %, _ and \ are literal
    if action:
        query = query.filter(AuditEvent.action == action)
    start = _parse_day(from_raw)
    if start is not None:
        query = query.filter(AuditEvent.at >= datetime.combine(start, time.min))
    end = _parse_day(to_raw)
    if end is not None:
        # "to" is inclusive of the whole day.
        query = query.filter(AuditEvent.at <= datetime.combine(end, time.max))
    return query.order_by(AuditEvent.at.desc(), AuditEvent.id.desc())


@router.get("/audit")
def audit_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    resolved, options = admin_lists.settings(db, user, "audit", "/audit", request.query_params)
    entity_type, actor, action = (resolved.get(k) for k in ("entity_type", "actor", "action"))
    from_date, to_date = resolved.get("from"), resolved.get("to")
    # A date filter that cannot be applied must not quietly widen the results: an auditor
    # would read the full history as the period they asked for.
    date_errors: list[str] = []
    for raw, label in ((from_date, "From"), (to_date, "To")):
        if raw and raw.strip() and _parse_day(raw) is None:
            date_errors.append(f"{label} date must be a real date in YYYY-MM-DD format.")
    start, end = _parse_day(from_date), _parse_day(to_date)
    if start and end and end < start:
        date_errors.append("To date is before the From date.")
    query = _audit_query(db, user, entity_type, actor, action, from_date, to_date)
    if date_errors:
        query = query.filter(false())
    events, listing = admin_lists.audit_page(query, resolved, options)
    params: dict[str, Any] = {
        "entity_type": entity_type.strip() if entity_type else "",
        "actor": actor.strip() if actor else "",
        "action": action.strip() if action else "",
        "from": from_date.strip() if from_date else "",
        "to": to_date.strip() if to_date else "",
    }

    return render(
        request,
        "audit.html",
        nav="audit",
        resolved=resolved,
        events=events,
        **listing,
        date_errors=date_errors,
        **params,
    )
