"""Admin, Setup / Implementation mode (#697, Wave 21 Items 26-27): 7-stage guided onboarding,
per-group finding disposition, Go-Live Preview, initial confirmation grace, and baseline controls.

Built-in Admins only. Every state change requires CSRF, is per-company (the admin's company), and is audited.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import security
from app.collaboration.services import records
from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import Team, User, today_utc
from app.platform.services import implementation_mode, update_check
from app.templating import render

router = APIRouter(dependencies=[Depends(security.require_csrf)])

PAGE = "/admin/setup"


@router.get(PAGE)
def setup_mode_page(
    request: Request,
    stage: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """7-stage Guided Setup Mode split-pane workspace, Per-Group Finding Disposition, and Go-Live Preview."""
    guided = implementation_mode.guided_setup(db, user.company_id, user=user)
    stage_map = {s.key: s for s in guided.stages}
    if stage and stage in stage_map:
        active_stage = stage_map[stage]
    else:
        active_stage = next((s for s in guided.stages if not s.done), guided.stages[-1])
    active_idx = next(i for i, s in enumerate(guided.stages) if s.key == active_stage.key)
    next_stage = guided.stages[active_idx + 1] if active_idx + 1 < len(guided.stages) else None
    teams = list(
        db.scalars(
            select(Team).where(records.team_clause(db, user.company_id)).order_by(Team.name.asc())
        ).all()
    )
    return render(
        request,
        "admin_setup.html",
        nav="setup_mode",
        checklist=guided.readiness,
        guided=guided,
        state=guided.readiness.state,
        active_stage=active_stage,
        next_stage=next_stage,
        teams=teams,
        today_iso=today_utc().isoformat(),
        update_snap=update_check.status_snapshot(db),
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


@router.post(PAGE + "/stage/{stage_key}")
def update_setup_stage(
    stage_key: str,
    request: Request,
    db: Session = Depends(get_db),
    form: dict = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Mark one of the 7 guided setup stages completed, skipped, in progress, or pending."""
    new_status = str(form.get("status") or "").strip().lower()
    note = str(form.get("note") or "").strip()
    return_stage = str(form.get("return_stage") or "").strip()
    try:
        implementation_mode.set_stage_status(db, user.company_id, stage_key, new_status, user, note=note)
    except implementation_mode.SetupModeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        target = f"{PAGE}?stage={return_stage}" if return_stage in implementation_mode.STAGE_KEYS else PAGE
        return RedirectResponse(target, status_code=303)
    db.commit()
    request.session["flash"] = f"Updated setup stage '{stage_key.replace('_', ' ')}' to {new_status.replace('_', ' ')}."
    if return_stage in implementation_mode.STAGE_KEYS:
        return RedirectResponse(f"{PAGE}?stage={return_stage}", status_code=303)
    return RedirectResponse(f"{PAGE}#stage-{stage_key}", status_code=303)


@router.post(PAGE + "/triage")
def triage_finding_group(
    request: Request,
    db: Session = Depends(get_db),
    form: dict = Depends(form_fields),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Apply an audited per-group disposition (investigate, assign team, defer, or accept risk with justification)."""
    rule_key = str(form.get("rule_key") or "").strip()
    severity = str(form.get("severity") or "all").strip().lower()
    disposition = str(form.get("disposition") or "").strip().lower()
    team_id = parse_id(form.get("team_id"))
    raw_defer = str(form.get("defer_until") or "").strip()
    defer_date: date | None = None
    if raw_defer:
        try:
            defer_date = date.fromisoformat(raw_defer)
        except ValueError:
            request.session["flash"] = "Enter a valid deferral date (YYYY-MM-DD)."
            return RedirectResponse(f"{PAGE}#finding-disposition", status_code=303)
    justification = str(form.get("justification") or "").strip()
    try:
        decision = implementation_mode.apply_group_disposition(
            db,
            user.company_id,
            rule_key,
            disposition,
            user,
            severity_filter=severity,
            team_id=team_id,
            defer_until=defer_date,
            justification=justification,
        )
    except implementation_mode.SetupModeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(f"{PAGE}?stage=govern#finding-disposition", status_code=303)
    db.commit()
    label = disposition.replace("_", " ")
    request.session["flash"] = (
        f"Recorded '{label}' for {decision.affected_count} "
        f"{'finding' if decision.affected_count == 1 else 'findings'} in {implementation_mode.rule_label(decision.rule_key)}."
    )
    return RedirectResponse(f"{PAGE}?stage=govern#finding-disposition", status_code=303)


@router.post(PAGE + "/grace")
def apply_setup_grace(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Apply initial confirmation grace to unscheduled owned assets without dismissing findings."""
    try:
        count = implementation_mode.apply_initial_grace(db, user.company_id, user.email)
    except implementation_mode.SetupModeError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(f"{PAGE}?stage=assign#stage-assign", status_code=303)
    db.commit()
    if count:
        request.session["flash"] = (
            f"Applied initial confirmation grace to {count} owned {'asset' if count == 1 else 'assets'}."
        )
    else:
        request.session["flash"] = "No unscheduled owned assets needed initial confirmation grace."
    return RedirectResponse(f"{PAGE}?stage=assign#stage-assign", status_code=303)


@router.post(PAGE + "/baseline")
def baseline_day1_findings(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """Baseline pre-existing Day-1 findings and apply initial confirmation grace before going live."""
    counts = implementation_mode.baseline_findings(db, user.company_id, user)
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
