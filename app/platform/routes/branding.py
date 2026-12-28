"""Admin branding page: the organisation's name, sign-in message, accent colour, logos, favicon and reset.

The page is a form over the branding service and nothing else: the service owns
validation, files and audit, so this module only reads the form, calls it, commits or
rolls back and renders.
"""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import security
from app.models import User
from app.platform.services import branding as brand
from app.platform.services.form_errors import keyed
from app.templating import render
from app.deps import form_fields, form_files, get_db, user_dep

# Every state-changing route in this module needs the session CSRF token.
router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/branding"

# The text fields the form edits, in the order they are rendered.
TEXT_FIELDS = ("organisation_name", "login_message", "primary")

# Form field name -> branding file slot.
UPLOAD_FIELDS = {
    "logo_light": "logo_light",
    "logo_dark": "logo_dark",
    "favicon": "favicon",
}


ERROR_FIELDS = tuple((label, name) for name, label in
                     (brand.TEXT_LABELS | brand.COLOUR_LABELS | brand.FILE_LABELS).items()) + (
    ("White text on the primary colour", "primary"),
)


def _values(saved, submitted: dict[str, str] | None = None) -> dict[str, str]:
    """The text field values the form shows: what was submitted if there was one."""
    current = asdict(saved)
    for key in TEXT_FIELDS:
        if submitted is not None and key in submitted:
            current[key] = submitted[key]
    return current


def _uploads(files: dict[str, bytes]) -> dict[str, bytes]:
    """The upload dict the branding service wants, from the form's file names."""
    return {slot: files.get(field, b"") for field, slot in UPLOAD_FIELDS.items()}


def _page(request: Request, db: Session, *, values: dict[str, str], errors: list[str],
          template: str = "admin_branding.html"):
    """Render the summary, or the edit page. ``branding`` is the saved branding: the preview and the
    file boxes always show what is stored, never an upload that was refused."""
    return render(
        request, template, nav="branding",
        branding=brand.load(db, request.app.state.settings),
        values=values, errors=errors,
        file_labels=brand.FILE_LABELS, size_caps=brand.SIZE_CAPS,
    )


@router.get("/admin/branding")
def branding_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin"))):
    """DDR-017: the saved branding, read-only."""
    return _page(request, db, values=_values(brand.load(db, request.app.state.settings)), errors=[])


@router.get("/admin/branding/edit")
def branding_edit(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin"))):
    """The branding form, filled from the saved branding."""
    return _page(request, db, values=_values(brand.load(db, request.app.state.settings)), errors=[],
                 template="admin_branding_edit.html")


@router.post("/admin/branding")
def save_branding(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin")),
                  form: dict[str, str] = Depends(form_fields),
                  files: dict[str, bytes] = Depends(form_files)):
    """Apply the form through the branding service: commit and redirect, or roll back
    and re-render with the service's messages and the submitted values."""
    settings = request.app.state.settings
    errors = brand.apply_form(db, settings, form, _uploads(files), user.email)
    if errors:
        db.rollback()
        return _page(request, db, values=_values(brand.load(db, settings), submitted=form),
                     errors=[keyed(e, ERROR_FIELDS) for e in errors], template="admin_branding_edit.html")
    db.commit()
    brand.prune_files(db, settings)
    request.session["flash"] = "Branding saved."
    return RedirectResponse(PAGE, status_code=303)


@router.post("/admin/branding/reset")
def reset_branding(request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("admin"))):
    """Back to the Assizio defaults. Uploaded logos and the favicon are deleted."""
    brand.reset(db, user.email)
    db.commit()
    brand.prune_files(db, settings=request.app.state.settings)
    request.session["flash"] = "Branding reset to the Assizio defaults."
    return RedirectResponse(PAGE, status_code=303)
