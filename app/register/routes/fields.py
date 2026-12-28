"""Admin custom fields page: the ordered list of field definitions, plus add, edit,
reorder, activate/deactivate and delete.

The page is a form over app/register/services/custom_fields.py (FINAL 1.5.0): this module only reads
the form, calls the service, commits or rolls back, flashes and renders. A refused
change re-renders the page it came from (validation) or flashes the message and
redirects back (the small table buttons), as everywhere else in the app. The key and
the type are never posted back to the service, so they cannot change here either.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import security
from app.models import User
from app.register.services import assets, categories, custom_fields
from app.platform.services.form_errors import keyed
from app.templating import render
from app.deps import form_fields, form_values, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/fields"


def _category_choices(db: Session) -> list[tuple[str, str]]:
    """(key, label) for every category, in registry order: the "Applies to" tick boxes."""
    return [(key, entry[0]) for key, entry in categories.registry(db).categories.items()]


def _category_labels(db: Session) -> dict[str, str]:
    """key -> label for every category, so a stored category key can be named in the table."""
    return {key: entry[0] for key, entry in categories.registry(db).categories.items()}


def _field_or_404(db: Session, key: str) -> custom_fields.FieldInfo:
    """The field definition, or a branded 404 page when the key is unknown."""
    field = custom_fields.get(db, key)
    if field is None:
        raise HTTPException(404, "Custom field not found")
    return field


def _add_values(submitted: dict[str, str] | None = None, chosen: list[str] | None = None) -> dict:
    """What the add form shows again after a refusal: exactly what was posted."""
    if submitted is None:
        return {}
    return {"label": submitted.get("label", ""), "type": submitted.get("type", ""),
            "key": submitted.get("key", ""), "help_text": submitted.get("help_text", ""),
            "choices": submitted.get("choices", ""), "categories": chosen or [],
            "required": assets.form_bool(submitted.get("required"))}


def _edit_values(field: custom_fields.FieldInfo, submitted: dict[str, str] | None = None,
                 chosen: list[str] | None = None) -> dict:
    """What the edit form shows: the saved definition, or exactly what was posted."""
    if submitted is None:
        return {"label": field.label, "help_text": field.help_text,
                "choices": "\n".join(field.choices), "categories": list(field.categories),
                "required": field.required}
    return {"label": submitted.get("label", ""), "help_text": submitted.get("help_text", ""),
            "choices": submitted.get("choices", ""), "categories": chosen or [],
            "required": assets.form_bool(submitted.get("required"))}


# Opening words of each CustomFieldError message about one field.
ERROR_FIELDS = (("Label", "label"), ("A field called", "label"), ("Help text", "help_text"),
                ("Unknown category", "categories"), ("Each choice", "choices"), ("A choice", "choices"),
                ("At most", "choices"), ("Choose a field type", "type"), ("Key must", "key"),
                ("A field with the key", "key"))


def _list_page(request: Request, db: Session, errors: list[str] | None = None,
               submitted: dict[str, str] | None = None, chosen: list[str] | None = None):
    """Render the list page, with the add form below the table."""
    return render(
        request, "admin_fields.html", nav="fields",
        fields=custom_fields.definitions(db),
        counts=custom_fields.usage_counts(db),
        category_labels=_category_labels(db),
        category_choices=_category_choices(db),
        types=custom_fields.TYPES,
        errors=errors or [],
        values=_add_values(submitted, chosen),
    )


def _edit_page(request: Request, db: Session, field: custom_fields.FieldInfo,
               errors: list[str] | None = None, submitted: dict[str, str] | None = None,
               chosen: list[str] | None = None):
    """Render the edit form for one field, with how many assets hold a value for it."""
    return render(
        request, "admin_field_form.html", nav="fields",
        field=field,
        category_choices=_category_choices(db),
        asset_count=custom_fields.usage_count(db, field.key),
        errors=errors or [],
        values=_edit_values(field, submitted, chosen),
    )


@router.get(PAGE)
def fields_page(request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("admin"))):
    """Every custom field in rank order, with its type, categories, status and asset count."""
    return _list_page(request, db)


@router.post(PAGE)
def add_field(request: Request, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin")),
              form: dict[str, str] = Depends(form_fields),
              values: dict[str, list[str]] = Depends(form_values)):
    """Add a field at the end of the list; a refused change re-renders with what was posted."""
    try:
        row = custom_fields.add(
            db, form.get("label", ""), form.get("type", ""), values.get("categories", []),
            assets.form_bool(form.get("required")), form.get("help_text", ""),
            form.get("choices", ""), user.email, key=(form.get("key") or "").strip() or None)
    except custom_fields.CustomFieldError as exc:
        db.rollback()
        return _list_page(request, db, errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form,
                          chosen=values.get("categories", []))
    db.commit()
    request.session["flash"] = f"Added custom field {row.label}."
    return RedirectResponse(PAGE, status_code=303)


@router.get(f"{PAGE}/{{key}}/edit")
def edit_page(request: Request, key: str, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin"))):
    """The edit form for one field: label, categories, required, help text and choices."""
    return _edit_page(request, db, _field_or_404(db, key))


@router.post(f"{PAGE}/{{key}}/edit")
def save_edit(request: Request, key: str, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin")),
              form: dict[str, str] = Depends(form_fields),
              values: dict[str, list[str]] = Depends(form_values)):
    """Edit a field. No type is passed to the service, so the key and type cannot change."""
    _field_or_404(db, key)
    try:
        custom_fields.update(
            db, key, form.get("label", ""), values.get("categories", []),
            assets.form_bool(form.get("required")), form.get("help_text", ""),
            form.get("choices", ""), user.email)
    except custom_fields.CustomFieldError as exc:
        db.rollback()
        return _edit_page(request, db, _field_or_404(db, key), errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form,
                          chosen=values.get("categories", []))
    db.commit()
    saved = _field_or_404(db, key)
    request.session["flash"] = f"Saved {saved.label}."
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/move")
def move_field(request: Request, key: str, db: Session = Depends(get_db),
               user: User = Depends(user_dep("admin")),
               form: dict[str, str] = Depends(form_fields)):
    """Swap a field with its neighbour; the reordered table speaks for itself, no flash."""
    try:
        custom_fields.move(db, key, form.get("direction", ""), user.email)
    except custom_fields.CustomFieldError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/active")
def set_active_field(request: Request, key: str, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin")),
                     form: dict[str, str] = Depends(form_fields)):
    """Offer a field on asset forms again, or stop offering it; its stored values are kept."""
    activate = form.get("active") == "1"
    label = _field_or_404(db, key).label
    try:
        custom_fields.set_active(db, key, activate, user.email)
    except custom_fields.CustomFieldError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    if activate:
        request.session["flash"] = f"{label} activated."
    else:
        request.session["flash"] = (f"{label} deactivated. "
                                    "Values already on assets are kept but no longer shown or edited.")
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/delete")
def delete_field(request: Request, key: str, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin"))):
    """Delete a field no asset holds a value for; the service refuses anything else."""
    label = _field_or_404(db, key).label
    try:
        custom_fields.delete(db, key, user.email)
    except custom_fields.CustomFieldError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = f"Deleted {label}."
    return RedirectResponse(PAGE, status_code=303)
