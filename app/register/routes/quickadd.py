"""Inline creation from other forms ("+ New supplier" on the asset form) and the vendor catalogue lookup.

Each POST takes an ordinary form body including `csrf_token` (or the X-CSRF-Token header),
needs the editor role, writes the same audit event as the full page would, and answers
JSON: 201 {"id", "name"} on success or 422 {"errors": [...]} on validation failure.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.models import Location, Supplier, User
from app.security import require_csrf
from app.platform.services import audit
from app.register.services import vendor_catalogue
from app.register.services import suppliers as suppliers_service
from app.deps import form_fields, get_db, user_dep

router = APIRouter()

MAX_FIELD = 5000  # longest single form value accepted here




def _invalid(errors: list[str]) -> JSONResponse:
    return JSONResponse({"errors": errors}, status_code=422)


@router.post("/quick/suppliers")
def quick_supplier(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> JSONResponse:
    form = {key: value[:MAX_FIELD] for key, value in form.items()}
    values, errors = suppliers_service.validate_supplier_form(form, db, None)
    if errors:
        return _invalid(errors)
    supplier = Supplier()
    suppliers_service.apply_values(supplier, values)
    db.add(supplier)
    try:
        db.flush()
    except IntegrityError:  # created twice at once (a double click): the first stands
        db.rollback()
        return _invalid(["A supplier with that name already exists."])
    audit.record(db, user.email, "create", "supplier", supplier.id, f"Created supplier {supplier.name}",
                 changes=audit.diff({}, suppliers_service.supplier_snapshot(supplier)))
    db.commit()
    return JSONResponse({"id": supplier.id, "name": supplier.name}, status_code=201)


@router.post("/quick/locations")
def quick_location(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> JSONResponse:
    from app.register.routes.lookups import _location_snapshot, _validate_location_form

    form = {key: value[:MAX_FIELD] for key, value in form.items()}
    values, errors = _validate_location_form(form, db, None)
    if errors:
        return _invalid(errors)
    location = Location(**values)
    db.add(location)
    try:
        db.flush()
    except IntegrityError:  # created twice at once (a double click): the first stands
        db.rollback()
        return _invalid(["A location with that name already exists."])
    audit.record(db, user.email, "create", "location", location.id, f"Created location {location.name}",
                 changes=audit.diff({}, _location_snapshot(location)))
    db.commit()
    return JSONResponse({"id": location.id, "name": location.name}, status_code=201)


@router.post("/quick/people")
def quick_person(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> JSONResponse:
    """Same rules as /people/new: a directory entry with role viewer and no password (cannot sign in)."""
    from app.register.routes.lookups import _person_snapshot

    form = {key: value[:MAX_FIELD] for key, value in form.items()}
    email = form.get("email", "").strip().lower()
    display_name = form.get("display_name", "").strip()
    department = form.get("department", "").strip()
    errors: list[str] = []
    if not email:
        errors.append("Email is required.")
    elif len(email) > 254 or not suppliers_service.EMAIL_RE.match(email):
        errors.append("Email must look like a valid email address.")
    elif db.query(User).filter(User.email == email).first() is not None:
        errors.append("A person with that email already exists.")
    if not display_name:
        errors.append("Name is required.")
    elif len(display_name) > 200:
        errors.append("Name must be at most 200 characters.")
    if len(department) > 200:
        errors.append("Department must be at most 200 characters.")
    if errors:
        return _invalid(errors)
    person = User(email=email, display_name=display_name, department=department or None,
                  role=constants.DEFAULT_NEW_ROLE, password_hash=None, is_active=True)
    person.company_id = user.company_id  # #851: the company of the person adding them
    db.add(person)
    try:
        db.flush()
    except IntegrityError:  # created twice at once (a double click): the first stands
        db.rollback()
        return _invalid(["A person with that email already exists."])
    audit.record(db, user.email, "create", "person", person.id, f"Created person {person.display_name} ({person.email})",
                 changes=audit.diff({}, _person_snapshot(person)))
    db.commit()
    return JSONResponse({"id": person.id, "name": person.display_name}, status_code=201)


@router.get("/quick/vendor-catalogue")
def vendor_lookup(
    q: str = "",
    user: User = Depends(user_dep("editor")),
) -> JSONResponse:
    """Built-in vendor suggestions for the supplier name box (offline list; no outbound calls)."""
    return JSONResponse({"results": vendor_catalogue.search(q[:100])})
