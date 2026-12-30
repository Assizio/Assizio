"""Admin, Setup / Implementation mode (#697): calm staged onboarding, readiness checklist, baseline and go-live.

Built-in Admins only. Every state change requires CSRF, is per-company (the admin's company), and is audited.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import security
from app.deps import get_db, user_dep
from app.models import User
from app.platform.services import implementation_mode
from app.templating import render

router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/setup"


@router.get(PAGE)
def setup_mode_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Go-Live Readiness Checklist and Setup Mode controls for the admin's company."""
    checklist = implementation_mode.readiness(db, user.company_id)
    return render(
        request,
        "admin_setup.html",
        nav="setup_mode",
        checklist=checklist,
        state=checklist.state,
    )


@router.post(PAGE + "/enter")
def enter_setup_mode(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Enable Setup Mode for the admin's company, pausing outbound digests and weekly suggestion pings."""
    implementation_mode.enter(db, user.company_id, user.email)
    db.commit()
    request.session["flash"] = (
        "Setup mode is now active. Scheduled outbound alert digests and weekly suggestion pings are paused."
    )
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/exit")
def exit_setup_mode(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Exit Setup Mode and resume normal live operations for the admin's company."""
    implementation_mode.exit_mode(db, user.company_id, user.email)
    db.commit()
    request.session["flash"] = (
        "Setup mode ended. Live operations are now active and scheduled alerts will run on their normal schedules."
    )
    return RedirectResponse(PAGE, status_code=303)


@router.post(PAGE + "/baseline")
def baseline_day1_findings(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Baseline pre-existing Day-1 findings and apply initial confirmation grace before going live."""
    counts = implementation_mode.baseline_findings(db, user.company_id, user.email)
    db.commit()
    total = counts["total_baselined"]
    grace = counts["grace_applied"]
    if total or grace:
        parts = []
        if total:
            parts.append(f"baselined {total} pre-existing {'finding' if total == 1 else 'findings'}")
        if grace:
            parts.append(f"applied initial confirmation grace to {grace} owned {'asset' if grace == 1 else 'assets'}")
        request.session["flash"] = "Setup baseline complete: " + " and ".join(parts) + "."
    else:
        request.session["flash"] = "Nothing to baseline — no open Day-1 findings or unscheduled owned assets found."
    return RedirectResponse(PAGE, status_code=303)
