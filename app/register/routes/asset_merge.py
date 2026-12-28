"""Merge one asset into another (3.13.0, #537; docs/ASSET-MERGE-SPEC.md).

GET /assets/{asset_id}/merge picks the asset that stays (by tag, or a search within the same company) and shows what
would move; POST /assets/{asset_id}/merge does it through app/register/services/asset_merge.py in one transaction.
Both assets are reloaded under the reader's tag limit on every request; a posted id is never trusted, and the service
checks the rules again. Every POST keeps require_csrf.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import Asset, User
from app.platform.services import permissions
from app.platform.services.form_errors import FieldError
from app.register.services import asset_merge
from app.register.services.search import _like
from app.security import require_csrf
from app.templating import render

router = APIRouter()
MAX_CANDIDATES = 20
MAX_TAG = 40


def _source(db: Session, asset_id: int, user: User) -> Asset:
    """The duplicate, under the reader's tag limit. Not found for anything the person may not edit."""
    asset = db.get(Asset, asset_id)
    if asset is None or asset.company_id != user.company_id or not permissions.can(db, user, "assets", "edit"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Asset not found")
    return asset


def _candidates(db: Session, source: Asset, q: str) -> list[Asset]:
    """Assets of the same company that could stay: not this one, not merged, matching the words typed."""
    q = q.strip()[:100]
    if not q:
        return []
    pattern = _like(q.lower())
    return (db.query(Asset).filter(Asset.company_id == source.company_id, Asset.id != source.id,
                                   Asset.merged_into_asset_id.is_(None))
            .filter(or_(func.lower(Asset.asset_tag).like(pattern, escape="\\"),
                        func.lower(Asset.name).like(pattern, escape="\\"),
                        func.lower(func.coalesce(Asset.hostname, "")).like(pattern, escape="\\"),
                        func.lower(func.coalesce(Asset.serial_number, "")).like(pattern, escape="\\")))
            .order_by(Asset.asset_tag).limit(MAX_CANDIDATES).all())


def _by_tag(db: Session, tag: str, company_id: int) -> Asset | None:
    tag = tag.strip()
    if not tag or len(tag) > MAX_TAG or "\x00" in tag:
        return None
    return db.query(Asset).filter(Asset.company_id == company_id, func.lower(Asset.asset_tag) == tag.lower()).first()


def _page(request: Request, db: Session, user: User, source: Asset, *, q: str = "", into: str = "",
          errors: list | None = None, status_code: int = 200) -> Response:
    errors = list(errors or [])
    target = None
    preview = None
    matches: list[Asset] = []
    if into.strip():
        target = _by_tag(db, into, source.company_id)
        if target is None:
            errors.append(FieldError(f"No asset with the tag {into.strip()[:MAX_TAG]} was found in the same company.", "into"))
        elif target.id == source.id:
            errors.append(FieldError("An asset cannot be merged into itself.", "into"))
            target = None
        else:
            preview = asset_merge.preview(db, source, target, user)
            for message in preview.problems:
                errors.append(FieldError(message, "into"))
    elif q.strip():
        matches = _candidates(db, source, q)
    ok = target is not None and preview is not None and not preview.problems
    return render(request, "asset_merge.html", status_code=status_code, nav="assets",
                  title=f"Merge {source.asset_tag}", source=source, target=target if ok else None, preview=preview,
                  q=q, into=into, matches=matches, errors=errors,
                  differences=asset_merge.comparison(db, source, target, user, preview) if ok else (),
                  keys=asset_merge.source_keys(db, source, target) if ok else (),
                  revision=asset_merge.revision(db, source, target, preview) if ok else "",
                  max_candidates=MAX_CANDIDATES, labels=asset_merge.FILL_LABELS)


@router.get("/assets/{asset_id}/merge")
def merge_page(request: Request, asset_id: int, q: str = "", into: str = "", db: Session = Depends(get_db),
               user: User = Depends(user_dep("editor"))) -> Response:
    source = _source(db, asset_id, user)
    if source.merged_into_asset_id is not None:
        request.session["flash"] = f"{source.asset_tag} has already been merged into another asset."
        return RedirectResponse(f"/assets/{source.id}", status_code=303)
    return _page(request, db, user, source, q=q[:100], into=into[:MAX_TAG])


@router.post("/assets/{asset_id}/merge")
def merge_asset(request: Request, asset_id: int, db: Session = Depends(get_db),
                user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                form: dict[str, str] = Depends(form_fields)) -> Response:
    source = _source(db, asset_id, user)
    target_id = parse_id(form.get("into_id"))
    target = (db.query(Asset).filter(Asset.company_id == source.company_id, Asset.id == target_id).one_or_none()
              if target_id is not None else None)
    if target is None:
        return _page(request, db, user, source, errors=[FieldError("Choose the asset that stays.", "into")],
                     status_code=400)
    try:
        reason = " ".join(form.get("reason", "").split())
        if len(reason) > 200:
            raise asset_merge.MergeError("Use at most 200 characters for the reason.")
        moved = asset_merge.merge(db, source, target, user, expected=form.get("revision", ""), reason=reason)
    except asset_merge.ChangedPair:
        return _page(request, db, user, source, into=target.asset_tag, status_code=409,
                     errors=[FieldError("These records changed. Review the current values before confirming.", "into")])
    except asset_merge.MergeError as exc:
        return _page(request, db, user, source, into=target.asset_tag, errors=[FieldError(str(exc), "into")],
                     status_code=400)
    total = sum(moved.values())
    request.session["flash"] = (f"{source.asset_tag} was merged into {target.asset_tag}. "
                                f"{total} linked record{'' if total == 1 else 's'} moved.")
    return RedirectResponse(f"/assets/{target.id}", status_code=303)
