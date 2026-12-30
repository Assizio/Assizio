"""Moves between locations and people (3.13.0, #206; docs/LIFECYCLE-SPEC.md "Moves"). Part of the register.

GET /moves lists moves (those in transit first; ``?state=transit`` keeps only those); GET/POST /assets/{id}/move make
one; POST /moves/{id}/receive confirms receipt. Rules are in app/register/services/moves.py. Every POST keeps
require_csrf.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.deps import form_fields, get_db, user_dep
from app.models import Asset, AssetMove, User, today_utc
from app.platform.services import permissions
from app.platform.services.form_errors import FieldError
from app.register.services import moves
from app.security import require_csrf
from app.templating import render

router = APIRouter()


def _asset(db: Session, asset_id: int, user: User) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None or asset.company_id != user.company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    return asset


@router.get("/moves")
def moves_list(request: Request, state: str = "", db: Session = Depends(get_db),
               user: User = Depends(user_dep("viewer"))) -> Response:
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This list is not available to you.")
    from app.register.services.queue_lists import operations

    return render(request, "moves_list.html", nav="moves", title="Moves", today=today_utc(),
                  **operations(db, user, request, "moves"))


def _form_page(request: Request, db: Session, asset: Asset, user: User, *, values: dict | None = None,
               errors: list | None = None, status_code: int = 200) -> Response:
    return render(request, "move_form.html", status_code=status_code, nav="assets", title=f"Move {asset.asset_tag}",
                  asset=asset, values=values or {}, errors=errors or [], today=today_utc(), **moves.form_context(db, asset, user))


@router.get("/assets/{asset_id}/move")
def move_page(request: Request, asset_id: int, db: Session = Depends(get_db),
              user: User = Depends(user_dep("editor"))) -> Response:
    asset = _asset(db, asset_id, user)
    if moves.in_transit(db, asset.id) is not None:
        request.session["flash"] = f"{asset.asset_tag} is already in transit. Confirm its receipt first."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    return _form_page(request, db, asset, user)


@router.post("/assets/{asset_id}/move")
def move_asset(request: Request, asset_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
               _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    asset = _asset(db, asset_id, user)
    try:
        row = moves.move(db, asset, user, form)
        db.commit()
    except moves.MoveError as exc:
        db.rollback()
        return _form_page(request, db, asset, user, values=dict(form), errors=[FieldError(str(exc), exc.field)],
                          status_code=400)
    except IntegrityError:  # two submits at once: the database's one-in-transit rule refused the second
        db.rollback()
        request.session["flash"] = f"{asset.asset_tag} is already in transit. Confirm its receipt first."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    request.session["flash"] = (f"{asset.asset_tag} is in transit. Confirm receipt when it arrives."
                                if row.status == "in_transit" else f"{asset.asset_tag} moved.")
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


def _move_or_404(db: Session, move_id: int, user: User) -> tuple[AssetMove, Asset]:
    row = db.get(AssetMove, move_id)
    asset = db.get(Asset, row.asset_id) if row is not None else None
    if row is None or asset is None or asset.company_id != user.company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Move not found")
    return row, asset


@router.post("/moves/{move_id}/receive")
def receive(request: Request, move_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
            _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    """Confirm receipt: an editor, or the person the asset is going to (the service decides)."""
    row, asset = _move_or_404(db, move_id, user)
    asset_id = asset.id
    try:
        moves.confirm_receipt(db, row, user, override=form)
        db.commit()
    except moves.MoveError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        request.session["flash"] = "Receipt confirmed."
    return RedirectResponse(_after_receipt(db, user, asset_id), status_code=303)


@router.post("/moves/{move_id}/cancel")
def cancel_move(request: Request, move_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    """Cancel an in-transit move (Editor/Admin only, #1069): restores the pre-transit stage and records the audit."""
    row, asset = _move_or_404(db, move_id, user)
    asset_id = asset.id
    try:
        moves.cancel_in_transit(db, row, user, reason=form.get("reason", ""))
        db.commit()
    except moves.MoveError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        request.session["flash"] = "In-transit move cancelled."
    return RedirectResponse(_after_receipt(db, user, asset_id), status_code=303)


def _after_receipt(db: Session, user: User, asset_id: int) -> str:
    """#1009: the asset's page while the person may open it, else My items. Worked out here from the saved record, never
    from the request, and asked again after the receipt because a tag rule may have moved the asset out of their limit."""
    if user.role != "staff" and permissions.can(db, user, "assets", "view") and db.scalar(
            select(Asset.id).where(Asset.id == asset_id, Asset.company_id == user.company_id)) is not None:
        return f"/assets/{asset_id}"
    return "/my-assets"
