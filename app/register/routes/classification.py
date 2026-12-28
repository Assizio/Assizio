"""Admin classification page: the ordered list of levels, plus add, rename, reorder,
activate/deactivate and delete.

The page is a form over app/register/services/classification.py (FINAL 1.3.0): this module only reads
the form, calls the service, commits or rolls back, flashes and renders. A refused
change re-renders the page it came from (validation) or flashes the message and
redirects back (the small table buttons), as everywhere else in the app.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import security
from app.models import ClassificationLevel, User
from app.register.services import classification
from app.platform.services.form_errors import keyed
from app.templating import render
from app.deps import form_fields, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/classification"


def _get_or_404(db: Session, level_id: int) -> ClassificationLevel:
    """The level, or a branded 404 page when the id does not exist."""
    try:
        return classification.get_level(db, level_id)
    except classification.ClassificationError as exc:
        raise HTTPException(404, "Classification level not found") from exc


def _values(submitted: dict[str, str] | None = None, level: ClassificationLevel | None = None) -> dict[str, str]:
    """The name and description the forms show: what was just typed, else the saved values."""
    if submitted is not None:
        return {"name": submitted.get("name", ""), "description": submitted.get("description", "")}
    if level is not None:
        return {"name": level.name, "description": level.description or ""}
    return {}


# Opening words of each ClassificationError message about one field.
ERROR_FIELDS = (("Name", "name"), ("A level called", "name"), ("Description", "description"))


def _list_page(request: Request, db: Session, errors: list[str] | None = None,
               submitted: dict[str, str] | None = None):
    """Render the list page, with the add form below the table."""
    return render(
        request, "admin_classification.html", nav="classification",
        levels=classification.all_levels(db),
        counts=classification.usage_counts(db),
        errors=errors or [],
        values=_values(submitted),
    )


def _edit_page(request: Request, db: Session, level: ClassificationLevel,
               errors: list[str] | None = None, submitted: dict[str, str] | None = None):
    """Render the edit form for one level, with how many assets carry it."""
    return render(
        request, "admin_classification_form.html", nav="classification",
        level=level,
        asset_count=classification.usage_counts(db).get(level.name, 0),
        errors=errors or [],
        values=_values(submitted, level),
    )


@router.get(PAGE)
def classification_page(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))):
    """Every level in rank order, with its asset count and the buttons the table offers."""
    return _list_page(request, db)


@router.post(PAGE)
def add_level(request: Request, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin")),
              form: dict[str, str] = Depends(form_fields)):
    """Add a level at the end of the list; a refused name re-renders with the typed values."""
    try:
        level = classification.add(db, form.get("name", ""), form.get("description", ""), user.email)
    except classification.ClassificationError as exc:
        db.rollback()
        return _list_page(request, db, errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form)
    db.commit()
    request.session["flash"] = f"Added classification level {level.name}."
    return RedirectResponse(PAGE, status_code=303)


@router.get(f"{PAGE}/{{level_id}}/edit")
def edit_page(request: Request, level_id: int, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin"))):
    """The edit form for one level, naming the assets a rename would relabel."""
    level = _get_or_404(db, level_id)
    return _edit_page(request, db, level)


@router.post(f"{PAGE}/{{level_id}}/edit")
def save_edit(request: Request, level_id: int, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin")),
              form: dict[str, str] = Depends(form_fields)):
    """Rename and/or redescribe a level; the flash reports how many assets were relabelled."""
    _get_or_404(db, level_id)
    try:
        moved = classification.update(db, level_id, form.get("name", ""), form.get("description", ""),
                                      user.email)
    except classification.ClassificationError as exc:
        db.rollback()
        return _edit_page(request, db, _get_or_404(db, level_id), errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form)
    db.commit()
    name = classification.get_level(db, level_id).name
    flash = f"Saved {name}."
    if moved:
        flash += f" {moved} asset{'s' if moved != 1 else ''} relabelled."
    request.session["flash"] = flash
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{level_id}}/move")
def move_level(request: Request, level_id: int, db: Session = Depends(get_db),
               user: User = Depends(user_dep("admin")),
               form: dict[str, str] = Depends(form_fields)):
    """Swap a level with its neighbour; the reordered table speaks for itself, no flash."""
    try:
        classification.move(db, level_id, form.get("direction", ""), user.email)
    except classification.ClassificationError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{level_id}}/active")
def set_active_level(request: Request, level_id: int, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin")),
                     form: dict[str, str] = Depends(form_fields)):
    """Offer a level for new choices again, or stop offering it; its assets keep it."""
    activate = form.get("active") == "1"
    try:
        classification.set_active(db, level_id, activate, user.email)
    except classification.ClassificationError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    name = classification.get_level(db, level_id).name
    if activate:
        request.session["flash"] = f"{name} activated."
    else:
        request.session["flash"] = (f"{name} deactivated. Assets that have it keep it; "
                                    "it is no longer offered for new choices.")
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{level_id}}/delete")
def delete_level(request: Request, level_id: int, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin"))):
    """Delete a level no asset carries; the service refuses anything else with a message."""
    try:
        name = classification.get_level(db, level_id).name
        classification.delete(db, level_id, user.email)
    except classification.ClassificationError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = f"Deleted {name}."
    return RedirectResponse(PAGE, status_code=303)
