"""The tag list (2.44.0, issue #82; docs/TAG-ACCESS-SPEC.md): /admin/tags, in every edition from #1007.

Add, rename and delete the tags assets carry. Every route is for Admins with no limit (user_dep("admin") refuses limited
people by default) and custom roles that manage tags. Tag rules and limiting a person or team by tag are paid
(ee/intelligence/register/routes/tags_admin.py): with them licensed, the rules show on this page as a panel.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.deps import form_fields, get_db, user_dep
from app.models import Asset, AssetTag, TagRule, User
from app.platform import extensions
from app.platform.services import companies
from app.platform.services import entitlements as entitlement_service
from app.register.services import tags as tag_service
from app.security import require_csrf
from app.templating import render

router = APIRouter()
PAGE = "/admin/tags"


def _counts(db: Session, user: User) -> dict[int, dict[str, int]]:
    """Per tag: assets carrying it by hand and by rule. The list of tags is shared, but only an Owner is told about the
    assets of other companies."""
    query = (db.query(AssetTag.tag_id, AssetTag.rule_id.is_(None), func.count(func.distinct(AssetTag.asset_id)))
             .group_by(AssetTag.tag_id, AssetTag.rule_id.is_(None)))
    if not companies.may_switch(user):
        query = query.join(Asset, Asset.id == AssetTag.asset_id).filter(
            Asset.company_id == companies.own_company(db, user))
    out: dict[int, dict[str, int]] = {}
    for tag_id, by_hand, count in query.all():
        out.setdefault(tag_id, {"hand": 0, "rule": 0})["hand" if by_hand else "rule"] += count
    return out


def _flash(request: Request, text: str) -> None:
    request.session["flash"] = text


@router.get(PAGE)
def tags_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin"))) -> Response:
    panel: dict[str, Any] = {"rules_template": None}
    panel.update(extensions.load().record_context(
        "tag_list", entitlements=entitlement_service.current(request), db=db, user=user))
    return render(request, "admin_tags.html", nav="tags", tags=tag_service.all_tags(db), counts=_counts(db, user),
                  rule_tag_ids=set(db.scalars(select(TagRule.tag_id))), **panel)


@router.post(PAGE + "/new")
def tag_new(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
            _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        tag = tag_service.create_tag(db, form.get("name", ""), user.email)
    except tag_service.TagError as exc:
        db.rollback()
        _flash(request, str(exc))
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    _flash(request, f"Tag {tag.name} added.")
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/{tag_id}/rename")
def tag_rename(tag_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
               _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        tag = tag_service.rename_tag(db, tag_id, form.get("name", ""), user.email)
    except tag_service.TagError as exc:
        db.rollback()
        _flash(request, str(exc))
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    _flash(request, f"Tag renamed to {tag.name}.")
    return RedirectResponse(PAGE, status_code=303)


def _paid_hint(exc: tag_service.TagError) -> str:
    """A rule or limit left from a paid edition still holds its tag, but cannot be changed without that edition."""
    if isinstance(exc, tag_service.TagInUse) and not entitlement_service.active_can_write(entitlement_service.INTELLIGENCE):
        return " Changing tag rules and limits needs Assizio Intelligence."
    return ""


@router.post(PAGE + "/{tag_id}/delete")
def tag_delete(tag_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
               _csrf: object = Depends(require_csrf)) -> Response:
    try:
        tag_service.delete_tag(db, tag_id, user.email, viewer=user)
    except tag_service.TagError as exc:
        db.rollback()
        _flash(request, str(exc) + _paid_hint(exc))
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    _flash(request, "Tag deleted.")
    return RedirectResponse(PAGE, status_code=303)


