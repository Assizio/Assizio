"""Single-query KPI facet strip for the Asset list (DDR-029, #961).

All facet totals are computed in one bounded SQL aggregate query inside the viewer's
``SearchScope`` and current non-facet filters, so clicking any tile opens the exact
population shown on the tile across unrestricted, viewer, and tag-limited roles.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import func

from app.models import Asset, AssetDailyFact
from app.register.services import asset_filters, assets as asset_service
from app.reporting.services import metrics

FACET_FILTERS = frozenset({"coverage_gap", "critical_vulns", "unconfirmed_owner", "eos_software"})
SECURITY_TOOLS = frozenset({"defender", "tenable", "intune", "configmgr", "vcenter", "azure"})


def _delta_text(delta: int | None) -> str:
    if delta is None or delta == 0:
        return ""
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta} this week"


def _weekly_deltas(db, scope, today: date) -> dict[str, int]:
    """Optional 7-day drift deltas from AssetDailyFact scoped strictly to the viewer's visible assets."""
    if scope is None:
        return {}
    week_ago = today - timedelta(days=7)
    rows = (
        db.query(
            AssetDailyFact.day,
            func.count(AssetDailyFact.asset_id).filter(AssetDailyFact.active.is_(True)).label("active"),
            func.count(AssetDailyFact.asset_id).filter(AssetDailyFact.critical > 0).label("critical"),
        )
        .join(Asset, Asset.id == AssetDailyFact.asset_id)
        .filter(scope.asset_clause(), AssetDailyFact.day.in_((today, week_ago)))
        .group_by(AssetDailyFact.day)
        .all()
    )
    by_day = {row.day: row for row in rows}
    if today not in by_day or week_ago not in by_day:
        return {}
    now_row, old_row = by_day[today], by_day[week_ago]
    return {
        "active": int(now_row.active or 0) - int(old_row.active or 0),
        "critical_vulns": int(now_row.critical or 0) - int(old_row.critical or 0),
    }


def build(
    db,
    flt: asset_filters.AssetFilter,
    scope,
    keep_pairs: list[tuple[str, str]],
    today: date,
    enabled_tools: set[str],
) -> list[dict[str, Any]]:
    """Return 2 to 5 clickable posture tiles for ``/assets`` from one SQL aggregate query."""
    # Strip only facet-controlled stage/filter keys so sibling facets stay visible while preserving q, category, expr, etc.
    kept_named = tuple(name for name in flt.named if name not in FACET_FILTERS)
    stage_is_active = set(flt.stage) == set(metrics.ACTIVE_STAGES) and len(flt.stage) == len(metrics.ACTIVE_STAGES)
    base_flt = replace(
        flt,
        stage=() if stage_is_active else flt.stage,
        named=kept_named,
    )
    base_query = asset_filters.apply(scope.restrict("asset", db.query(Asset)), base_flt, db, today)

    show_gaps = len(enabled_tools) >= 2
    show_sec = bool(enabled_tools & SECURITY_TOOLS)

    active_cl = metrics.active_clause()
    unconfirmed_cl = asset_service.filter_clause("unconfirmed_owner", today)
    cols = [
        func.count(Asset.id).label("all_rows"),
        func.count(Asset.id).filter(active_cl).label("active"),
        func.count(Asset.id).filter(unconfirmed_cl).label("unconfirmed_owner"),
    ]
    if show_gaps:
        cols.append(func.count(Asset.id).filter(asset_service.filter_clause("coverage_gap", today)).label("coverage_gap"))
    if show_sec:
        cols.append(func.count(Asset.id).filter(asset_service.filter_clause("critical_vulns", today)).label("critical_vulns"))
        cols.append(func.count(Asset.id).filter(asset_service.filter_clause("eos_software", today)).label("eos_software"))

    row = base_query.order_by(None).with_entities(*cols).one()
    if int(row.all_rows or 0) == 0 and not flt:
        return []

    base_pairs = list(base_flt.query_pairs()) + list(keep_pairs)
    deltas = _weekly_deltas(db, scope, today) if not base_flt else {}

    def _href(extra: list[tuple[str, str]], is_active: bool) -> str:
        pairs = base_pairs if is_active else (base_pairs + extra)
        return "/assets?" + urlencode(pairs) if pairs else "/assets"

    active_selected = stage_is_active and not any(n in FACET_FILTERS for n in flt.named)
    items: list[dict[str, Any]] = [
        {
            "key": "active",
            "label": "Active",
            "count": int(row.active or 0),
            "href": _href(metrics.active_query_pairs(), active_selected),
            "active": active_selected,
            "delta": _delta_text(deltas.get("active")),
            "hint": "Active assets in non-retired lifecycle stages",
        }
    ]
    if show_gaps:
        is_act = flt.named == ("coverage_gap",) and not stage_is_active
        count = int(row.coverage_gap or 0)
        items.append({
            "key": "coverage_gap",
            "label": "Coverage gaps",
            "count": count,
            "href": _href([("filter", "coverage_gap")], is_act),
            "active": is_act,
            "tone": "warn",
            "badge": "Gap" if count else "",
            "hint": "Active devices missing a recent sighting from at least one switched-on connector",
        })
    if show_sec:
        is_act = flt.named == ("critical_vulns",) and not stage_is_active
        count = int(row.critical_vulns or 0)
        items.append({
            "key": "critical_vulns",
            "label": "Critical vulns",
            "count": count,
            "href": _href([("filter", "critical_vulns")], is_act),
            "active": is_act,
            "tone": "bad",
            "badge": "Critical" if count else "",
            "delta": _delta_text(deltas.get("critical_vulns")) if not count else "",
            "hint": "Active assets with one or more critical vulnerabilities reported by a security tool",
        })
    is_unconfirmed = flt.named == ("unconfirmed_owner",) and not stage_is_active
    unconfirmed_count = int(row.unconfirmed_owner or 0)
    items.append({
        "key": "unconfirmed_owner",
        "label": "Unconfirmed owner",
        "count": unconfirmed_count,
        "href": _href([("filter", "unconfirmed_owner")], is_unconfirmed),
        "active": is_unconfirmed,
        "tone": "warn",
        "badge": "Review" if unconfirmed_count else "",
        "hint": "Active assets with no owner or no recorded owner confirmation",
    })
    if show_sec:
        is_eos = flt.named == ("eos_software",) and not stage_is_active
        eos_count = int(row.eos_software or 0)
        items.append({
            "key": "eos_software",
            "label": "EoS software",
            "count": eos_count,
            "href": _href([("filter", "eos_software")], is_eos),
            "active": is_eos,
            "tone": "warn",
            "badge": "EoS" if eos_count else "",
            "hint": "Active assets running end-of-support software reported by a security tool",
        })
    return items
