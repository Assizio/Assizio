"""Disposal batches, disposal evidence, the Receive action and the bulk stage change (3.13.0; #204, #194, #201).

Routes: GET /disposals (the list and the new batch form), POST /disposals/new, GET /disposals/{batch_id}, POST
/disposals/{batch_id}/edit, /evidence, /evidence/{item_id}/remove, /assets/add, /assets/{asset_id}/remove and /close;
POST /assets/{asset_id}/disposal-evidence, /assets/{asset_id}/disposal-evidence/{item_id}/remove,
/assets/{asset_id}/disposal-batch and /assets/{asset_id}/receive; POST /bulk/stage and /bulk/disposal-batch (the asset
list's bulk bar). Editors write, viewers read. Every POST keeps require_csrf; a refusal goes back as a flash or on the
page, never a 500. The router is ``disposal`` in this domain's ROUTER_MODULES.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import constants
from app.collaboration.services import selection, service_desk
from app.ids import parse_id
from app.models import Asset, DisposalBatch, User
from app.deps import form_fields, form_values, get_db, user_dep
from app.platform.services import audit
from app.register.services import disposal, lifecycle
from app.register.services.assets import asset_snapshot
from app.security import require_csrf
from app.templating import render

router = APIRouter()
PAGE = "/disposals"
NAV = "disposals"


def _batch_or_404(db: Session, batch_id: int, user: User) -> DisposalBatch:
    batch = db.get(DisposalBatch, batch_id)
    if batch is None or batch.company_id != user.company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Disposal batch not found")
    return batch


def _asset_or_404(db: Session, asset_id: int, user: User) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None or asset.company_id != user.company_id:  # #851
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    return asset


def _flash(request: Request, message: str, to: str) -> RedirectResponse:
    request.session["flash"] = message
    return RedirectResponse(to, status_code=303)


def _batch_page(request: Request, db: Session, user: User, batch: DisposalBatch, *, error: str = "",
                values: dict | None = None, status_code: int = 200) -> Response:
    assets = disposal.batch_assets(db, batch)
    can_edit = _can_edit(db, user)
    context = {
        "batch": batch, "assets": assets, "evidence": disposal.own_evidence(db, batch_id=batch.id),
        "can_edit": can_edit and batch.status == "open", "error": error,
        "values": values if values is not None else {
            "reference": batch.reference, "disposal_date": batch.disposal_date.isoformat() if batch.disposal_date else "",
            "disposal_method": batch.disposal_method or "", "sanitisation_level": batch.sanitisation_level or "",
            "performed_by": batch.performed_by or "", "destination": batch.destination or "",
            "carrier": batch.carrier or "", "recycler": batch.recycler or "", "notes": batch.notes or ""},
        "asset_evidence": {a.id: len(disposal.own_evidence(db, asset_id=a.id)) for a in assets},
        "SANITISATION_LEVELS": constants.SANITISATION_LEVELS,
        "EVIDENCE_KINDS": constants.DISPOSAL_EVIDENCE_KINDS,
    }
    response = render(request, "disposal_batch.html", nav=NAV, title=f"Disposal batch {batch.reference}", **context)
    response.status_code = status_code
    return response


def _can_edit(db: Session, user: User) -> bool:
    from app.platform.services import permissions

    return permissions.can(db, user, "assets", "edit")


# ---------------------------------------------------------------------------- batches
@router.get(PAGE)
def batch_list(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))) -> Response:
    from sqlalchemy import func
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue
    from app.register.services.search_scope import scope_for

    fields = [Field("reference", "Reference", "text", DisposalBatch.reference),
              Field("status", "Status", "choice", DisposalBatch.status, (("open", "Open"), ("closed", "Closed"))),
              Field("date", "Disposal date", "date", DisposalBatch.disposal_date)]
    labels = dict(reference="Reference", status="Status", date="Disposal date", method="Method", assets="Assets",
                  creator="Opened by")
    query = db.query(DisposalBatch).filter(DisposalBatch.company_id == user.company_id)
    context = queue(db, user, request, "disposals", query, fields, labels, [DisposalBatch.reference],
                    [DisposalBatch.status.desc(), DisposalBatch.created_at.desc(), DisposalBatch.id.desc()])
    batches = context.pop("rows")
    counts = dict(db.query(Asset.disposal_batch_id, func.count(Asset.id))
                  .filter(Asset.disposal_batch_id.in_([b.id for b in batches]), scope_for(user).asset_clause())
                  .group_by(Asset.disposal_batch_id).all())
    rows = [{"batch": b, "count": counts.get(b.id, 0)} for b in batches]
    return render(request, "disposal_batches.html", nav=NAV, title="Disposal batches", rows=rows, **context,
                  can_edit=_can_edit(db, user))


@router.post(PAGE + "/new")
def new_batch(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
              _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        batch = disposal.create_batch(db, user.email, fields.get("reference"), user.company_id)
        batch_id = batch.id
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), PAGE)
    return RedirectResponse(f"{PAGE}/{batch_id}", status_code=303)


@router.get(PAGE + "/{batch_id}")
def batch_detail(request: Request, batch_id: int, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer"))) -> Response:
    return _batch_page(request, db, user, _batch_or_404(db, batch_id, user))


@router.post(PAGE + "/{batch_id}/edit")
def edit_batch(request: Request, batch_id: int, db: Session = Depends(get_db),
               user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
               fields: dict[str, str] = Depends(form_fields)) -> Response:
    batch = _batch_or_404(db, batch_id, user)
    try:
        disposal.update_batch(db, user.email, batch, fields)
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _batch_page(request, db, user, _batch_or_404(db, batch_id, user), error=str(exc), values=dict(fields),
                           status_code=400)
    return _flash(request, "The batch details are saved.", f"{PAGE}/{batch_id}")


@router.post(PAGE + "/{batch_id}/evidence")
def add_batch_evidence(request: Request, batch_id: int, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                       fields: dict[str, str] = Depends(form_fields)) -> Response:
    batch = _batch_or_404(db, batch_id, user)
    try:
        disposal.add_evidence(db, user.email, batch=batch, kind=fields.get("kind"), reference=fields.get("reference"),
                              url=fields.get("url"))
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), f"{PAGE}/{batch_id}")
    return _flash(request, "The evidence is added to the batch.", f"{PAGE}/{batch_id}")


@router.post(PAGE + "/{batch_id}/evidence/{item_id}/remove")
def remove_batch_evidence(request: Request, batch_id: int, item_id: int, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf)) -> Response:
    batch = _batch_or_404(db, batch_id, user)
    try:
        disposal.remove_evidence(db, user.email, item_id, batch=batch)
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), f"{PAGE}/{batch_id}")
    return _flash(request, "The evidence is removed.", f"{PAGE}/{batch_id}")


@router.post(PAGE + "/{batch_id}/assets/add")
def add_batch_asset(request: Request, batch_id: int, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                    fields: dict[str, str] = Depends(form_fields)) -> Response:
    batch = _batch_or_404(db, batch_id, user)
    tag = str(fields.get("asset_tag") or "").strip()
    # Another company's tag reads as a tag nobody has (#1008).
    asset = (db.query(Asset).filter(Asset.asset_tag == tag, Asset.company_id == batch.company_id).first()
             if tag else None)
    if asset is None:
        return _flash(request, "Enter the tag of an asset in the register, for example HW-000042.", f"{PAGE}/{batch_id}")
    try:
        added, refused = disposal.add_assets(db, user.email, batch, [asset])
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), f"{PAGE}/{batch_id}")
    return _flash(request, f"{asset.asset_tag} is in the batch and Pending disposal." if added else " ".join(refused),
                  f"{PAGE}/{batch_id}")


@router.post(PAGE + "/{batch_id}/assets/{asset_id}/remove")
def remove_batch_asset(request: Request, batch_id: int, asset_id: int, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf)) -> Response:
    batch, asset = _batch_or_404(db, batch_id, user), _asset_or_404(db, asset_id, user)
    try:
        disposal.remove_asset(db, user.email, batch, asset)
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), f"{PAGE}/{batch_id}")
    return _flash(request, f"{asset.asset_tag} is out of the batch (it stays Pending disposal).", f"{PAGE}/{batch_id}")


@router.post(PAGE + "/{batch_id}/close")
def close_batch(request: Request, batch_id: int, db: Session = Depends(get_db),
                user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf)) -> Response:
    batch = _batch_or_404(db, batch_id, user)
    try:
        count = disposal.close_batch(db, user.email, batch)
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, f"The batch was not closed. {exc}", f"{PAGE}/{batch_id}")
    return _flash(request, f"The batch is closed: {count} asset{'s' if count != 1 else ''} disposed of.",
                  f"{PAGE}/{batch_id}")


# ---------------------------------------------------------------------------- one asset
@router.post("/assets/{asset_id}/disposal-evidence")
def add_asset_evidence(request: Request, asset_id: int, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                       fields: dict[str, str] = Depends(form_fields)) -> Response:
    asset = _asset_or_404(db, asset_id, user)
    back = f"/assets/{asset.id}"
    try:
        disposal.add_evidence(db, user.email, asset=asset, kind=fields.get("kind"), reference=fields.get("reference"),
                              url=fields.get("url"))
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), back)
    return _flash(request, "The disposal evidence is added.", back)


@router.post("/assets/{asset_id}/disposal-evidence/{item_id}/remove")
def remove_asset_evidence(request: Request, asset_id: int, item_id: int, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf)) -> Response:
    asset = _asset_or_404(db, asset_id, user)
    back = f"/assets/{asset.id}"
    try:
        disposal.remove_evidence(db, user.email, item_id, asset=asset)
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), back)
    return _flash(request, "The disposal evidence is removed.", back)


@router.post("/assets/{asset_id}/disposal-batch")
def join_batch(request: Request, asset_id: int, db: Session = Depends(get_db),
               user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
               fields: dict[str, str] = Depends(form_fields)) -> Response:
    asset = _asset_or_404(db, asset_id, user)
    back = f"/assets/{asset.id}"
    batch_id = parse_id(fields.get("batch_id"))
    batch = db.get(DisposalBatch, batch_id) if batch_id is not None else None
    if batch is None or batch.company_id != user.company_id:
        return _flash(request, "Choose an open batch from the list.", back)
    try:
        added, refused = disposal.add_assets(db, user.email, batch, [asset])
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), back)
    return _flash(request, f"{asset.asset_tag} is in batch {batch.reference} and Pending disposal." if added
                  else " ".join(refused) or "Nothing changed.", back)


@router.post("/assets/{asset_id}/receive")
def receive_asset(request: Request, asset_id: int, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                  fields: dict[str, str] = Depends(form_fields)) -> Response:
    asset = _asset_or_404(db, asset_id, user)
    back = f"/assets/{asset.id}"
    try:
        disposal.receive(db, user.email, asset, received_on=fields.get("received_on"), serial=fields.get("serial_number"),
                         location_id=fields.get("location_id"))
        db.commit()
    except disposal.DisposalError as exc:
        db.rollback()
        return _flash(request, str(exc), back)
    return _flash(request, f"{asset.asset_tag} is received and In stock.", back)


# ---------------------------------------------------------------------------- the asset list's bulk bar
def _selected(db: Session, user: User, fields: dict[str, str], values: dict[str, list[str]]):
    query = selection.clean_query(fields.get("query", ""))
    ids = (selection.matching_ids(db, user, "asset", query) if fields.get("all_matching") == "1"
           else list(values.get("ids", [])))
    # #850: a ticked asset that no longer meets the list's filter is left out, as one that is gone is.
    return selection.still_matching(db, user, service_desk.reload(db, user, "asset", ids), query), query


def _back_to_list(request: Request, query: str, message: str) -> RedirectResponse:
    return _flash(request, message, "/assets" + ("?" + query if query else ""))


def _bulk_result(request: Request, query: str, summary: str, action: str, refused: list[str],
                 dropped: int, unchanged: int) -> Response:
    if unchanged:
        summary += f" {unchanged} already in the requested {action}."
    if dropped:
        summary += f" {dropped} unavailable and left out."
    if not refused:
        return _back_to_list(request, query, summary)
    summary += f" {len(refused)} not {'moved' if action == 'stage' else 'added'}."
    # The session is a signed cookie. Keep short results on the normal redirect, and
    # render longer lists in the response, bounded by the selection limit of 500.
    message = " ".join([summary, *refused])
    if len(refused) <= 3 and len(json.dumps({**request.session, "flash": message})) <= 2500:
        return _back_to_list(request, query, message)
    return render(request, "assets_list.html", nav="assets", bulk_summary=summary, refusals=refused,
                  back="/assets" + ("?" + query if query else ""))


@router.post("/bulk/stage")
def bulk_stage(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
               _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
               values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """Move the selected assets to one stage. Each asset follows the allowed transitions, the disposal rule and the
    check-out rule on its own; the ones that cannot are left alone and named. Audited per asset."""
    query = selection.clean_query(fields.get("query", ""))
    stage = str(fields.get("bulk_stage") or "").strip()  # not "stage": that is the list's own filter
    if stage not in constants.LIFECYCLE_STAGES:
        return _back_to_list(request, query, "Choose a stage to move the selection to.")
    try:
        sel, query = _selected(db, user, fields, values)
    except service_desk.SendError as exc:
        return _back_to_list(request, query, str(exc))
    reason = fields.get("stage_reason", "")
    if len(" ".join(str(reason).split())) > lifecycle.REASON_MAX:
        return _back_to_list(request, query, f"The reason must be at most {lifecycle.REASON_MAX} characters.")
    from app.collaboration.services.checkouts import open_checkout

    try:
        assets = disposal.lock_assets(db, sel.records)
    except disposal.DisposalError as exc:
        db.rollback()
        return _back_to_list(request, query, str(exc))
    moved, refused = 0, []
    for asset in assets:
        if asset.lifecycle_stage == stage:
            continue
        problem = lifecycle.transition_error(asset.lifecycle_stage, stage)
        if problem is None and stage in ("pending_disposal", "disposed"):
            problem = disposal.pending_move_problem(db, asset)
        if problem is None and stage == "disposed":
            problem = disposal.disposal_problem(db, asset, disposal.hidden_of(db, asset))
        if problem is None and stage in constants.INACTIVE_STAGES and asset.lifecycle_stage not in constants.INACTIVE_STAGES:
            holding = open_checkout(db, asset.id)
            if holding is not None:
                problem = "Record the return of this checked-out asset first."
        if problem:
            refused.append(f"{asset.asset_tag}: {problem}")
            continue
        old = asset_snapshot(asset)
        with lifecycle.stage_context(db, user.email, reason):
            asset.lifecycle_stage = stage
            db.flush()
        audit.record(db, user.email, "update", "asset", asset.id, f"Moved {asset.asset_tag} to {lifecycle.stage_label(stage)} (selection)",
                     changes=audit.diff(old, asset_snapshot(asset)))
        moved += 1
    db.commit()
    message = f"Moved {moved} asset{'s' if moved != 1 else ''} to {lifecycle.stage_label(stage)}."
    return _bulk_result(request, query, message, "stage", refused, sel.dropped,
                        len(sel.records) - moved - len(refused))


@router.post("/bulk/disposal-batch")
def bulk_disposal_batch(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                        _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
                        values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """Add the selected assets to an open disposal batch; each moves to Pending disposal."""
    query = selection.clean_query(fields.get("query", ""))
    batch_id = parse_id(fields.get("batch_id"))
    batch = db.get(DisposalBatch, batch_id) if batch_id is not None else None
    if batch is None or batch.company_id != user.company_id:
        return _back_to_list(request, query, "Choose an open disposal batch.")
    try:
        sel, query = _selected(db, user, fields, values)
        added, refused = disposal.add_assets(db, user.email, batch, sel.records)
        db.commit()
    except (service_desk.SendError, disposal.DisposalError) as exc:
        db.rollback()
        return _back_to_list(request, query, str(exc))
    message = f"Added {added} asset{'s' if added != 1 else ''} to batch {batch.reference}."
    return _bulk_result(request, query, message, "batch", refused, sel.dropped,
                        len(sel.records) - added - len(refused))


__all__ = ["router"]
