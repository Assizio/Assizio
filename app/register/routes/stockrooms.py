"""The Stock page (3.13.0, #203 Stockroom and inventory management; docs/LIFECYCLE-SPEC.md "Stockrooms").

Routes: GET /stock (each stockroom's In stock assets by category and model, with the minimum levels and a Below minimum
badge; anyone who may view assets), POST /stock/levels (add a level, or change the minimum of one that exists),
POST /stock/levels/{level_id}/edit (change a minimum) and POST /stock/levels/{level_id}/delete (Editors, who may edit
assets). Every route needs the ``stockrooms`` module (404 for the page, 403 for a change while it is off). Every POST
keeps require_csrf; a refusal goes back as a flash message, never a 500. The router is ``stockrooms`` in ROUTER_MODULES.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import Location, User
from app.platform.services import modules, permissions
from app.register.services import categories, stockrooms
from app.security import require_csrf
from app.templating import render

router = APIRouter()
PAGE = "/stock"
NAV = "stock"
FORBIDDEN_READ = "You cannot see stock."
FORBIDDEN_EDIT = "You cannot change stock levels."


def _may_read(db: Session, user: User) -> bool:
    return getattr(user, "role", None) not in (None, "staff") and permissions.can(db, user, "assets", "view")


def _may_edit(db: Session, user: User) -> bool:
    return _may_read(db, user) and permissions.can(db, user, "assets", "edit")


def _back(request: Request, message: str) -> RedirectResponse:
    request.session["flash"] = message
    return RedirectResponse(PAGE, status_code=303)


@router.get(PAGE)
def stock_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
               _module: None = Depends(modules.require("stockrooms"))) -> Response:
    if not _may_read(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_READ)
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue
    from app.register.services.search_scope import scope_for

    fields = [Field("name", "Stockroom", "text", Location.name), Field("address", "Address", "text", Location.address)]
    labels = dict(category="Category", model="Model", count="In stock", minimum="Minimum", status="Status")
    query = db.query(Location).filter(Location.is_stockroom.is_(True))
    context = queue(db, user, request, "stock", query, fields, labels, [Location.name, Location.address],
                    [Location.name, Location.id])
    rooms = stockrooms.overview(db, [r.id for r in context.pop("rows")], scope=scope_for(user))
    registry = categories.registry(db)
    can_edit = _may_edit(db, user)
    return render(request, "stock.html", nav=NAV, title="Stock", rooms=rooms, can_edit=can_edit,
                  category_label=registry.label, **context,
                  category_choices=[(k, v[0]) for k, v in registry.active_categories.items()],
                  below_total=sum(len(r.below) for r in rooms),
                  has_locations=bool(db.execute(select(Location.id).limit(1)).first()))


@router.post(PAGE + "/levels")
def add_level(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
              _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
              _module: None = Depends(modules.require("stockrooms"))) -> Response:
    if not _may_edit(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_EDIT)
    location_id = parse_id(fields.get("location_id", ""))
    try:
        if location_id is None:
            raise stockrooms.StockError("Choose a stockroom from the list.")
        stockrooms.save_level(db, user.email, location_id, fields.get("category", ""), fields.get("model", ""),
                              fields.get("minimum", ""))
        db.commit()
    except stockrooms.StockError as exc:
        db.rollback()
        return _back(request, str(exc))
    return _back(request, "Minimum stock saved.")


@router.post(PAGE + "/levels/{level_id}/edit")
def edit_level(level_id: int, request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
               fields: dict[str, str] = Depends(form_fields),
               _module: None = Depends(modules.require("stockrooms"))) -> Response:
    if not _may_edit(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_EDIT)
    try:
        stockrooms.set_minimum(db, user.email, level_id, fields.get("minimum", ""))
        db.commit()
    except stockrooms.StockError as exc:
        db.rollback()
        return _back(request, str(exc))
    return _back(request, "Minimum stock saved.")


@router.post(PAGE + "/levels/{level_id}/delete")
def delete_level(level_id: int, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                 _module: None = Depends(modules.require("stockrooms"))) -> Response:
    if not _may_edit(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, FORBIDDEN_EDIT)
    try:
        stockrooms.remove_level(db, user.email, level_id)
        db.commit()
    except stockrooms.StockError as exc:
        db.rollback()
        return _back(request, str(exc))
    return _back(request, "Minimum stock removed.")


__all__ = ["router"]
