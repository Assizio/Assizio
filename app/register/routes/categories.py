"""Admin categories page: the ordered list of categories, plus add, edit, reorder,
hide/restore and delete.

The page is a form over app/register/services/categories.py (FINAL 1.4.0): this module only reads
the form, calls the service, commits or rolls back, flashes and renders. A refused
change re-renders the page it came from (validation) or flashes the message and
redirects back (the small table buttons), as everywhere else in the app.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import constants, security
from app.models import Category, User
from app.register.services import areas, categories, category_icons
from app.collaboration.services import confirmations
from app.platform.services.form_errors import FieldError, keyed, mark
from app.templating import render
from app.deps import form_fields, form_values, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/categories"

# Human labels for constants.OPTIONAL_ASSET_FIELDS, the same wording the asset form
# uses, so a tick box here names what the admin sees on an asset form.
FIELD_LABELS: dict[str, str] = {
    "purchase_date": "Purchase date",
    "purchase_cost": "Purchase cost",
    "currency": "Currency",
    "purchase_order": "Purchase order",
    "warranty_start": "Warranty start",
    "warranty_end": "Warranty end",
    "serial_number": "Serial number",
    "manufacturer": "Manufacturer",
    "model": "Model",
    "hostname": "Hostname",
    "mac_addresses": "MAC addresses",
    "ip_addresses": "IP addresses",
    "entra_device_id": "Entra device ID",
    "os_name": "Operating system",
    "os_version": "Operating system version",
    "support_end": "Support end",
    "disposal_method": "Disposal method",
    "disposal_evidence": "Disposal evidence (old text)",
    "disposal_performed_by": "Disposal done by",
    "sanitisation_level": "Sanitisation level",
    "disposal_destination": "Disposal destination",
    "disposal_carrier": "Disposal carrier",
    "disposal_recycler": "Disposal recycler",
    "end_of_life": "End of life",
    "deployed_date": "Deployed date",
    "assigned_user_id": "Assigned user",
    "location_id": "Location",
    "supplier_id": "Supplier",
}


def _field_choices() -> list[tuple[str, str]]:
    """Tick boxes for "fields that do not apply": every hideable optional field."""
    return [(field, FIELD_LABELS[field]) for field in constants.OPTIONAL_ASSET_FIELDS]


def _entry_or_404(db: Session, key: str):
    """The registry entry for a category key, or a branded 404 page when it is unknown."""
    registry = categories.registry(db)
    if not registry.is_known(key):
        raise HTTPException(404, "Category not found")
    return registry.entries[key]


# Opening words of each CategoryError message about one field (the message wording stays the service's).
ERROR_FIELDS = (("Label", "label"), ("A category called", "label"), ("Tag prefix", "tag_prefix"),
                ("The tag prefix", "tag_prefix"), ("Assets in another category", "tag_prefix"),
                ("Each subtype", "subtypes"), ("A subtype", "subtypes"), ("At most", "subtypes"),
                ("Unknown field", "hidden_fields"), ("Key must", "key"), ("A category with the key", "key"),
                ("Choose an icon", "icon"))


def _months_errors(errors: list) -> list:
    mark(errors, 0, "confirm_every_months")
    return errors


# 2.51.0 (docs/PEOPLE-AREAS-SPEC.md call 12): the area of a custom category is one of the areas, chosen on its form.
AREA_ERROR = "Choose an area from the list."


def _area_choices() -> list[tuple[str, str]]:
    return [(key, label) for key, (label, _categories) in areas.AREAS.items()]


def _set_area(db: Session, key: str, chosen: str) -> dict | None:
    """Set a custom category's area on its row and return the change ({"area": [old, new]}, area keys), or None when
    it is unchanged. The save writes it into its one audit entry (3.13.0, #541: an audit entry is never edited)."""
    row = db.get(Category, key)
    assert row is not None
    old = areas.area_of(key, row.area)
    if old == chosen:
        return None
    row.area = chosen
    return {"area": [old, chosen]}


def _list_page(request: Request, db: Session, errors: list[str] | None = None,
               submitted: dict[str, str] | None = None, hidden: list[str] | None = None):
    """Render the list page, with the add form below the table."""
    values: dict = {}
    if submitted is not None:
        values = {"label": submitted.get("label", ""), "tag_prefix": submitted.get("tag_prefix", ""),
                  "key": submitted.get("key", ""), "subtypes": submitted.get("subtypes", ""),
                  "hidden_fields": hidden or [], "icon": category_icons.stored(submitted.get("icon"))}
    reg = categories.registry(db)
    return render(
        request, "admin_categories.html", nav="categories",
        entries=reg.entries,
        category_symbols={key: category_icons.symbol(entry.icon) for key, entry in reg.entries.items()},
        counts=categories.usage_counts(db),
        field_choices=_field_choices(),
        icon_choices=category_icons.choices(),
        errors=errors or [],
        values=values,
    )


def _edit_page(request: Request, db: Session, entry, errors: list[str] | None = None,
               submitted: dict[str, str] | None = None, hidden: list[str] | None = None):
    """Render the edit form for one category, with how many assets are in it."""
    row = db.get(Category, entry.key)
    current_area = areas.area_of(entry.key, row.area if row is not None else None)
    if submitted is None:
        months = "" if row is None or row.confirm_every_months is None else str(row.confirm_every_months)
        values = {"label": entry.label, "tag_prefix": entry.tag_prefix,
                  "subtypes": "\n".join(entry.subtypes), "hidden_fields": list(entry.hidden_fields),
                  "confirm_every_months": months, "icon": entry.icon, "area": current_area}
    else:
        sent_area = submitted.get("area")
        values = {"label": submitted.get("label", ""), "tag_prefix": submitted.get("tag_prefix", ""),
                  "subtypes": submitted.get("subtypes", ""), "hidden_fields": hidden or [],
                  "confirm_every_months": submitted.get("confirm_every_months", ""),
                  "icon": category_icons.stored(submitted.get("icon")),
                  "area": sent_area if sent_area in areas.AREAS else current_area}
    return render(
        request, "admin_category_form.html", nav="categories",
        entry=entry,
        asset_count=categories.usage_counts(db).get(entry.key, 0),
        field_choices=_field_choices(),
        hidden_labels=[FIELD_LABELS.get(f, f) for f in entry.hidden_fields],
        icon_choices=category_icons.choices(),
        relabels=[(FIELD_LABELS.get(f, f), label) for f, label in entry.field_labels.items()],
        area_choices=_area_choices(),
        area_label=areas.AREAS[current_area][0],
        errors=errors or [],
        values=values,
    )


@router.get(PAGE)
def categories_page(request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin"))):
    """Every category in rank order, with its prefix, subtype count, status and asset count."""
    return _list_page(request, db)


@router.post(PAGE)
def add_category(request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("admin")),
                 form: dict[str, str] = Depends(form_fields),
                 values: dict[str, list[str]] = Depends(form_values)):
    """Add a custom category at the end of the list; a refused change re-renders with what was typed."""
    try:
        row: Category = categories.add(
            db, form.get("label", ""), form.get("tag_prefix", ""), form.get("subtypes", ""),
            values.get("hidden_fields", []), user.email, key=(form.get("key") or "").strip() or None,
            icon=form.get("icon"))
    except categories.CategoryError as exc:
        db.rollback()
        return _list_page(request, db, errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form,
                          hidden=values.get("hidden_fields", []))
    months_errors = confirmations.set_category_months(db, row, form.get("confirm_every_months"), user.email)
    if months_errors:
        db.rollback()
        return _list_page(request, db, errors=_months_errors(months_errors), submitted=form,
                          hidden=values.get("hidden_fields", []))
    db.commit()
    request.session["flash"] = f"Added category {row.label}."
    return RedirectResponse(PAGE, status_code=303)


@router.get(f"{PAGE}/{{key}}/edit")
def edit_page(request: Request, key: str, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin"))):
    """The edit form for one category: label, tag prefix and subtype suggestions."""
    return _edit_page(request, db, _entry_or_404(db, key))


@router.post(f"{PAGE}/{{key}}/edit")
def save_edit(request: Request, key: str, db: Session = Depends(get_db),
              user: User = Depends(user_dep("admin")),
              form: dict[str, str] = Depends(form_fields),
              values: dict[str, list[str]] = Depends(form_values)):
    """Edit a category. Built-ins keep their field rules, so their tick boxes are not read."""
    entry = _entry_or_404(db, key)
    hidden = None if entry.built_in else values.get("hidden_fields", [])
    # An area is only read when the form sends one (the built-in form does not), and only for a custom category.
    chosen = form.get("area") if "area" in form else None
    if chosen is not None and (entry.built_in or chosen not in areas.AREAS):
        db.rollback()
        return _edit_page(request, db, entry, errors=[FieldError(AREA_ERROR, "area")], submitted=form,
                          hidden=values.get("hidden_fields", []))
    area_change = _set_area(db, key, chosen) if chosen is not None else None
    try:
        categories.update(db, key, form.get("label", ""), form.get("tag_prefix", ""),
                          form.get("subtypes", ""), user.email, hidden_fields=hidden, icon=form.get("icon"),
                          extra_changes=area_change)
    except categories.CategoryError as exc:
        db.rollback()
        return _edit_page(request, db, _entry_or_404(db, key), errors=[keyed(str(exc), ERROR_FIELDS)], submitted=form,
                          hidden=values.get("hidden_fields", []))
    cat_row = db.get(Category, key)
    assert cat_row is not None
    months_errors = confirmations.set_category_months(db, cat_row,
                                                      form.get("confirm_every_months"), user.email)
    if months_errors:
        db.rollback()
        return _edit_page(request, db, _entry_or_404(db, key), errors=_months_errors(months_errors), submitted=form,
                          hidden=values.get("hidden_fields", []))
    db.commit()
    request.session["flash"] = f"Saved {categories.registry(db).label(key)}."
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/move")
def move_category(request: Request, key: str, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin")),
                  form: dict[str, str] = Depends(form_fields)):
    """Swap a category with its neighbour; the reordered table speaks for itself, no flash."""
    try:
        categories.move(db, key, form.get("direction", ""), user.email)
    except categories.CategoryError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/active")
def set_active_category(request: Request, key: str, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin")),
                        form: dict[str, str] = Depends(form_fields)):
    """Offer a category for new assets again, or stop offering it; its assets keep it."""
    activate = form.get("active") == "1"
    label = categories.registry(db).label(key)
    try:
        categories.set_active(db, key, activate, user.email)
    except categories.CategoryError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    if activate:
        request.session["flash"] = f"{label} restored."
    else:
        request.session["flash"] = (f"{label} hidden. Assets in it keep it; "
                                    "it is no longer offered for new assets.")
    db.commit()
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/{{key}}/delete")
def delete_category(request: Request, key: str, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin"))):
    """Delete a custom category no asset uses; the service refuses anything else with a message."""
    label = categories.registry(db).label(key)
    try:
        categories.delete(db, key, user.email)
    except categories.CategoryError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = f"Deleted {label}."
    return RedirectResponse(PAGE, status_code=303)
