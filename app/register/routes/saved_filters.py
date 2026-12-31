"""Saved filters per person (2.22.0): save, open and delete named views of the asset list.

POST /assets/saved-filters          csrf_token, name, query (the list's query string); saves or replaces
POST /assets/saved-filters/{id}/delete
POST /assets/saved-filters/shared/{id}/rename   (2.43.0) admins rename a shared filter; its query never changes
The first two need viewer or above (staff never see the asset list) and act only on the person's own filters. The list
page shows them (routes/assets.asset_list adds ``saved_filters`` and ``current_query``).
"""
from __future__ import annotations

import re
from urllib.parse import urlencode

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
from app.templating import render

router = APIRouter()

_LOCAL_ACTION_RE = re.compile(r"/(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]*)*)?")


def _safe_action(action: str, key: str) -> str:
    if not _LOCAL_ACTION_RE.fullmatch(action) or (key in list_views.ASSETS and action != "/assets"):
        raise HTTPException(400, "Choose a local list.")
    return action


def _manage_redirect(key: str, action: str) -> str:
    return "/list-views/manage?" + urlencode({"key": key, "action": action})


def _list_redirect(key: str, action: str, *, all_param: bool = False) -> str:
    params: list[tuple[str, str]] = []
    if key in list_views.ASSETS and key != "assets":
        params.append(("area", key[7:]))
    if all_param:
        params.append(("all", "1"))
    return action + ("?" + urlencode(params) if params else "")


def _list_label(key: str) -> str:
    if key in list_views.ASSETS and key != "assets":
        return "Assets: " + key[7:].replace("_", " ")
    return key.replace("_", " ").capitalize()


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


@router.post("/assets/saved-filters/{filter_id}/rename")
def rename_filter(request: Request, filter_id: str, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("viewer")), _csrf: None = Depends(require_csrf),
                  form: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        saved = saved_filters.rename_own(db, user, filter_id, form.get("name", ""))
        db.commit()
    except saved_filters.SavedFilterError as exc:
        db.rollback()
        if str(exc) == "Saved filter not found.":
            raise HTTPException(status_code=404, detail="Saved filter not found") from None
        request.session["flash"] = str(exc)
        return RedirectResponse("/assets", status_code=303)
    except IntegrityError:
        db.rollback()
        request.session["flash"] = "You already have a saved filter with that name."
        return RedirectResponse("/assets", status_code=303)
    request.session["flash"] = f'Saved filter renamed to "{saved.name}".'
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
    _safe_action(action, key)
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


@router.get("/list-views/manage")
def manage_list_views_page(
    request: Request,
    key: str = "",
    action: str = "",
    query: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
) -> Response:
    """No-JS management page for a list's personal views (rename, default, share, delete, reset columns)."""
    _safe_action(action, key)
    if not list_views._allowed(db, user, key):
        raise HTTPException(403, "This list is unavailable. Go to Home and choose another list.")
    opts = list_views.options(db, user, key, action)
    return render(
        request,
        "list_views_manage.html",
        list_key=key,
        list_label=_list_label(key),
        action=action,
        back_url=_list_redirect(key, action),
        current_query=query,
        own_views=opts.get("own_views", []),
        shared_views=[v for v in opts.get("views", []) if v.get("shared")],
        teams=opts.get("teams", []),
        can_share=opts.get("can_share", False),
        own_count=opts.get("own_view_count", 0),
        max_views=opts.get("max_views", saved_filters.MAX_PER_PERSON),
        has_column_pref=opts.get("has_column_pref", False),
        save_url=opts.get("save_url", ""),
        db=db,
        user=user,
    )


@router.post("/list-views/{view_id}/update")
def update_list_view(
    request: Request,
    view_id: str,
    action: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
    _csrf: None = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    key = form.get("key", "")
    _safe_action(action, key)
    back = _manage_redirect(key, action) if form.get("return_to") == "manage" else _list_redirect(key, action)
    if key in list_views.ASSETS and form.get("update_query") == "1":
        from starlette.datastructures import QueryParams

        params = QueryParams(form.get("query", ""))
        if (params.get("sort") and params["sort"] not in SORT_FIELDS) or params.get("dir", "") not in ("", "asc", "desc"):
            raise HTTPException(400, "Choose a supported sort order.")
    try:
        updated = list_views.update_view(db, user, key, view_id, form)
        db.commit()
    except IntegrityError:
        db.rollback()
        request.session["flash"] = "Another view on this list already has that name."
        return RedirectResponse(back, status_code=303)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    request.session["flash"] = f'View "{updated.name}" updated.'
    return RedirectResponse(back, status_code=303)


@router.post("/list-views/{view_id}/default")
def toggle_default_list_view(
    request: Request,
    view_id: str,
    action: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
    _csrf: None = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    key = form.get("key", "")
    _safe_action(action, key)
    back = _manage_redirect(key, action) if form.get("return_to") == "manage" else _list_redirect(key, action)
    make_default = form.get("default") == "1"
    updated = list_views.set_default(db, user, key, view_id, make_default)
    db.commit()
    request.session["flash"] = (
        f'"{updated.name}" is now your default view.'
        if make_default
        else f'"{updated.name}" is no longer your default view.'
    )
    return RedirectResponse(back, status_code=303)


@router.post("/list-views/{view_id}/delete")
def delete_list_view(
    request: Request,
    view_id: str,
    action: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
    _csrf: None = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    key = form.get("key", "")
    _safe_action(action, key)
    back = _manage_redirect(key, action) if form.get("return_to") == "manage" else _list_redirect(key, action, all_param=True)
    removed = list_views.delete(db, user, key, view_id)
    if removed is None:
        raise HTTPException(404, "View not found.")
    name = removed.name
    db.commit()
    request.session["flash"] = f'View "{name}" deleted.'
    return RedirectResponse(back, status_code=303)


@router.post("/list-views/column-preference/reset")
def reset_column_preference(
    request: Request,
    action: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
    _csrf: None = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    key = form.get("key", "")
    _safe_action(action, key)
    back = _manage_redirect(key, action) if form.get("return_to") == "manage" else _list_redirect(key, action, all_param=True)
    cleared = list_views.clear_column_preference(db, user, key)
    db.commit()
    request.session["flash"] = "Saved column order reset to default." if cleared else "Column order is already using defaults."
    return RedirectResponse(back, status_code=303)
