"""First-Discovery Report & Onboarding-vs-Now Pilot Diff routes (Wave 21, Item 28 / #587).

- ``GET /reports/first-discovery``: Viewers and up (or custom roles with ``see_reports``), respecting tag limits.
- ``POST /reports/first-discovery/snapshot``: Built-in Admins only (CSRF-protected), captures an audited baseline.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import security
from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import User
from app.reporting.services import first_discovery
from app.templating import render

router = APIRouter()

PAGE = "/reports/first-discovery"


@router.get(PAGE)
def first_discovery_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    """Executive First-Discovery Report with three-valued evidence states and onboarding-vs-now pilot deltas."""
    baseline_id = parse_id(request.query_params.get("baseline_id"))
    report = first_discovery.build_report(db, user, baseline_id=baseline_id)
    return render(
        request,
        "first_discovery_report.html",
        nav="first_discovery",
        report=report,
        can_capture_snapshot=(user.role == "admin" and not report.scoped_by_tags),
    )


@router.post(PAGE + "/snapshot", dependencies=[Depends(security.require_csrf)])
def capture_first_discovery_snapshot(
    request: Request,
    db: Session = Depends(get_db),
    form: dict = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Capture an audited First-Discovery baseline or pilot check-in snapshot."""
    kind = str(form.get("kind") or "milestone").strip().lower()
    if kind not in first_discovery.SNAPSHOT_KINDS:
        kind = "milestone"
    label = str(form.get("label") or "").strip()
    snap = first_discovery.capture_snapshot(db, user.company_id, user, kind=kind, label=label)
    db.commit()
    request.session["flash"] = f"Captured First-Discovery snapshot: {snap.label}."
    return RedirectResponse(f"{PAGE}?baseline_id={snap.id}", status_code=303)
