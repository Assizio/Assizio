"""Laptop check-out and return (2.10.0): the routes that change records (FINAL).

Who may do what is app/collaboration/services/checkouts.py: editors check out and record returns, and only the
recipient accepts. The pages that show records are in app/collaboration/routes/checkout_pages.py (task W5).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.ids import parse_id
from app.models import Asset, User
from app.security import require_csrf
from app.collaboration.services import checkouts
from app.platform.services import modules
from app.deps import form_fields, get_db, user_dep

router = APIRouter()
REPAIR_OFFER = ("damaged", "not_working")  # #202: returns that offer a link to open a repair


def _asset(db: Session, asset_id: int, user: User) -> Asset:
    asset = db.get(Asset, asset_id)
    if asset is None or asset.company_id != user.company_id:  # #851
        raise HTTPException(404, "Asset not found")
    return asset


def _person(db: Session, raw: object) -> User | None:
    person_id = parse_id(raw)
    return db.get(User, person_id) if person_id is not None else None


@router.post("/assets/{asset_id}/checkout")
def check_out(asset_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
              _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
              _module: None = Depends(modules.require("checkouts"))) -> Response:
    asset = _asset(db, asset_id, user)
    try:
        row = checkouts.check_out(db, asset, _person(db, form.get("user_id")), user, form)
        db.commit()
    except checkouts.CheckoutError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    except IntegrityError:
        # Two submits at once (a double click): the database's one-open-check-out rule refused the
        # second, which the service check could not see yet (2.12.0 review fix).
        db.rollback()
        request.session["flash"] = f"{asset.asset_tag} is already checked out. Record its return first."
    else:
        request.session["flash"] = f"{asset.asset_tag} checked out to {row.recipient_name}." + (
            " They can accept it on My items." if row.acceptance_required else "")
    return RedirectResponse(f"/assets/{asset.id}?tab=checkout", status_code=303)


@router.post("/assets/{asset_id}/return")
def record_return(asset_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                  _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
                  _module: None = Depends(modules.require("checkouts"))) -> Response:
    asset = _asset(db, asset_id, user)
    try:
        row = checkouts.record_return(db, asset, user, form)
    except checkouts.CheckoutError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        db.commit()
        request.session["flash"] = f"Return of {asset.asset_tag} from {row.recipient_name} recorded." + (
            " It came back " + constants.RETURN_CONDITIONS[row.return_condition].lower()
            + (". You can open a repair from the history below." if row.return_condition in REPAIR_OFFER
               and modules.enabled(db, "repairs") else ".") if row.return_condition else "")
    return RedirectResponse(f"/assets/{asset.id}?tab=checkout", status_code=303)


@router.post("/assets/{asset_id}/checkout/expected-return")
def set_expected_return(asset_id: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                        form: dict[str, str] = Depends(form_fields),
                        _module: None = Depends(modules.require("checkouts"))) -> Response:
    """#202: an editor changes (or clears) the expected return date of the open loan."""
    asset = _asset(db, asset_id, user)
    try:
        checkouts.set_expected_return(db, asset, user, form.get("expected_return_on"))
        db.commit()
    except checkouts.CheckoutError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        request.session["flash"] = f"Expected return date of {asset.asset_tag} saved."
    return RedirectResponse(f"/assets/{asset.id}?tab=checkout", status_code=303)


@router.post("/checkouts/{checkout_id}/accept")
def accept(checkout_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
           _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
           _module: None = Depends(modules.require("checkouts"))) -> Response:
    """The recipient accepts the device (and the terms in force). They must tick ``agree``."""
    if str(form.get("agree") or "") != "yes":
        request.session["flash"] = "Tick the box to say you have received the device and accept the terms."
        return RedirectResponse("/my-assets", status_code=303)
    try:
        checkouts.accept(db, checkout_id, user, request.session.get("via"),
                         shown_terms_id=str(form.get("terms_id") or ""))
    except checkouts.CheckoutError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    else:
        db.commit()
        request.session["flash"] = "Thank you. Your acceptance is recorded."
    return RedirectResponse("/my-assets", status_code=303)
