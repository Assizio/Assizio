"""The notification centre (#268, Task X2; docs/NOTES-NOTIFY-SPEC.md calls 11 to 15): the person's notifications page,
the unread count the top bar polls, the panel the top bar opens, the person's own channel per kind, and the
organisation's defaults (Admins).

Everything reads through app/collaboration/services/notifications.py. A notification is shown from its record as it is now and only
while the reader may still see that record (the service checks again, so a hidden record is neither listed nor
counted). Mark read touches only the reader's own rows. Every page works with script off; static/js only adds to it.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.ids import parse_id
from app.models import User
from app.security import require_csrf
from app.collaboration.services import notifications
from app.platform.services.form_errors import FieldError
from app.templating import render
from app.deps import form_fields, form_values, get_db, user_dep

router = APIRouter()

PAGE = "/notifications"
PANEL_SIZE = 10
NO_STORE = {"Cache-Control": "no-store"}
FIELD_PREFIX = "channel_"
_BACK = re.compile(r"/notifications(\?[A-Za-z0-9_=&]{0,200})?")


def _problem_reports_on(request: Request) -> bool:
    from app.platform.services import problem_reports

    return problem_reports.available(getattr(request.app.state, "settings", None))


def _receivable(request: Request, db: Session, user: User) -> list[str]:
    """The kinds this person may receive (call 13 and the Staff rule in call 15)."""
    kinds = notifications.offered_kinds(problem_reports=_problem_reports_on(request))
    return [kind for kind in kinds if notifications.may_receive(db, user, kind)]


def _query(kind: str, unread: bool) -> str:
    parts = [f"kind={kind}"] if kind else []
    if unread:
        parts.append("unread=1")
    return "?" + "&".join(parts) if parts else ""


def _back_target(value: str | None) -> str:
    """Where a form sends the person back: the list they came from, when it is a page of this centre."""
    text = value or ""
    return text if _BACK.fullmatch(text) else PAGE


def _row(db: Session, row) -> dict:
    """One notification as a page or the panel shows it: its words from the event, the actor and the record's name
    as it is now (services/notifications.describe)."""
    item = notifications.describe(db, row)
    return item


def _marked(count: int) -> str:
    if count == 0:
        return "No notifications were marked as read."
    if count == 1:
        return "1 notification marked as read."
    return f"{count} notifications marked as read."


def _read_channels(form: dict[str, str], kinds: list[str]) -> tuple[dict[str, str], list[FieldError]]:
    """The channel posted for each kind, with a field error for each that is not one of the channels."""
    values: dict[str, str] = {}
    errors: list[FieldError] = []
    for kind in kinds:
        field = FIELD_PREFIX + kind
        values[kind] = form.get(field, "")
        if values[kind] not in notifications.CHANNELS:
            label = notifications.KINDS[kind].label.lower()
            errors.append(FieldError(f"Choose a channel from the list for {label}.", field))
    return values, errors


def _channel_choices() -> list[tuple[str, str]]:
    return [(channel, notifications.CHANNEL_LABELS[channel]) for channel in notifications.CHANNELS]


def _fragment(request: Request, name: str, **context) -> HTMLResponse:
    """A template with no layout, for the panel. No session flash; the CSRF token is for its Clear form (#318)."""
    from app.security import csrf_token

    html = request.app.state.templates.get_template(name).render(request=request, csrf_token=csrf_token(request),
                                                                  **context)
    return HTMLResponse(html, headers=NO_STORE)


@router.get(PAGE)
def notifications_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
                       kind: str = "", unread: str = "") -> Response:
    from urllib.parse import urlencode

    from sqlalchemy import Date, cast

    from app.models import Notification
    from app.register.services import register_lists
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue

    redirect = register_lists.redirect(db, user, "notifications", request)
    if redirect:
        return redirect
    allowed = _receivable(request, db, user)
    chosen = kind if kind in allowed else ""
    only_unread = unread == "1"
    fields = [Field("kind", "Kind", "choice", Notification.kind,
                    [(k, notifications.KINDS[k].label) for k in allowed]),
              Field("event", "Event", "text", Notification.event),
              Field("unread", "Unread", "boolean", Notification.read_at.is_(None)),
              Field("created", "Received", "date", cast(Notification.created_at, Date))]
    context = queue(db, user, request, "notifications", notifications.visible_query(db, user, chosen, only_unread),
                    fields, {}, [Notification.kind, Notification.event],
                    (Notification.created_at.desc(), Notification.id.desc()), tab="kind", include=("unread",))
    rows = context.pop("rows")
    keep = [(k, v) for k, v in request.query_params.multi_items() if k in ("q", "expr")]

    def href(key, only):
        pairs = ([("kind", key)] if key else []) + ([("unread", "1")] if only else []) + keep
        return PAGE + ("?" + urlencode(pairs) if pairs else "")
    return render(
        request, "notifications.html", nav="notifications",
        items=notifications.descriptions(db, rows), **context,
        unread_total=notifications.unread_count(db, user),
        kind=chosen, unread=only_unread,
        back=PAGE + _query(chosen, only_unread),
        all_href=href("", only_unread),
        unread_href=href(chosen, not only_unread),
        filters=[{"label": notifications.KINDS[k].label, "href": href(k, only_unread), "current": k == chosen}
                 for k in allowed],
    )


@router.post(PAGE + "/read")
def mark_read(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
              _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields),
              values: dict[str, list[str]] = Depends(form_values)) -> Response:
    if form.get("all") == "1":
        count = notifications.mark_read(db, user)
    else:
        ids = [pid for pid in (parse_id(value) for value in values.get("ids", [])) if pid is not None]
        count = notifications.mark_read(db, user, ids)  # ids that are not the reader's own change nothing
    db.commit()
    request.session["flash"] = _marked(count)
    return RedirectResponse(_back_target(form.get("back")), status_code=303)


@router.get(PAGE + "/count")
def unread_count(db: Session = Depends(get_db), user: User = Depends(user_dep("staff"))) -> JSONResponse:
    return JSONResponse({"unread": notifications.unread_count(db, user)}, headers=NO_STORE)


@router.get(PAGE + "/panel")
def notifications_panel(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("staff"))) -> HTMLResponse:
    rows = notifications.visible(db, user, limit=PANEL_SIZE)
    return _fragment(request, "_notifications_panel.html", items=notifications.descriptions(db, rows),
                     unread=notifications.unread_count(db, user))


# ----------------------------------------------------------------------------- the person's channels

ACCOUNT_PAGE = "/account/notifications"


def _account_page(request: Request, db: Session, user: User, values: dict[str, str] | None = None,
                  errors: list | None = None) -> Response:
    saved = notifications.preferences(db, user)
    defaults = notifications.defaults(db)
    chosen = values or {}
    rows = [{"kind": kind, "label": notifications.KINDS[kind].label, "field": FIELD_PREFIX + kind,
             "value": chosen.get(kind, saved[kind]), "default": notifications.CHANNEL_LABELS[defaults[kind]]}
            for kind in _receivable(request, db, user)]
    return render(request, "account_notifications.html", nav="account", rows=rows,
                  channels=_channel_choices(), errors=errors or [])


@router.get(ACCOUNT_PAGE)
def account_notifications(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("staff"))) -> Response:
    return _account_page(request, db, user)


@router.post(ACCOUNT_PAGE)
def save_account_notifications(request: Request, db: Session = Depends(get_db),
                               user: User = Depends(user_dep("staff")), _csrf: object = Depends(require_csrf),
                               form: dict[str, str] = Depends(form_fields)) -> Response:
    values, errors = _read_channels(form, _receivable(request, db, user))
    if errors:
        return _account_page(request, db, user, values, errors)
    problems = notifications.save_preferences(db, user, values)
    if problems:
        db.rollback()
        return _account_page(request, db, user, values, [FieldError(text) for text in problems])
    db.commit()
    request.session["flash"] = "Your notification choices are saved."
    return RedirectResponse(ACCOUNT_PAGE, status_code=303)


# ----------------------------------------------------------------------------- the organisation's defaults

ADMIN_PAGE = "/admin/notifications"


def _admin_note(info: notifications.KindInfo) -> str:
    if info.admins_only:
        return "Only Admins receive this kind."
    if info.staff:
        return "Staff receive this kind, for their own items only."
    return ""


def _admin_page(request: Request, db: Session, values: dict[str, str] | None = None,
                errors: list | None = None, template: str | None = None) -> Response:
    current = values or notifications.defaults(db)
    offered = notifications.offered_kinds(problem_reports=_problem_reports_on(request))
    rows = [{"kind": kind, "label": info.label, "field": FIELD_PREFIX + kind, "value": current.get(kind, info.default),
             "note": _admin_note(info)} for kind in offered for info in [notifications.KINDS[kind]]]
    # DDR-017: the summary reads the saved defaults; a refused change re-renders the edit page.
    template = template or ("admin_notifications_edit.html" if errors else "admin_notifications.html")
    return render(request, template, nav="admin_notifications", rows=rows,
                  channels=_channel_choices(), channel_labels=notifications.CHANNEL_LABELS, errors=errors or [])


@router.get(ADMIN_PAGE)
def admin_notifications(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("admin"))) -> Response:
    return _admin_page(request, db)


@router.get(ADMIN_PAGE + "/edit")
def admin_notifications_edit(request: Request, db: Session = Depends(get_db),
                             user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes the organisation's defaults."""
    return _admin_page(request, db, template="admin_notifications_edit.html")


@router.post(ADMIN_PAGE)
def save_admin_notifications(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                             _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    values, errors = _read_channels(form, notifications.offered_kinds(problem_reports=_problem_reports_on(request)))
    if errors:
        return _admin_page(request, db, values, errors)
    problems = notifications.save_defaults(db, values, user.email)
    if problems:
        db.rollback()
        return _admin_page(request, db, values, [FieldError(text) for text in problems])
    db.commit()
    request.session["flash"] = "The organisation's notification defaults are saved."
    return RedirectResponse(ADMIN_PAGE, status_code=303)
