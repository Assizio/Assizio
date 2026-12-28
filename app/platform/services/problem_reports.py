"""Problem reports and feature requests (2.36.0, FINAL): saving them, who sees what, support's replies and sending
each report's short notice to the intake.

Rules (docs/PROBLEM-REPORTS-SPEC.md, design calls 11 to 16 and 21 to 27):
- A report is kind "problem" or "feature" with its text (a feature request also has a title), the page path, the app
  version, the time and who sent it (linked and copied). Statuses: open, answered, closed. Only support changes them.
- clean_page() keeps a path only: no query string or fragment, a single leading slash, letters, digits and
  "/ - _ . ~", at most MAX_PAGE characters, and any token-like segment replaced with ":token". Anything else is "/".
- Rate limits, counted from the table: PER_PERSON_HOUR reports of each kind per person in an hour and
  PER_REGISTER_DAY of each kind per register in a day.
- Visibility: mine() is the reporter's own; for_admin() every report (admins read only); feature_requests() every
  feature request, for everyone signed in. toggle_supporter() adds or removes the person's name; the person who asked
  is the first supporter and cannot be removed by toggling.
- Support: reply() adds a reply as the support account and marks the report answered; set_status() closes or
  reopens. Both are audited with support_access.operator_actor().
- The intake: payload() is built from exactly six columns (uid, number, kind, version, page, reported_at) and never
  from the text, the title, the reporter or the replies. deliver_pending() sends every pending report that is due,
  one sender at a time (ADVISORY_LOCK_ID, a session lock that is not tied to a transaction), and keeps retrying with growing waits (1, 2, 4 ... MAX_WAIT_MINUTES) until
  the intake accepts it (200 or 201). Only the HTTP status of a failure is kept. No GitHub token exists here: the only
  credential sent is this register's intake key, only to the configured intake address.
Functions flush and never commit, apart from deliver_pending(), which commits each report's outcome.
"""
from __future__ import annotations

import ipaddress
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app import __version__
from app.ids import parse_id
from app.models import FeatureSupporter, ProblemReply, ProblemReport, SupportOperator, User, utcnow
from app.platform.services import audit, run_lock
from app.collaboration.services import notifications  # #268: the reporter is told of a reply
from app.platform.services.form_errors import FieldError

KIND_PROBLEM, KIND_FEATURE = "problem", "feature"
KINDS = (KIND_PROBLEM, KIND_FEATURE)
KIND_LABELS = {KIND_PROBLEM: "Problem report", KIND_FEATURE: "Feature request"}
INTAKE_KINDS = {KIND_PROBLEM: "problem report", KIND_FEATURE: "feature request"}
STATUS_OPEN, STATUS_ANSWERED, STATUS_CLOSED = "open", "answered", "closed"
STATUSES = (STATUS_OPEN, STATUS_ANSWERED, STATUS_CLOSED)
STATUS_LABELS = {STATUS_OPEN: "Open", STATUS_ANSWERED: "Answered", STATUS_CLOSED: "Closed"}
DELIVERY_PENDING, DELIVERY_SENT, DELIVERY_NOT_SET = "pending", "sent", "not_set"
MAX_TEXT = 4000
MAX_TITLE = 120
MAX_PAGE = 200
PER_PERSON_HOUR = 5
PER_REGISTER_DAY = 50
MAX_WAIT_MINUTES = 60
SEND_BATCH = 50
SEND_TIMEOUT = 15.0
from app.platform.services.lock_ids import PROBLEM_REPORTS_LOCK_ID as ADVISORY_LOCK_ID  # noqa: E402  (registry, #411)
SUPPORT_LABEL = "Support"
LIMIT_MESSAGE = "You have sent several reports in a short time. Try again in an hour."
REGISTER_LIMIT_MESSAGE = "This register has had many reports today. Try again tomorrow."

_PAGE_CHARS = re.compile(r"[A-Za-z0-9/_.~-]+")
_TOKEN_SEGMENT = re.compile(r"[A-Za-z0-9_-]{20,}")
_UID = re.compile(r"[0-9a-f]{32}")


# ------------------------------------------------------------------ saving
def clean_page(raw: object) -> str:
    """The page a report names, as a path only (design call 13)."""
    value = str(raw or "")
    for mark in ("?", "#"):
        value = value.split(mark, 1)[0]
    if not value.startswith("/") or value.startswith("//") or len(value) > MAX_PAGE or not _PAGE_CHARS.fullmatch(value):
        return "/"
    parts = [":token" if _TOKEN_SEGMENT.fullmatch(part) else part for part in value.split("/")]
    value = "/".join(parts)
    if "/../" in value + "/" or "/./" in value + "/":
        return "/"
    return value


def _plain(value: object, limit: int) -> str:
    text_value = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return "".join(c for c in text_value if c == "\n" or c == "\t" or ord(c) >= 32)[:limit + 1]


def rate_problem(db: Session, user: User, kind: str, now: datetime | None = None) -> str | None:
    """The message when ``user`` may not send another report of ``kind`` now, else None (design call 15)."""
    now = now or utcnow()
    mine_hour = db.query(func.count(ProblemReport.id)).filter(
        ProblemReport.created_by_id == user.id, ProblemReport.kind == kind,
        ProblemReport.created_at > now - timedelta(hours=1)).scalar() or 0
    if mine_hour >= PER_PERSON_HOUR:
        return LIMIT_MESSAGE
    register_day = db.query(func.count(ProblemReport.id)).filter(
        ProblemReport.kind == kind, ProblemReport.created_at > now - timedelta(days=1)).scalar() or 0
    if register_day >= PER_REGISTER_DAY:
        return REGISTER_LIMIT_MESSAGE
    return None


def create(db: Session, user: User, kind: str, title: str, body: str, from_path: object,
           settings: Any = None, now: datetime | None = None) -> tuple[ProblemReport | None, list[str]]:
    """Save a report from ``user``. Returns (report, []) or (None, errors). Flushes; the caller commits."""
    errors: list[str] = []
    if kind not in KINDS:
        return None, ["Choose whether this is a problem or a feature request."]
    title_text = _plain(title, MAX_TITLE).replace("\n", " ")
    body_text = _plain(body, MAX_TEXT)
    if kind == KIND_FEATURE:
        if not title_text:
            errors.append(FieldError("Give the feature request a short title.", "title"))
        elif len(title_text) > MAX_TITLE:
            errors.append(FieldError(f"Keep the title to {MAX_TITLE} characters.", "title"))
    else:
        title_text = ""
    if not body_text:
        errors.append(FieldError("Say what happened or what you need.", "body"))
    elif len(body_text) > MAX_TEXT:
        errors.append(FieldError(f"Keep it to {MAX_TEXT} characters.", "body"))
    if errors:
        return None, errors
    limited = rate_problem(db, user, kind, now)
    if limited:
        return None, [limited]
    now = now or utcnow()
    configured = intake_configured(settings)
    report = ProblemReport(
        uid=secrets.token_hex(16), kind=kind, title=title_text, body=body_text, page_path=clean_page(from_path),
        app_version=__version__, status=STATUS_OPEN, created_at=now, updated_at=now, created_by_id=user.id,
        reporter_email=user.email[:254], reporter_name=(user.display_name or user.email)[:200],
        delivery_state=DELIVERY_PENDING if configured else DELIVERY_NOT_SET, delivery_attempts=0,
        delivery_next_at=now if configured else None)
    db.add(report)
    db.flush()
    if kind == KIND_FEATURE:
        db.add(FeatureSupporter(report_id=report.id, user_id=user.id, added_at=now))
    audit.record(db, user.email, "create", "problem_report", report.id, f"{KIND_LABELS[kind]} {report.id} sent")
    db.flush()
    return report, []


# ------------------------------------------------------------------ reading
def get(db: Session, raw_id: object) -> ProblemReport | None:
    report_id = parse_id(raw_id)
    return db.get(ProblemReport, report_id) if report_id is not None else None


def _with_replies(query):
    return query.options(selectinload(ProblemReport.replies))


def mine(db: Session, user: User) -> list[ProblemReport]:
    """The person's own reports, newest first, with their replies (two statements)."""
    return _with_replies(db.query(ProblemReport).filter(ProblemReport.created_by_id == user.id)) \
        .order_by(ProblemReport.created_at.desc(), ProblemReport.id.desc()).all()


def for_admin(db: Session, kind: str | None = None) -> list[ProblemReport]:
    """Every report (or every report of ``kind``), newest first, with replies (two statements). Read only."""
    query = db.query(ProblemReport)
    if kind in KINDS:
        query = query.filter(ProblemReport.kind == kind)
    return _with_replies(query).order_by(ProblemReport.created_at.desc(), ProblemReport.id.desc()).all()


@dataclass
class FeatureRow:
    report: ProblemReport
    supporters: int
    mine: bool       # the signed-in person has added their name
    asked: bool      # the signed-in person asked for it


def feature_requests(db: Session, user: User) -> list[FeatureRow]:
    """Every feature request with how many people want it and whether ``user`` is one (three statements)."""
    reports = _with_replies(db.query(ProblemReport).filter(ProblemReport.kind == KIND_FEATURE)) \
        .order_by(ProblemReport.created_at.desc(), ProblemReport.id.desc()).all()
    counts = dict(db.query(FeatureSupporter.report_id, func.count(FeatureSupporter.id))
                  .group_by(FeatureSupporter.report_id).all())
    mine_ids = {rid for (rid,) in db.query(FeatureSupporter.report_id).filter(FeatureSupporter.user_id == user.id)}
    return [FeatureRow(r, counts.get(r.id, 0), r.id in mine_ids, r.created_by_id == user.id) for r in reports]


def supporter_count(db: Session, report: ProblemReport) -> int:
    return db.query(func.count(FeatureSupporter.id)).filter(FeatureSupporter.report_id == report.id).scalar() or 0


def toggle_supporter(db: Session, report: ProblemReport, user: User) -> bool | None:
    """Add or remove ``user``'s name on a feature request. True added, False removed, None not allowed (not a feature
    request, closed, or the person who asked)."""
    if report.kind != KIND_FEATURE or report.status == STATUS_CLOSED or report.created_by_id == user.id:
        return None
    row = db.query(FeatureSupporter).filter(FeatureSupporter.report_id == report.id,
                                            FeatureSupporter.user_id == user.id).one_or_none()
    if row is not None:
        db.delete(row)
        audit.record(db, user.email, "update", "problem_report", report.id, f"Removed their name from feature request {report.id}")
        db.flush()
        return False
    nested = db.begin_nested()
    try:
        db.add(FeatureSupporter(report_id=report.id, user_id=user.id))
        db.flush()
        nested.commit()
    except Exception:  # a double click raced the unique pair: the name is already there
        nested.rollback()
        return True
    audit.record(db, user.email, "update", "problem_report", report.id, f"Added their name to feature request {report.id}")
    db.flush()
    return True


# ------------------------------------------------------------------ support
def reply(db: Session, report: ProblemReport, op: SupportOperator, body: str) -> list[str]:
    """Support's reply; the report becomes answered (a closed one stays closed). Flushes; the caller commits."""
    from app.platform.services.support_access import operator_actor

    text_value = _plain(body, MAX_TEXT)
    if not text_value:
        return [FieldError("Write a reply.", "reply")]
    if len(text_value) > MAX_TEXT:
        return [FieldError(f"Keep the reply to {MAX_TEXT} characters.", "reply")]
    db.add(ProblemReply(report_id=report.id, body=text_value, operator_id=op.id,
                        author_label=f"{SUPPORT_LABEL} ({op.display_name})"[:200]))
    # #268 (call 13, Task X4): the reporter hears of the reply (no record: a report is not a record kind)
    if report.created_by_id:
        notifications.emit(db, [report.created_by_id], "problem_reply", "replied", None, None, queue_emails=True)
    old = report.status
    if report.status == STATUS_OPEN:
        report.status = STATUS_ANSWERED
    report.updated_at = utcnow()
    audit.record(db, operator_actor(op), "update", "problem_report", report.id, f"Support replied to report {report.id}",
                 {"status": [old, report.status]} if old != report.status else None)
    db.flush()
    return []


def set_status(db: Session, report: ProblemReport, op: SupportOperator, new_status: str) -> bool:
    from app.platform.services.support_access import operator_actor

    if new_status not in STATUSES or new_status == report.status:
        return False
    old, report.status, report.updated_at = report.status, new_status, utcnow()
    audit.record(db, operator_actor(op), "update", "problem_report", report.id,
                 f"Support set report {report.id} to {STATUS_LABELS[new_status].lower()}", {"status": [old, new_status]})
    db.flush()
    return True


# ------------------------------------------------------------------ the intake
def available(settings: Any) -> bool:
    """Whether in-app problem reports and feature requests are shown on this register.

    On a self-hosted register with HOSTED_MODE and SUPPORT_ACCESS both off, there are no support
    accounts to answer reports, so the routes stay off (404) and Help points to GitHub instead.
    """
    from app import hosting
    from app.platform.services import support_access

    return hosting.hosted() or support_access.enabled(settings)


def intake_configured(settings: Any) -> bool:
    if settings is None or not getattr(settings, "problem_intake_key", ""):
        return False
    return intake_url_problem(getattr(settings, "problem_intake_url", "")) is None


def intake_url_problem(url: str) -> str | None:
    """Why ``url`` cannot be the intake's address, or None. https only; plain http only to a loopback address."""
    if not url:
        return "not set"
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        return "not a plain address"
    if parts.scheme == "https":
        return None
    if parts.scheme == "http":
        host = parts.hostname
        try:
            if host == "localhost" or ipaddress.ip_address(host).is_loopback:
                return None
        except ValueError:
            pass
    return "must be https"


def payload(report: ProblemReport) -> dict[str, object]:
    """The six fields a register sends (design call 23), from those columns only."""
    return {
        "uid": report.uid,
        "number": report.id,
        "kind": INTAKE_KINDS[report.kind],
        "version": report.app_version,
        "page": clean_page(report.page_path),
        "reported_at": report.created_at.replace(microsecond=0).isoformat() + "Z",
    }


def _wait(attempts: int) -> timedelta:
    return timedelta(minutes=min(MAX_WAIT_MINUTES, 2 ** max(0, attempts - 1)))


def deliver_one(client: httpx.Client, settings: Any, report: ProblemReport, now: datetime) -> bool:
    """Send one report's notice. Updates its delivery columns; True when the intake accepted it."""
    url = settings.problem_intake_url.rstrip("/") + "/v1/reports"
    report.delivery_attempts = (report.delivery_attempts or 0) + 1
    try:
        response = client.post(url, json=payload(report),
                               headers={"Authorization": f"Bearer {settings.problem_intake_key}",
                                        "Accept": "application/json"})
        code = response.status_code
    except httpx.HTTPError:
        code = 0
    if code in (200, 201):
        report.delivery_state, report.delivered_at = DELIVERY_SENT, now
        report.delivery_next_at, report.delivery_last_code = None, code
        return True
    report.delivery_last_code = code
    report.delivery_next_at = now + _wait(report.delivery_attempts)
    return False


@dataclass
class SendResult:
    ok: bool
    sent: int
    waiting: int
    message: str


def deliver_pending(db: Session, settings: Any, now: datetime | None = None,
                    client: httpx.Client | None = None) -> SendResult:
    """Send every pending report that is due, under the sender lock; commits each outcome."""
    now = now or utcnow()
    if not intake_configured(settings):
        return SendResult(True, 0, 0, "No intake is set for this register, so reports stay here only.")
    with run_lock.held(db, ADVISORY_LOCK_ID) as got:  # a session lock on its own connection, not this transaction
        if not got:
            return SendResult(True, 0, 0, "Another sender is running.")
        return _send_due(db, settings, now, client)


def _send_due(db: Session, settings: Any, now: datetime, client: httpx.Client | None) -> SendResult:
    due = (db.query(ProblemReport).filter(ProblemReport.delivery_state == DELIVERY_PENDING,
                                          (ProblemReport.delivery_next_at.is_(None))
                                          | (ProblemReport.delivery_next_at <= now))
           .order_by(ProblemReport.id).limit(SEND_BATCH).all())
    own = client is None
    client = client or httpx.Client(timeout=SEND_TIMEOUT, follow_redirects=False, trust_env=False)
    sent = 0
    try:
        for report in due:
            if deliver_one(client, settings, report, now):
                sent += 1
            db.commit()  # each report's outcome is kept as soon as it is known, so a later failure loses nothing
    finally:
        if own:
            client.close()
    waiting = db.query(func.count(ProblemReport.id)).filter(ProblemReport.delivery_state == DELIVERY_PENDING).scalar() or 0
    db.commit()
    return SendResult(sent == len(due), sent, waiting,
                      f"{sent} of {len(due)} report notices accepted; {waiting} waiting to be sent.")
