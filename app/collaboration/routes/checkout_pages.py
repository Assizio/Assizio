"""Check-out pages (2.10.0, task W5): the device check-outs report and the admin terms page.

Reading is for any signed-in person; the terms and the acceptance default are admin-only.
All rules live in app/collaboration/services/checkouts.py (FINAL): this module reads the form, calls the
service, commits or rolls back, flashes and renders. Nothing here decides permissions.
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import constants
from app.models import AssetCheckout, CheckoutTerms, User
from app.security import require_csrf
from app.collaboration.services import checkouts
from app.platform.services import csvio, permissions
from app.templating import render
from app.platform.services import modules
from app.deps import form_fields, get_db, user_dep
from app.models import today_utc
from app.ids import parse_id
from app.register.services.search_scope import scope_for

from app.collaboration.services.report_lists import ReportView

router = APIRouter()

REPORT_PAGE = "/reports/checkouts"
ADMIN_PAGE = "/admin/checkout"
STATES = ("open", "returned", "awaiting", "overdue", "due_soon")
TAB_LABELS = {"open": "Checked out", "returned": "Returned", "awaiting": "Waiting for acceptance",
              "overdue": "Overdue", "due_soon": "Due soon"}
CSV_HEADER = ["asset_tag", "name", "recipient_email", "recipient_name", "checked_out_at", "checked_out_by",
              "returned_at", "returned_by", "acceptance", "accepted_at", "accepted_via", "terms_version",
              "notes", "return_notes", "expected_return_date", "days_overdue", "return_condition"]


def _state(request: Request) -> str:
    """The state query parameter; blank or unknown states pause the report."""
    value = request.query_params.get("state", "")
    return value if value in STATES else ""


def _iso(value: Any) -> str:
    return value.date().isoformat() if value else ""


def _acceptance_word(row: AssetCheckout) -> str:
    if not row.acceptance_required:
        return "not asked"
    return "accepted" if row.accepted_at else "asked"


def _checkouts_csv(rows: list[AssetCheckout], *, include_people: bool = True, today: date | None = None) -> str:
    """The report as CSV through csvio.to_csv, which neutralises formula-like cells."""
    table = [[row.asset.asset_tag if row.asset else "", row.asset.name if row.asset else "",
              row.recipient_email if include_people else "",
              row.recipient_name if include_people else "",
              _iso(row.checked_out_at),
              row.checked_out_by if include_people else "",
              _iso(row.returned_at),
              (row.returned_by or "") if include_people else "",
              _acceptance_word(row), _iso(row.accepted_at),
              row.accepted_via or "", row.terms_id or "", row.notes, row.return_notes,
              row.expected_return_date.isoformat() if row.expected_return_date else "",
              checkouts.days_overdue(row, today or today_utc()) or "", row.return_condition or ""] for row in rows]
    return csvio.to_csv(CSV_HEADER, table)


def _redact_checkouts(rows: list[AssetCheckout]) -> list[Any]:
    return [SimpleNamespace(
        asset=row.asset, recipient_email="", recipient_name="Restricted",
        checked_out_at=row.checked_out_at, checked_out_by="Restricted",
        returned_at=row.returned_at, returned_by="",
        acceptance_required=row.acceptance_required, accepted_at=row.accepted_at,
        accepted_via=row.accepted_via, terms_id=row.terms_id, notes=row.notes, return_notes=row.return_notes,
        expected_return_date=row.expected_return_date, return_condition=row.return_condition,
    ) for row in rows]


def _csv_download(text: str, filename: str) -> Response:
    """A CSV download as an attachment (the pattern in app/register/routes/teams.py)."""
    return Response(
        content=text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(REPORT_PAGE)
def report(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
           _module: None = Depends(modules.require("checkouts"))) -> Response:
    """Every check-out with tabs by state; ``?state=`` filters, unknown means all."""
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This report is not available to you.")
    view = ReportView(db, user, request, "checkouts", STATES)
    chosen = view.chosen
    page = parse_id(view.params.get("page")) or 1
    result = checkouts.listing(db, chosen, offset=(page - 1) * checkouts.REPORT_LIMIT, scope=scope_for(user), clause=view.clause)
    rows = result.rows if permissions.can(db, user, "people", "view") else _redact_checkouts(result.rows)
    counts = {"open": result.open_count, "returned": result.returned_count, "awaiting": result.awaiting_count,
              "overdue": result.overdue_count, "due_soon": result.due_soon_count}
    tabs = [{"href": REPORT_PAGE, "label": "All", "count": result.open_count + result.returned_count,
             "current": chosen == ""}]
    tabs += [{"href": f"{REPORT_PAGE}?state={key}", "label": TAB_LABELS[key], "count": counts[key],
              "current": chosen == key} for key in STATES]
    total = counts.get(chosen, result.open_count + result.returned_count)
    return render(request, "report_checkouts.html", page=page, more=page * checkouts.REPORT_LIMIT < total, nav="checkouts_report", rows=rows, tabs=tabs,
                  **view.context(db, user, tabs, total),
                  via_labels=checkouts.VIA_LABELS, today=today_utc(), days_overdue=checkouts.days_overdue,
                  condition_labels=constants.RETURN_CONDITIONS)


@router.get(REPORT_PAGE + ".csv")
def report_csv(request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("viewer")),
               _module: None = Depends(modules.require("checkouts"))) -> Response:
    """The same report as a CSV download; the state filter carries over."""
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This report is not available to you.")
    view = ReportView(db, user, request, "checkouts", STATES)
    result = checkouts.listing(db, view.chosen, limit=None, scope=scope_for(user), clause=view.clause)
    return _csv_download(
        _checkouts_csv(result.rows, include_people=permissions.can(db, user, "people", "view")),
        f"checkouts-{today_utc().isoformat()}.csv",
    )


def _versions(db: Session) -> dict[str, Any]:
    """How many terms versions exist and when the newest was saved (one query)."""
    count, newest = db.query(func.count(CheckoutTerms.id), func.max(CheckoutTerms.created_at)).one()
    return {"count": count, "newest": newest}


def _page(request: Request, db: Session, terms: str = "", acceptance_default: bool = False,
          reminder_days: int | str | None = None, errors: list[str] | None = None,
          template: str | None = None) -> Response:
    """Render the summary, or the edit page (DDR-017) when asked or after a refused save with the submitted text."""
    template = template or ("admin_checkout_edit.html" if errors else "admin_checkout.html")
    return render(request, template, nav="checkout_admin", terms=terms,
                  acceptance_default=acceptance_default,
                  reminder_days=checkouts.reminder_days(db) if reminder_days is None else reminder_days, versions=_versions(db), errors=errors or [])


@router.get(ADMIN_PAGE)

def admin_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin"))) -> Response:
    """The terms and conditions and the acceptance default."""
    current = checkouts.current_terms(db)
    return _page(request, db, terms=current.text if current else "",
                 acceptance_default=checkouts.require_acceptance_default(db))


@router.get(ADMIN_PAGE + "/edit")
def admin_edit_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes the check-out terms and reminders."""
    current = checkouts.current_terms(db)
    return _page(request, db, terms=current.text if current else "",
                 acceptance_default=checkouts.require_acceptance_default(db), template="admin_checkout_edit.html")


@router.post(ADMIN_PAGE)

def admin_save(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
               _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    """Save the settings; refused saves re-render with the messages and the submitted text."""
    errors = checkouts.save_settings(db, form, user.email)
    if errors:
        db.rollback()
        return _page(request, db, terms=str(form.get("terms") or ""),
                     acceptance_default=str(form.get("acceptance_default") or "").strip().lower() in {"1", "on", "true", "yes"},
                     reminder_days=str(form.get("reminder_days") or ""),
                     errors=errors)
    db.commit()
    request.session["flash"] = "Check-out settings saved."
    return RedirectResponse(ADMIN_PAGE, status_code=303)
