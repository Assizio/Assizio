"""Read-only historical stock-take archive (Wave 11, Item 6).

Active stock-take workflows were retired in v4.11.0. Existing ``stock_takes``, ``stock_take_items``,
and ``stock_take_results`` rows are preserved read-only so historical audit evidence explaining past
missing assets or movements remains inspectable. Editors can also clear historical missing marks on
assets they may edit.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session

from app.deps import get_db, user_dep
from app.models import Asset, StockTake, StockTakeItem, StockTakeResult, User
from app.platform.services import audit, companies
from app.register.services import search_scope
from app.security import require_csrf
from app.templating import render

router = APIRouter()

OUTCOME_LABELS = {
    "found": "Found",
    "wrong_place": "Wrong place",
    "missing": "Missing",
    "removed": "Removed",
}
OUTCOME_TONES = {
    "found": "ok",
    "wrong_place": "warn",
    "missing": "bad",
    "removed": "muted",
}


def _company_clause(db: Session, user: User):
    """Filter StockTake rows to the reader's company; null-company rows show only in a single-company register."""
    company_id = companies.own_company(db, user)
    ours = StockTake.company_id == company_id if company_id is not None else false()
    return ours if companies.several(db) else or_(ours, StockTake.company_id.is_(None))


def _in_reach(db: Session, user: User, take: StockTake) -> bool:
    """Whether ``user`` may inspect this historical stock-take."""
    if take.company_id is None:
        return not companies.several(db)
    return companies.in_reach(db, user, take.company_id)


def _show_deleted(scope: search_scope.SearchScope, *, has_live: bool, has_visible: bool) -> bool:
    """A deleted asset has no verifiable tags. Hide it too if all surviving links are out of scope."""
    return scope.tag_limit is None and (not has_live or has_visible)


def _visible_totals(
    db: Session, scope: search_scope.SearchScope, model: type[StockTakeResult] | type[StockTakeItem], ids: list[int]
) -> dict[int, int]:
    """Match the detail page's visibility rules in one grouped query, retaining zeroes for hidden results."""
    if not ids:
        return {}
    visible_assets = select(Asset.id).where(scope.asset_clause())
    rows = db.execute(
        select(model.stock_take_id, func.count(), func.count(model.asset_id),
               func.count().filter(model.asset_id.in_(visible_assets)))
        .where(model.stock_take_id.in_(ids))
        .group_by(model.stock_take_id)
    )
    totals = {}
    for take_id, total, live, visible in rows:
        include_deleted = _show_deleted(scope, has_live=bool(live), has_visible=bool(visible))
        totals[take_id] = visible + (total - live if include_deleted else 0)
    return totals


@router.get("/reports/historical-counts")
def historical_counts_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    """Read-only list of historical stock-takes retained as audit evidence."""
    counts = (
        db.query(StockTake)
        .filter(_company_clause(db, user))
        .order_by(StockTake.started_at.desc(), StockTake.id.desc())
        .all()
    )
    scope = search_scope.scope_for(user)
    result_totals = _visible_totals(db, scope, StockTakeResult, [c.id for c in counts])
    # Older records can have results without a snapshot date. Fall back to scans only if neither exists.
    item_ids = [c.id for c in counts if c.snapshot_at is None and c.id not in result_totals]
    result_totals.update(_visible_totals(db, scope, StockTakeItem, item_ids))
    return render(
        request,
        "historical_counts.html",
        nav="assets",
        title="Historical stock-takes",
        counts=counts,
        result_totals=result_totals,
    )


@router.get("/reports/historical-counts/{stock_take_id}")
def historical_count_detail(
    stock_take_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    """Read-only detail of one historical stock-take, scoped to assets the reader may see."""
    take = db.get(StockTake, stock_take_id)
    if take is None or not _in_reach(db, user, take):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Historical stock-take not found")
    scope = search_scope.scope_for(user)
    results = (
        db.query(StockTakeResult)
        .filter(StockTakeResult.stock_take_id == take.id)
        .order_by(StockTakeResult.outcome, StockTakeResult.asset_tag, StockTakeResult.id)
        .all()
    )
    items = []
    if take.snapshot_at is None and not results:
        items = (
            db.query(StockTakeItem)
            .filter(StockTakeItem.stock_take_id == take.id)
            .order_by(StockTakeItem.asset_tag, StockTakeItem.id)
            .all()
        )
    # Scope linked assets strictly so tag-limited or company-scoped readers never see unauthorised records.
    asset_ids = {r.asset_id for r in results if r.asset_id is not None} | {
        i.asset_id for i in items if i.asset_id is not None
    }
    visible_ids: set[int] = set()
    if asset_ids:
        visible_ids = set(
            db.scalars(
                select(Asset.id).where(Asset.id.in_(asset_ids), scope.asset_clause())
            ).all()
        )
    show_deleted = _show_deleted(scope, has_live=bool(asset_ids), has_visible=bool(visible_ids))
    results = [
        r for r in results
        if (r.asset_id in visible_ids if r.asset_id is not None else show_deleted)
    ]
    items = [
        i for i in items
        if (i.asset_id in visible_ids if i.asset_id is not None else show_deleted)
    ]
    return render(
        request,
        "historical_count_detail.html",
        nav="assets",
        title=f"Historical stock-take {take.id}",
        take=take,
        results=results,
        items=items,
        visible_ids=visible_ids,
        outcome_labels=OUTCOME_LABELS,
        outcome_tones=OUTCOME_TONES,
    )


@router.post("/assets/{asset_id}/missing/clear")
def clear_missing_mark(
    asset_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """Clear a historical stock-take missing mark on an asset the editor can access."""
    asset = search_scope.scope_for(user).restrict("asset", db.query(Asset)).filter(Asset.id == asset_id).first()
    if asset is None or not companies.in_reach(db, user, asset.company_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    if asset.missing_since is None and asset.missing_stock_take_id is None:
        request.session["flash"] = "This asset is not marked missing."
        return RedirectResponse(f"/assets/{asset_id}", status_code=303)
    old_since = asset.missing_since.isoformat() if asset.missing_since else None
    old_take = asset.missing_stock_take_id
    asset.missing_since = None
    asset.missing_stock_take_id = None
    audit.record(
        db,
        user.email,
        "update",
        "asset",
        asset.id,
        f"Cleared historical missing mark on {asset.asset_tag}",
        changes={"missing_since": [old_since, None], "missing_stock_take_id": [old_take, None]},
    )
    db.commit()
    request.session["flash"] = "The missing mark is cleared."
    return RedirectResponse(f"/assets/{asset_id}", status_code=303)


__all__ = ["router"]
