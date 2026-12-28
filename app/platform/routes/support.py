"""Support access (2.36.0, FINAL routes; the templates are task P1). Rules in app/platform/services/support_access.py.

Every page here answers 404 while the install setting SUPPORT_ACCESS is off. Signing in needs email, password and
the authenticator code; a support session is not a register session, so none of the register's pages open with it,
and none of these pages open with a register session.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import security
from app.models import SupportOperator
from app.platform.services import admin_lists, problem_reports as pr
from app.platform.services import support_access
from app.templating import render
from app.deps import form_fields, get_db
from app.platform.services.client_address import throttle_address

router = APIRouter(dependencies=[Depends(security.require_csrf)])
THROTTLE_ERROR = "Too many sign-in attempts from your network. Wait a few minutes and try again."


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/support/login", dependencies=[Depends(support_access.require_enabled)])
def support_login_page(request: Request) -> Response:
    return _no_store(render(request, "support_login.html", error=None, email=""))


@router.post("/support/login", dependencies=[Depends(support_access.require_enabled)])
def support_login(request: Request, db: Session = Depends(get_db), email: str = Form(""), password: str = Form(""),
                  code: str = Form("")) -> Response:
    throttle = security.throttle(request, "support_throttle")
    key = throttle_address(request)
    now = time.monotonic()
    # Counted before the check, in one step with the test (after 3.19.1); a sign-in that works gives it back.
    if not throttle.acquire(key, now):
        return _no_store(render(request, "support_login.html", status_code=429, error=THROTTLE_ERROR, email=email.strip()))
    failed = False
    try:
        op = support_access.authenticate(db, request.app.state.settings, email, password, code)
        failed = op is None
    finally:
        if not failed:  # signed in, or never judged (a busy hash): not a failed sign-in
            throttle.release(key, now)
    if op is None:
        return _no_store(render(request, "support_login.html", status_code=400, error=support_access.LOGIN_ERROR,
                                email=email.strip()))
    support_access.start_session(request, op)
    return RedirectResponse("/support/reports", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/support/logout", dependencies=[Depends(support_access.require_enabled)])
def support_logout(request: Request, db: Session = Depends(get_db)) -> Response:
    security.end_session(db, request)
    request.session.clear()
    return RedirectResponse("/support/login", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/support")
def support_home(op: SupportOperator = Depends(support_access.current_operator)) -> Response:
    return RedirectResponse("/support/reports", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/support/reports")
def support_reports(request: Request, db: Session = Depends(get_db),
                    op: SupportOperator = Depends(support_access.current_operator)) -> Response:
    return _no_store(render(request, "support_reports.html", operator=op,
                            **admin_lists.report_page(db, request.query_params, support=True),
                            kind_labels=pr.KIND_LABELS,
                            status_labels=pr.STATUS_LABELS))


def _report(db: Session, report_id: str):
    report = pr.get(db, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    return report


def _detail(request: Request, db: Session, op: SupportOperator, report, errors=None, reply_text: str = "",
            status_code: int = 200) -> Response:
    # The quick answer panel (2.59.0) is part of the report page, so a reply error re-shows it too.
    # Quick answers are for problem reports only; a feature request has none (#406).
    from app.platform import extensions

    qa_ctx_fn = extensions.load().capability("ai.quick_answers_context")
    qa_ctx = qa_ctx_fn(db, report, request.app.state.settings) if qa_ctx_fn is not None else {
        "quick_on": False, "draft": None, "lookups": [],
    }
    return _no_store(render(request, "support_report.html", status_code=status_code, operator=op, report=report,
                            replies=report.replies, kind_labels=pr.KIND_LABELS, status_labels=pr.STATUS_LABELS,
                            statuses=pr.STATUSES, errors=errors or [], reply_text=reply_text,
                            supporters=pr.supporter_count(db, report), **qa_ctx))


@router.get("/support/reports/{report_id}")
def support_report(request: Request, report_id: str, db: Session = Depends(get_db),
                   op: SupportOperator = Depends(support_access.current_operator)) -> Response:
    return _detail(request, db, op, _report(db, report_id))


@router.post("/support/reports/{report_id}/reply")
def support_reply(request: Request, report_id: str, db: Session = Depends(get_db),
                  op: SupportOperator = Depends(support_access.current_operator),
                  form: dict = Depends(form_fields)) -> Response:
    report = _report(db, report_id)
    errors = pr.reply(db, report, op, form.get("reply", ""))
    if errors:
        db.rollback()
        return _detail(request, db, op, report, errors, form.get("reply", ""), status_code=400)
    db.commit()
    request.session["flash"] = "Reply saved. The person who sent the report sees it on My reports."
    return RedirectResponse(f"/support/reports/{report.id}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/support/reports/{report_id}/status")
def support_status(request: Request, report_id: str, db: Session = Depends(get_db),
                   op: SupportOperator = Depends(support_access.current_operator),
                   form: dict = Depends(form_fields)) -> Response:
    report = _report(db, report_id)
    if pr.set_status(db, report, op, form.get("status", "")):
        db.commit()
        request.session["flash"] = f"Report {report.id} is now {pr.STATUS_LABELS[report.status].lower()}."
    else:
        db.rollback()
    return RedirectResponse(f"/support/reports/{report.id}", status_code=status.HTTP_303_SEE_OTHER)
