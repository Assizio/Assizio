"""Asset short links (Wave 11, Item 8 — preserved after retiring QR label printing).

Routes:
- GET /a/{tag}: redirects Viewer+ readers to the asset page (following merged-asset survivors),
  or renders the Staff device confirmation page for the asset's own Staff owner.
- POST /a/{tag}/confirm: Staff confirm possession of their own device (CSRF-checked, audited).
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.collaboration.services import confirmations, records
from app.constants import INACTIVE_STAGES
from app.deps import get_db, user_dep
from app.models import Asset, User
from app.register.services import asset_merge
from app.security import require_csrf
from app.templating import fmt_date, render

router = APIRouter()
NOT_FOUND = "Asset not found"
MAX_TAG = 40


def _asset_by_tag(db: Session, tag: str) -> Asset | None:
    """Return the asset with this tag (case-insensitive) under the reader's access limit."""
    if not tag or len(tag) > MAX_TAG or "\x00" in tag:
        return None
    return db.query(Asset).filter(func.lower(Asset.asset_tag) == tag.lower()).first()


def _staff_owns(db: Session, asset: Asset, user: User) -> bool:
    """Staff may confirm an asset only as its owner (person or member of the owning team)."""
    role = confirmations.owner_role(db, asset, user)
    return role is not None and role[0] == confirmations.KIND_OWNER


@router.get("/a/{tag}")
def short_link(request: Request, tag: str, db: Session = Depends(get_db),
               user: User = Depends(user_dep("staff"))) -> Response:
    """Short link to an asset record or Staff device confirmation."""
    asset = _asset_by_tag(db, tag)
    merged_tag = None
    if asset is not None:
        went = asset_merge.visible_survivor(db, asset)
        if went is not None:
            merged_tag, asset = asset.asset_tag, went
    if asset is not None:
        if user.role != "staff":
            if records.can_see(db, user, "asset", asset.id):
                if merged_tag:
                    request.session["flash"] = f"{merged_tag} was merged into {asset.asset_tag}."
                return RedirectResponse(f"/assets/{asset.id}", status_code=303)
        elif _staff_owns(db, asset, user):
            active = asset.lifecycle_stage not in INACTIVE_STAGES
            return render(request, "short_link_confirm.html", nav="my_assets", title="Do you have this device?",
                          asset=asset, can_confirm=active, stage=asset.lifecycle_stage.replace("_", " "),
                          action=f"/a/{quote(asset.asset_tag, safe='')}/confirm")
    raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)


@router.post("/a/{tag}/confirm")
def short_link_confirm(request: Request, tag: str, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("staff")), _csrf: object = Depends(require_csrf)) -> Response:
    """Staff confirm possession of their own device (audited)."""
    asset = _asset_by_tag(db, tag)
    if asset is None or user.role != "staff" or not _staff_owns(db, asset, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    try:
        confirmations.confirm(db, asset, user)
    except confirmations.ConfirmationError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse("/my-assets", status_code=303)
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} confirmed. Next confirmation due {fmt_date(asset.next_review)}."
    return RedirectResponse("/my-assets", status_code=303)


__all__ = ["router"]
