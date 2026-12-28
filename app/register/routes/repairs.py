"""Repairs and RMAs (3.13.0, #205; docs/LIFECYCLE-SPEC.md "Repairs"), behind the ``repairs`` module.

GET /repairs lists repairs (open first); GET/POST /assets/{id}/repairs/new open one; POST /repairs/{id}/update and
/repairs/{id}/close change an open one. All rules are in app/register/services/repairs.py: the routes read the form,
call it, commit or roll back and answer. Every POST keeps require_csrf.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import constants
from app.deps import form_fields, get_db, user_dep
from app.models import Asset, AssetRepair, Supplier, User, today_utc
from app.platform.services import modules, permissions
from app.platform.services.form_errors import FieldError
from app.register.services import repairs
from app.security import require_csrf
from app.templating import render

router = APIRouter()
STATES = ("open", "closed")


def _asset(db: Session, asset_id: int, user: User) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None or asset.company_id != user.company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    return asset


def _repair(db: Session, repair_id: int, user: User) -> AssetRepair:
    row = db.get(AssetRepair, repair_id)
    if row is None or row.asset is None or row.asset.company_id != user.company_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Repair not found")
    return row


def _error(exc: repairs.RepairError) -> FieldError:
    return FieldError(str(exc), exc.field)


@router.get("/repairs")
def repairs_list(request: Request, state: str = "", db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer")), _module: None = Depends(modules.require("repairs"))) -> Response:
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This list is not available to you.")
    from app.register.services.queue_lists import operations

    return render(request, "repairs_list.html", nav="repairs", title="Repairs", today=today_utc(),
                  **operations(db, user, request, "repairs"),
                  days_out=repairs.days_out, outcomes=constants.REPAIR_OUTCOMES)


def _form_page(request: Request, db: Session, asset: Asset, *, values: dict | None = None, errors: list | None = None,
               status_code: int = 200) -> Response:
    condition = request.query_params.get("condition", "")
    values = dict(values or {})
    if not values and condition in constants.RETURN_CONDITIONS:
        values["fault"] = f"Came back from a loan: {constants.RETURN_CONDITIONS[condition].lower()}."
    values.setdefault("currency", "GBP")
    return render(request, "repair_form.html", status_code=status_code, nav="repairs", title=f"Open a repair on {asset.asset_tag}",
                  asset=asset, values=values, errors=errors or [], stores_data=repairs.stores_data(db, asset),
                  suppliers=db.query(Supplier).order_by(Supplier.name).limit(500).all(),
                  data_checks=constants.REPAIR_DATA_CHECKS)


@router.get("/assets/{asset_id}/repairs/new")
def new_repair_page(request: Request, asset_id: int, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("editor")), _module: None = Depends(modules.require("repairs"))) -> Response:
    asset = _asset(db, asset_id, user)
    existing = repairs.open_repair(db, asset.id)
    if existing is not None:
        request.session["flash"] = f"{asset.asset_tag} already has an open repair."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    return _form_page(request, db, asset)


@router.post("/assets/{asset_id}/repairs")
def open_repair(request: Request, asset_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
                _module: None = Depends(modules.require("repairs"))) -> Response:
    asset = _asset(db, asset_id, user)
    try:
        repairs.open_new(db, asset, user, form)
        db.commit()
    except repairs.RepairError as exc:
        db.rollback()
        return _form_page(request, db, asset, values=dict(form), errors=[_error(exc)], status_code=400)
    except IntegrityError:  # two submits at once: the database's one-open-repair rule refused the second
        db.rollback()
        request.session["flash"] = f"{asset.asset_tag} already has an open repair."
        return RedirectResponse(f"/assets/{asset.id}", status_code=303)
    request.session["flash"] = f"Repair opened. {asset.asset_tag} is now In repair."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


@router.post("/repairs/{repair_id}/update")
def update_repair(request: Request, repair_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                  _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
                  _module: None = Depends(modules.require("repairs"))) -> Response:
    row = _repair(db, repair_id, user)
    asset_id = row.asset_id
    if not permissions.can(db, user, "suppliers"):  # #903: the form does not show who repairs it, so saving keeps it
        form = {**form, "supplier_id": str(row.supplier_id or ""), "repaired_by": row.repaired_by}
    try:
        repairs.update(db, row, user, form)
        db.commit()
    except repairs.RepairError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        request.session["flash"] = "Repair saved."
    return RedirectResponse(f"/assets/{asset_id}", status_code=303)


@router.post("/repairs/{repair_id}/close")
def close_repair(request: Request, repair_id: int, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                 _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
                 _module: None = Depends(modules.require("repairs"))) -> Response:
    row = _repair(db, repair_id, user)
    asset_id = row.asset_id
    try:
        repairs.close(db, row, user, form)
        db.commit()
    except repairs.RepairError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        request.session["flash"] = "Repair closed."
    return RedirectResponse(f"/assets/{asset_id}", status_code=303)
