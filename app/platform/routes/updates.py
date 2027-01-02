"""Admin-only update notifier, rolled-up changelog, and one-click host upgrade control (DDR-054).

Strictly restricted to unrestricted built-in Administrators (``user_dep("admin")``). Non-Admins,
custom roles, and tag-limited Admins receive HTTP 403. Every state-changing POST requires CSRF
and records an audit event.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import hosting, security
from app.deps import form_fields, get_db, user_dep
from app.models import User
from app.platform.services import update_check
from app.templating import render

router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/updates"
_ALLOWED_RETURN_PATHS = {"/admin/updates", "/admin/setup?stage=go_live", "/admin/setup"}


def _safe_return_path(raw: str | None) -> str:
    candidate = (raw or "").strip()
    return candidate if candidate in _ALLOWED_RETURN_PATHS else PAGE


@router.get(PAGE)
def updates_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Settings -> System -> Updates (DDR-054)."""
    snap = update_check.status_snapshot(db)
    return render(
        request,
        "admin_updates.html",
        nav="updates",
        snap=snap,
        maintenance_days=update_check.MAINTENANCE_DAYS,
        maintenance_windows=update_check.MAINTENANCE_WINDOWS,
    )


@router.post(PAGE + "/check")
def check_updates_now(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Trigger a manual update check (Core static feed or Intelligence signed lease refresh)."""
    if hosting.hosted():
        request.session["flash"] = "Update checks are managed automatically in hosted mode."
        return RedirectResponse(PAGE, status_code=303)
    outcome = update_check.run_check(request.app, db, actor=user.email, force=True)
    db.commit()
    request.session["flash"] = outcome.message
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/request")
def request_upgrade(
    request: Request,
    db: Session = Depends(get_db),
    form: dict[str, str] = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Queue a version-only upgrade intent for the opt-in host-side upgrade agent."""
    if hosting.hosted():
        request.session["flash"] = "Self-hosted upgrades are managed automatically in hosted mode."
        return RedirectResponse(PAGE, status_code=303)

    if str(form.get("confirm_restart") or "").strip().lower() != "yes":
        request.session["flash"] = "Confirm the brief restart checkbox before starting an upgrade."
        return RedirectResponse(PAGE, status_code=303)

    target_version = str(form.get("target_version") or "").strip()
    try:
        req = update_check.queue_upgrade_request(db, target_version, user.email)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = (
        f"Queued upgrade to {req['target_version']}. The host upgrade agent checks every 60 seconds, "
        "verifies the Cosign signature, and takes a PostgreSQL backup before restarting."
    )
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/cancel")
def cancel_upgrade(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Cancel a queued (not yet running) host upgrade request."""
    if hosting.hosted():
        request.session["flash"] = "Self-hosted upgrades are managed automatically in hosted mode."
        return RedirectResponse(PAGE, status_code=303)
    try:
        cancelled = update_check.cancel_upgrade_request(db, user.email)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = (
        "Cancelled the pending upgrade request." if cancelled else "No pending upgrade request to cancel."
    )
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/settings")
def save_core_update_settings(
    request: Request,
    db: Session = Depends(get_db),
    form: dict[str, str] = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Toggle opt-in daily static release checks for Assizio Core (defaults to Off)."""
    target = _safe_return_path(form.get("next"))
    if hosting.hosted():
        request.session["flash"] = "Update checks are managed automatically in hosted mode."
        return RedirectResponse(target, status_code=303)

    enabled = str(form.get("core_check_enabled") or "").strip().lower() in ("1", "true", "yes", "on")
    try:
        changed = update_check.set_core_check_enabled(db, enabled, user.email)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(target, status_code=303)
    db.commit()
    if changed:
        request.session["flash"] = (
            "Daily Assizio Core update checks are now enabled."
            if enabled
            else "Daily Assizio Core update checks are now disabled (zero outbound traffic)."
        )
    else:
        request.session["flash"] = "Update check setting unchanged."
    return RedirectResponse(target, status_code=303)


@router.post(PAGE + "/maintenance")
def save_maintenance_window(
    request: Request,
    db: Session = Depends(get_db),
    form: dict[str, str] = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Save preferred weekly UTC maintenance window when running in HOSTED_MODE=on."""
    if not hosting.hosted():
        request.session["flash"] = "Maintenance windows apply to Assizio Hosted instances."
        return RedirectResponse(PAGE, status_code=303)
    try:
        saved = update_check.save_maintenance_window(
            db,
            str(form.get("day") or ""),
            str(form.get("window") or ""),
            user.email,
        )
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(PAGE, status_code=303)
    db.commit()
    request.session["flash"] = (
        f"Saved preferred maintenance window: {saved['day'].capitalize()} {saved['window']} UTC."
    )
    return RedirectResponse(PAGE, status_code=303)
