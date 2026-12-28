"""Report a problem, feature requests, My reports and the admins' read-only list (2.36.0, FINAL routes; the templates
are task P1). Rules in app/platform/services/problem_reports.py and docs/PROBLEM-REPORTS-SPEC.md.

- GET /report?from=<path> and POST /report: anyone signed in, Staff included. The form is a page of its own, so
  nothing typed into the page someone came from can be read. After a save the report's notice is sent to the intake
  in the background (and from the scheduled command until it is accepted).
- GET /my-reports: the person's own reports with support's replies.
- GET /feature-requests and POST /feature-requests/{id}/support: everyone signed in sees every feature request and
  can add or remove their name.
- GET /admin/problem-reports: admins read every report with the replies, and see whether support access is on and
  which support accounts exist. Nothing on it changes anything.
"""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.models import User
from app.platform.services import admin_lists, problem_reports as pr
from app.platform.services import support_access
from app.templating import render
from app.deps import form_fields, get_db, user_dep

def _require_available(request: Request) -> None:
    if not pr.available(getattr(request.app.state, "settings", None)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


router = APIRouter(dependencies=[Depends(security.require_csrf)])


def send_in_background(app) -> None:
    """Try the intake once straight after a save; the scheduled command keeps trying after that."""
    session = app.state.session_factory()
    try:
        pr.deliver_pending(session, app.state.settings)
    except Exception:  # noqa: BLE001 - a failed attempt is retried by the scheduled command
        session.rollback()
    finally:
        session.close()


def _form_context(request: Request, values: dict, errors: list[str] | None = None) -> dict:
    return {"nav": "report", "values": values, "errors": errors or [], "kinds": pr.KINDS, "kind_labels": pr.KIND_LABELS,
            "max_text": pr.MAX_TEXT, "max_title": pr.MAX_TITLE}


@router.get("/report")
def report_form(request: Request, user: User = Depends(user_dep("staff"))) -> Response:
    _require_available(request)
    raw_kind = request.query_params.get("kind", pr.KIND_PROBLEM)
    values = {"kind": raw_kind if raw_kind in pr.KINDS else pr.KIND_PROBLEM, "title": "", "body": "",
              "from": pr.clean_page(request.query_params.get("from"))}
    return render(request, "report_form.html", **_form_context(request, values))


@router.post("/report")
def report_send(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
                user: User = Depends(user_dep("staff")), form: dict = Depends(form_fields)) -> Response:
    _require_available(request)
    values = {"kind": form.get("kind", ""), "title": form.get("title", ""), "body": form.get("body", ""),
              "from": pr.clean_page(form.get("from"))}
    report, errors = pr.create(db, user, values["kind"], values["title"], values["body"], values["from"],
                               request.app.state.settings)
    if errors:
        db.rollback()
        return render(request, "report_form.html", status_code=400, **_form_context(request, values, errors))
    assert report is not None
    db.commit()
    if report.delivery_state == pr.DELIVERY_PENDING:
        background_tasks.add_task(send_in_background, request.app)
    request.session["flash"] = (f"Thank you. {pr.KIND_LABELS[report.kind]} {report.id} is saved; "
                                "you will see our reply on My reports.")
    target = "/feature-requests" if report.kind == pr.KIND_FEATURE else "/my-reports"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/my-reports")
def my_reports(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff"))) -> Response:
    _require_available(request)
    return render(request, "my_reports.html", nav="my_reports", reports=pr.mine(db, user),
                  kind_labels=pr.KIND_LABELS, status_labels=pr.STATUS_LABELS)


@router.get("/feature-requests")
def feature_requests(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("staff"))) -> Response:
    _require_available(request)
    return render(request, "feature_requests.html", nav="feature_requests", rows=pr.feature_requests(db, user),
                  status_labels=pr.STATUS_LABELS)


@router.post("/feature-requests/{report_id}/support")
def feature_support(request: Request, report_id: str, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("staff"))) -> Response:
    _require_available(request)
    report = pr.get(db, report_id)
    if report is None or report.kind != pr.KIND_FEATURE:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    outcome = pr.toggle_supporter(db, report, user)
    if outcome is None:
        db.rollback()
        request.session["flash"] = ("You asked for this one, so your name stays on it." if report.created_by_id == user.id
                                    else "This feature request is closed.")
    else:
        db.commit()
        request.session["flash"] = ("Your name is added to this feature request." if outcome
                                    else "Your name is taken off this feature request.")
    return RedirectResponse(f"/feature-requests#request-{report.id}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/admin/problem-reports")
def admin_problem_reports(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("admin"))) -> Response:
    _require_available(request)
    settings = request.app.state.settings
    return render(request, "admin_problem_reports.html", nav="problem_reports",
                  **admin_lists.report_page(db, request.query_params, support=False, user=user),
                  kind_labels=pr.KIND_LABELS, status_labels=pr.STATUS_LABELS,
                  support_enabled=support_access.enabled(settings), operators=support_access.operators(db),
                  intake_configured=pr.intake_configured(settings))
