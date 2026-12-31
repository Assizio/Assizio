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


def _visible_row_predicate(scope: search_scope.SearchScope, asset_id_col):
    """Scope StockTakeResult / StockTakeItem rows to assets visible under ``scope``."""
    visible_assets = select(Asset.id).where(scope.asset_clause())
    if scope.tag_limit is None:
        return or_(asset_id_col.in_(visible_assets), asset_id_col.is_(None))
    return asset_id_col.in_(visible_assets)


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
    snapshot_ids = [c.id for c in counts if c.snapshot_at is not None]
    item_ids = [c.id for c in counts if c.snapshot_at is None]
    result_totals: dict[int, int] = {}
    if snapshot_ids:
        rows = db.execute(
            select(StockTakeResult.stock_take_id, func.count(StockTakeResult.id))
            .where(
                StockTakeResult.stock_take_id.in_(snapshot_ids),
                _visible_row_predicate(scope, StockTakeResult.asset_id),
            )
            .group_by(StockTakeResult.stock_take_id)
        ).all()
        result_totals.update({tid: int(cnt) for tid, cnt in rows})
    if item_ids:
        rows = db.execute(
            select(StockTakeItem.stock_take_id, func.count(StockTakeItem.id))
            .where(
                StockTakeItem.stock_take_id.in_(item_ids),
                _visible_row_predicate(scope, StockTakeItem.asset_id),
            )
            .group_by(StockTakeItem.stock_take_id)
        ).all()
        result_totals.update({tid: int(cnt) for tid, cnt in rows})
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
    # Drop any row whose live asset is outside the reader's company or tag limit; deleted assets (asset_id is None)
    # are hidden from tag-limited readers (cannot verify tag limit, #495) and when no live asset in the count is visible.
    show_deleted = scope.tag_limit is None and (not asset_ids or bool(visible_ids))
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
