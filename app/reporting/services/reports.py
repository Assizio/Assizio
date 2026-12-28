"""Dashboard and report query functions (pure reads)."""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import false, func
from sqlalchemy.orm import Session, selectinload

from app import constants
from app.models import Asset, Contract
from app.register.services import categories
from app.register.services import classification
from app.reporting.services import metrics
from app.models import today_utc

_EXPIRING_FIELDS = ("warranty_end", "support_end", "end_of_life", "next_review")


def dashboard_metrics(db: Session, today: date | None = None, *, types=None, scope=None) -> dict:
    """All dashboard counts plus the category, stage and classification breakdowns.

    3.14.0 (#576): the counts are the shared metric definitions (app/reporting/services/metrics.py), worked out in one
    statement per record type through ``db`` (so within the viewer's tag limit). ``types`` (the viewer's record types,
    report_engine.Viewer.types) leaves out the counts of a record type the viewer may not see, and the asset
    breakdowns without "assets"; None keeps every one (Home filters its own tiles)."""
    today = today or today_utc()
    keys = metrics.allowed_keys(types)
    result: dict = dict(metrics.counts(db, today, keys, scope=scope))
    if types is not None and "assets" not in types:
        return result
    visible = scope.asset_clause() if scope is not None else True
    active = metrics.active_clause() & visible

    rows = (
        db.query(Asset.category, func.count(Asset.id))
        .filter(active)
        .group_by(Asset.category)
        .order_by(func.count(Asset.id).desc(), Asset.category)
        .all()
    )
    registry = categories.registry(db)
    result["by_category"] = [
        # An unknown category (from an import or an old database) is shown under its own key.
        (key, registry.label(key), count)
        for key, count in rows
    ]

    stage_counts = dict(
        db.query(Asset.lifecycle_stage, func.count(Asset.id)).filter(visible).group_by(Asset.lifecycle_stage).all()
    )
    result["by_stage"] = [
        (key, label, stage_counts.get(key, 0)) for key, label in constants.LIFECYCLE_STAGES.items()
    ]

    classification_rows = (
        db.query(Asset.classification, func.count(Asset.id))
        .filter(active)
        .group_by(Asset.classification)
        .all()
    )
    result["by_classification"] = _classification_breakdown(db, classification_rows)
    return result


def _classification_breakdown(db: Session, rows: list) -> list[tuple[str, int]]:
    """(label, count) in level-rank order: listed levels first, stray values alphabetically, blanks last.

    Blank and NULL classifications are labelled "Unclassified", or "No classification" when
    an admin has named a level "Unclassified" (some schemes do), so the two never merge.
    """
    rank = classification.rank_order(db)
    blank_label = "No classification" if "unclassified" in {name.lower() for name in rank} else "Unclassified"
    counts: dict[str, int] = {}
    blank = 0
    for value, count in rows:
        if value in (None, ""):
            blank += count
        else:
            counts[value] = counts.get(value, 0) + count
    levels = [(name, counts[name]) for name in sorted(rank, key=lambda name: rank[name]) if counts.get(name, 0) > 0]
    stray = sorted((label, count) for label, count in counts.items() if label not in rank)
    return levels + stray + ([(blank_label, blank)] if blank else [])


def expiring_assets(db: Session, field: str, days: int, today: date | None = None,
                    *, limit: int | None = None) -> list[Asset]:
    """Active assets whose `field` date is at or before today+days (past included), oldest first."""
    if field not in _EXPIRING_FIELDS:
        raise ValueError(field)
    today = today or today_utc()
    column = getattr(Asset, field)
    query = db.query(Asset).filter(metrics.deadline_window_clause(column, days, today))
    if limit is not None:
        # Home merges in Python. Match its string ordering even on a locale-aware database.
        return query.order_by(column, Asset.asset_tag.collate("C"), Asset.id).limit(limit).all()
    return query.order_by(column, Asset.asset_tag).all()


def upcoming_renewals(db: Session, days: int, today: date | None = None,
                      *, limit: int | None = None) -> list[Contract]:
    """Open contracts ending at or before today+days (overdue included), earliest first."""
    today = today or today_utc()
    query = (
        db.query(Contract)
        .filter(metrics.renewal_window_clause(days, today))
        .order_by(Contract.end_date, Contract.name, Contract.id)
    )
    if limit is not None:
        return query.limit(limit).all()
    return query.options(selectinload(Contract.owner), selectinload(Contract.supplier)).all()


def renewal_notice_date(contract: Contract) -> date | None:
    """end_date minus notice_days, or None when either is unset (or the maths overflows)."""
    if contract.end_date is None or contract.notice_days is None:
        return None
    try:
        return contract.end_date - timedelta(days=contract.notice_days)
    except OverflowError:
        # A pre-validation row (notice_days above 3650 predates the form cap) cannot
        # produce a notice date; the pages must still render.
        return None


from dataclasses import dataclass as _dataclass  # noqa: E402
from typing import Any as _Any  # noqa: E402


# Each kind of record Home, the metrics API and reports may show -> the permissions area it needs. The report builder's
# field registry (Assizio Intelligence) lists the same kinds; ee/tests/test_report_engine.py keeps the two equal.
RECORD_AREAS: dict[str, str] = {
    "assets": "assets", "software": "assets", "people": "people", "teams": "people", "contracts": "contracts",
    "licences": "licences", "suppliers": "suppliers", "requests": "requests", "sites": "sites", "apps": "apps",
    "gaps": "assets",
}


def in_company(column, company_id: int | None):
    """``column`` is the viewer's company. No company (an unallocated service account) means no rows."""
    return false() if company_id is None else column == company_id


@_dataclass(frozen=True)
class Viewer:
    user: _Any
    types: frozenset[str]           # record types the viewer may report on
    edit_areas: frozenset[str]      # areas the viewer may edit (for editor_only fields)
    asset_clause: _Any              # SQL every asset load passes through
    limited: bool                   # a tag limit (or own-items scope) narrows assets
    software_filters: tuple = ()
    company_id: int | None = None   # the company whose records are shown; None shows none
    any_person: bool = False        # an Owner, who may open people of every company


def viewer_for(db, user) -> Viewer:
    """The report scope of a signed-in person. Staff and anyone not a register user get nothing."""
    from sqlalchemy import and_

    from app.platform.services import companies, permissions
    from app.register.services.search_scope import LEVEL_REGISTER, scope_for

    scope = scope_for(user)
    if scope.level != LEVEL_REGISTER or getattr(user, "role", None) == "staff":
        return Viewer(user, frozenset(), frozenset(), None, True)
    types = frozenset(key for key, area in RECORD_AREAS.items() if permissions.can(db, user, area, "view"))
    edit_areas = frozenset(area for area in RECORD_AREAS.values() if permissions.can(db, user, area, "edit"))
    company_id = companies.own_company(db, user)
    clause = and_(scope.asset_clause(), in_company(Asset.company_id, company_id))  # an Owner too
    return Viewer(
        user,
        types,
        edit_areas,
        clause,
        bool(scope.tag_limit),
        company_id=company_id,
        any_person=companies.may_switch(user),
    )
