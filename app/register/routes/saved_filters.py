"""Saved filters per person (2.22.0): save, open and delete named views of the asset list.

POST /assets/saved-filters          csrf_token, name, query (the list's query string); saves or replaces
POST /assets/saved-filters/{id}/delete
POST /assets/saved-filters/shared/{id}/rename   (2.43.0) admins rename a shared filter; its query never changes
The first two need viewer or above (staff never see the asset list) and act only on the person's own filters. The list
page shows them (routes/assets.asset_list adds ``saved_filters`` and ``current_query``).
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import User
from app.security import require_csrf
from app.platform.services import audit
from app.register.services import list_views, saved_filters
from app.register.routes.assets import SORT_FIELDS
from app.deps import form_fields, get_db, user_dep

router = APIRouter()


@router.post("/assets/saved-filters")
def save_filter(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
                _csrf: None = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    raw_query = str(form.get("query") or "").strip().lstrip("?")
    back = "/assets" + (f"?{raw_query}" if raw_query and len(raw_query) <= saved_filters.MAX_QUERY else "")
    try:
        saved, created = saved_filters.save(db, user, form.get("name", ""), raw_query, SORT_FIELDS)
        db.commit()
    except saved_filters.SavedFilterError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    except IntegrityError:  # the same name saved twice at once
        db.rollback()
        request.session["flash"] = "That name was just used for another filter. Try again."
        return RedirectResponse(back, status_code=303)
    request.session["flash"] = f'Saved filter "{saved.name}" {"saved" if created else "updated"}.'
    return RedirectResponse(f"/assets?{saved.query}", status_code=303)


@router.post("/assets/saved-filters/{filter_id}/delete")
def delete_filter(request: Request, filter_id: str, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("viewer")), _csrf: None = Depends(require_csrf)) -> Response:
    saved = saved_filters.delete(db, user, filter_id)
    if saved is None:
        raise HTTPException(status_code=404, detail="Saved filter not found")
    name = saved.name
    db.commit()
    request.session["flash"] = f'Saved filter "{name}" deleted.'
    return RedirectResponse("/assets", status_code=303)


@router.post("/assets/saved-filters/shared/{filter_id}/rename")
def rename_shared_filter(request: Request, filter_id: str, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin")), _csrf: None = Depends(require_csrf),
                         form: dict[str, str] = Depends(form_fields)) -> Response:
    """Rename a shared filter (2.43.0). Admins only; the filter's query and key stay as they are."""
    back = str(form.get("next") or "")
    back = back if back in ("/reports/coverage-gaps", "/assets") else "/reports/coverage-gaps"
    try:
        saved = saved_filters.rename_shared(db, user, filter_id, form.get("name", ""))
        audit.record(db, user.email, "rename", "saved_filter", saved.id, f"Renamed a shared filter to {saved.name}")
        db.commit()
    except saved_filters.SavedFilterError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    except IntegrityError:
        db.rollback()
        request.session["flash"] = "Another shared filter already has that name."
        return RedirectResponse(back, status_code=303)
    request.session["flash"] = f'Shared filter renamed to "{saved.name}".'
    return RedirectResponse(back, status_code=303)


@router.post("/list-views")
def save_list_view(request: Request, action: str = "", db: Session = Depends(get_db),
                   user: User = Depends(user_dep("staff")), _csrf: None = Depends(require_csrf),
                   form: dict[str, str] = Depends(form_fields)) -> Response:
    key = form.get("key", "")
    if (not re.fullmatch(r"/(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)*)?", action)
            or (key in list_views.ASSETS and action != "/assets")):
        raise HTTPException(400, "Choose a local list.")
    if key in list_views.ASSETS:
        from starlette.datastructures import QueryParams

        params = QueryParams(form.get("query", ""))
        if (params.get("sort") and params["sort"] not in SORT_FIELDS) or params.get("dir", "") not in ("", "asc", "desc"):
            raise HTTPException(400, "Choose a supported sort order.")
    try:
        current = list_views.save(db, user, key, form)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "The view changed. Reload before saving again.") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from None
    request.session["flash"] = "Column order saved." if form.get("preference") == "1" else "View saved."
    return RedirectResponse(f"{action}?{current}", status_code=303)
