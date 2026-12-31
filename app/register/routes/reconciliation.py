"""Core reconciliation queue and Do-Not-Merge routes (Wave 13, Item 18 / #638).

Whole-register Editor+ routes (``user_dep("editor", unlimited=True)``) for reviewing ambiguous
matches and conflicting identifiers from CSV imports and connectors, merging verified duplicates,
recording permanent ``Do not merge`` rules, and auditing every decision.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.deps import form_fields, get_db, user_dep
from app.models import User
from app.platform import extensions
from app.platform.services import entitlements
from app.register.services import reconciliation_service
from app.register.services.reconciliation_service import ReconciliationError
from app.security import require_csrf
from app.templating import render

router = APIRouter()


def _parse_int(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if text.isdigit():
        val = int(text)
        return val if 0 < val <= 2_147_483_647 else None
    return None


@router.get("/reconciliation")
def reconciliation_index(
    request: Request,
    tab: str = "open",
    source: str = "",
    reason: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    """Reconciliation workspace: open queue, resolved items, Do-Not-Merge rules, and decision history."""
    active_tab = tab if tab in ("open", "resolved", "do-not-merge", "decisions") else "open"
    counts = reconciliation_service.queue_counts(db, user.company_id)
    items = (
        reconciliation_service.list_queue_items(
            db,
            user.company_id,
            status=active_tab,
            source=source.strip() or None,
            reason=reason.strip() or None,
        )
        if active_tab in ("open", "resolved")
        else []
    )
    dnm_rules = (
        reconciliation_service.list_do_not_merge(db, user.company_id)
        if active_tab == "do-not-merge"
        else []
    )
    decisions, decision_assets = (
        reconciliation_service.list_decisions(db, user.company_id)
        if active_tab == "decisions"
        else ([], {})
    )
    # Optional Intelligence capability for extra workspace sections (e.g. pair explain launcher).
    explain_available = callable(extensions.load().capability("reconciliation.explain_pair")) and (
        entitlements.path_allowed(entitlements.current(request.app), "/reconciliation/explain")
    )
    return render(
        request,
        "reconciliation_list.html",
        nav="reconciliation",
        tab=active_tab,
        source_filter=source.strip(),
        reason_filter=reason.strip(),
        counts=counts,
        items=items,
        dnm_rules=dnm_rules,
        decisions=decisions,
        decision_assets=decision_assets,
        explain_available=explain_available,
    )


@router.get("/reconciliation/items/{item_id}")
def reconciliation_detail(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    """Inspect a queued reconciliation item side-by-side with candidate assets and decision history."""
    detail = reconciliation_service.get_item_detail(db, user.company_id, item_id)
    if detail is None:
        raise HTTPException(404, "Reconciliation item not found.")

    pair_explanation = None
    explain_fn = extensions.load().capability("reconciliation.explain_pair")
    if callable(explain_fn) and len(detail["candidates"]) >= 2:
        pair_explanation = explain_fn(
            db, user.company_id, detail["candidates"][0].id, detail["candidates"][1].id, reviewer=user
        )

    return render(
        request,
        "reconciliation_detail.html",
        nav="reconciliation",
        pair_explanation=pair_explanation,
        **detail,
    )


@router.post("/reconciliation/items/{item_id}/merge")
def reconciliation_merge(
    item_id: int,
    request: Request,
    form: dict[str, str] = Depends(form_fields),
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    source_id = _parse_int(form.get("source_asset_id"))
    target_id = _parse_int(form.get("target_asset_id"))
    reason = form.get("reason") or ""
    if source_id is None or target_id is None:
        request.session["flash"] = "Choose both a duplicate asset and a surviving asset."
        return RedirectResponse(f"/reconciliation/items/{item_id}", status_code=303)
    try:
        reconciliation_service.resolve_item_by_merge(
            db,
            company_id=user.company_id,
            item_id=item_id,
            source_asset_id=source_id,
            target_asset_id=target_id,
            reason=reason,
            reviewer=user,
        )
    except ReconciliationError as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(f"/reconciliation/items/{item_id}", status_code=303)
    request.session["flash"] = "Assets merged and decision recorded."
    return RedirectResponse("/reconciliation", status_code=303)


@router.post("/reconciliation/items/{item_id}/keep-separate")
def reconciliation_keep_separate(
    item_id: int,
    request: Request,
    form: dict[str, str] = Depends(form_fields),
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    asset_a_id = _parse_int(form.get("asset_a_id"))
    asset_b_id = _parse_int(form.get("asset_b_id"))
    reason = form.get("reason") or ""
    try:
        reconciliation_service.resolve_item_keep_separate(
            db,
            company_id=user.company_id,
            item_id=item_id,
            asset_a_id=asset_a_id,
            asset_b_id=asset_b_id,
            reason=reason,
            reviewer=user,
        )
    except ReconciliationError as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(f"/reconciliation/items/{item_id}", status_code=303)
    request.session["flash"] = "Recorded decision to keep assets separate."
    return RedirectResponse("/reconciliation", status_code=303)


@router.post("/reconciliation/items/{item_id}/defer")
def reconciliation_defer(
    item_id: int,
    request: Request,
    form: dict[str, str] = Depends(form_fields),
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    reason = form.get("reason") or ""
    try:
        reconciliation_service.defer_item(
            db,
            company_id=user.company_id,
            item_id=item_id,
            reason=reason,
            reviewer=user,
        )
    except ReconciliationError as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(f"/reconciliation/items/{item_id}", status_code=303)
    request.session["flash"] = "Deferral reason recorded; item remains open."
    return RedirectResponse(f"/reconciliation/items/{item_id}", status_code=303)


@router.post("/reconciliation/do-not-merge")
def reconciliation_add_do_not_merge(
    request: Request,
    form: dict[str, str] = Depends(form_fields),
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    asset_a_id = _parse_int(form.get("asset_a_id"))
    asset_b_id = _parse_int(form.get("asset_b_id"))
    reason = form.get("reason") or ""
    next_url = "/reconciliation?tab=do-not-merge"
    if asset_a_id is None or asset_b_id is None:
        request.session["flash"] = "Choose two assets to mark as Do not merge."
        return RedirectResponse(next_url, status_code=303)
    try:
        reconciliation_service.create_do_not_merge(
            db,
            company_id=user.company_id,
            asset_a_id=asset_a_id,
            asset_b_id=asset_b_id,
            reason=reason,
            reviewer=user,
        )
    except ReconciliationError as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(next_url, status_code=303)
    request.session["flash"] = "Do not merge rule saved."
    return RedirectResponse(next_url, status_code=303)


@router.post("/reconciliation/do-not-merge/{rule_id}/delete")
def reconciliation_delete_do_not_merge(
    rule_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    removed = reconciliation_service.delete_do_not_merge(
        db, company_id=user.company_id, rule_id=rule_id, reviewer=user
    )
    if not removed:
        raise HTTPException(404, "Do not merge rule not found.")
    request.session["flash"] = "Do not merge rule removed."
    return RedirectResponse("/reconciliation?tab=do-not-merge", status_code=303)
