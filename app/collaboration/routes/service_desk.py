"""Sending selected records to the service desk (#266; docs/NOTES-NOTIFY-SPEC.md X3, calls 16 to 22).

Routes: POST /send (compose from the list's selection), /send/preview, /send/confirm (which records the request and
queues the mails; a job sends them, #489); POST /service-requests/{request_id}/reference, /close and /retry; GET and POST /admin/service-desk (Admins); POST /bulk/tags and
/bulk/export (the list's bulk bar). Every POST keeps require_csrf. Every service error is shown on the page or sent
back to the list as a message, never a 500. The router is ``service_desk`` in ROUTER_MODULES.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.models import SendTemplate, ServiceRequestItem, User, today_utc
from app.deps import form_fields, form_values, get_db, user_dep
from app.security import require_csrf
from app.platform.services import csvio, site
from app.platform.services.form_errors import FieldError, keyed
from app.collaboration.services import records, selection, service_desk
from app.templating import render
from app.reporting.routes.exports import (
    ASSET_COLUMNS,
    CONTRACT_COLUMNS,
    asset_export_rows,
    contract_export_columns,
    contract_row_values,
    custom_export_columns,
)
from app.register.services.search_scope import SearchScope, scope_for

router = APIRouter()
NAV = {"asset": "assets", "person": "people", "contract": "contracts"}


@dataclass
class Posted:
    """The selection and the compose form as posted (strings; the service checks each value)."""
    kind: str
    query: str
    all_matching: bool
    ids: list[str]
    recipients: list[str] = field(default_factory=list)
    recipients_posted: bool = False
    template: str = ""
    subject: str = ""
    text: str = ""
    mode: str = "one"
    apply_template: bool = False
    nonce: str = ""


def _posted(fields: dict[str, str], values: dict[str, list[str]]) -> Posted:
    return Posted(kind=str(fields.get("kind", "")), query=selection.clean_query(fields.get("query", "")),
                  all_matching=fields.get("all_matching") == "1", ids=list(values.get("ids", [])),
                  recipients=list(values.get("recipient", [])), recipients_posted=bool(fields.get("recipients_posted")),
                  template=str(fields.get("template", "")), subject=str(fields.get("subject", "")),
                  text=str(fields.get("text", "")), mode=str(fields.get("mode", "one")),
                  apply_template=fields.get("apply_template") == "1", nonce=str(fields.get("nonce", ""))[:64])


def _back(kind: str, query: str) -> str:
    path = selection.LIST_PATHS.get(kind, "/")
    return path + ("?" + query if query else "")


def _resolve(db: Session, user: User, posted: Posted) -> service_desk.Selection:
    """The selection reloaded under the sender's scope (call 17): posted ids, or the list's filter re-run."""
    if posted.kind not in selection.LIST_PATHS:
        raise service_desk.SendError("Those records cannot be sent.")
    ids = selection.matching_ids(db, user, posted.kind, posted.query) if posted.all_matching else posted.ids
    return service_desk.reload(db, user, posted.kind, ids)


def _selection_fields(posted: Posted, sel: service_desk.Selection) -> list[tuple[str, str]]:
    """The selection as hidden fields for the next form (the reloaded ids, or the filter when all matching)."""
    pairs = [("kind", posted.kind), ("query", posted.query)]
    if posted.all_matching:
        pairs.append(("all_matching", "1"))
    else:
        pairs += [("ids", str(record.id)) for record in sel.records]
    return pairs


def _fill(text: str, count: int, sender: str) -> str:
    return text.replace("{count}", str(count)).replace("{sender}", sender)


def _recipient_ids(db: Session, posted: Posted) -> list[str]:
    """The recipients ticked on a fresh compose are every address; a posted form keeps what was ticked."""
    if not posted.recipients_posted and not posted.recipients:
        return [str(a.id) for a in service_desk.addresses(db)]
    return posted.recipients


def _check_recipients(db: Session, raw: list[str]) -> list:
    """The chosen addresses from the list; anything else is refused the same way the service refuses it."""
    allowed = {str(a.id): a for a in service_desk.addresses(db)}
    if not raw:
        raise service_desk.SendError("Choose at least one recipient from the list.")
    chosen = []
    for value in raw:
        if value not in allowed:
            raise service_desk.SendError("Choose recipients from the list.")
        chosen.append(allowed[value])
    return chosen


def _compose_page(request: Request, db: Session, user: User, posted: Posted, sel: service_desk.Selection,
                  *, subject: str, text: str, error: str = "", subject_error: bool = False,
                  recipients: list[str] | None = None) -> Response:
    list_back = _back(posted.kind, posted.query)
    return render(
        request, "service_desk_compose.html", nav=NAV.get(posted.kind, "assets"), title="Send to the service desk",
        kind=posted.kind, back_href=list_back, count=len(sel.records), dropped=sel.dropped,
        rows=service_desk.table(posted.kind, sel.records, site.register_address(db)), error=error,
        subject_error=subject_error,
        addresses=service_desk.addresses(db), chosen=recipients if recipients is not None else
        _recipient_ids(db, posted), templates=service_desk.templates(db), template=posted.template,
        subject=subject, text=text, mode=posted.mode, selection_fields=_selection_fields(posted, sel),
        max_body=service_desk.MAX_BODY, max_subject=service_desk.MAX_SUBJECT)


def _back_with_flash(request: Request, posted: Posted, message: str) -> RedirectResponse:
    request.session["flash"] = message
    return RedirectResponse(_back(posted.kind, posted.query), status_code=303)


# ---------------------------------------------------------------------------- compose, preview and confirm

@router.post("/send")
def compose_from_selection(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                           fields: dict[str, str] = Depends(form_fields),
                           values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """The compose page for the list's selection. Also re-renders it for \"Use this template\" (fills the subject and
    text from the template) and for \"Edit\" on the preview."""
    posted = _posted(fields, values)
    try:
        sel = _resolve(db, user, posted)
    except service_desk.SendError as exc:
        return _back_with_flash(request, posted, str(exc))
    if not sel.records:
        return _back_with_flash(request, posted, "Select at least one record you can see.")
    subject, text = posted.subject, posted.text
    if posted.apply_template:
        chosen = service_desk.template(db, posted.template)
        if chosen is not None:
            sender = user.display_name or user.email
            subject = _fill(chosen.subject, len(sel.records), sender)
            text = _fill(chosen.body, len(sel.records), sender)
    return _compose_page(request, db, user, posted, sel, subject=subject, text=text)


@router.post("/send/preview")
def preview(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
            _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
            values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """The preview: the subject, the text and the table of records, escaped, with the recipients. Nothing is sent."""
    posted = _posted(fields, values)
    try:
        sel = _resolve(db, user, posted)
    except service_desk.SendError as exc:
        return _back_with_flash(request, posted, str(exc))
    if not sel.records:
        return _back_with_flash(request, posted, "Select at least one record you can see.")
    subject, body = posted.subject, (posted.text or "").replace("\r\n", "\n").strip()
    try:
        subject = service_desk.check_subject(posted.subject)
        if not body or len(body) > service_desk.MAX_BODY:
            raise service_desk.SendError(f"The text must be between 1 and {service_desk.MAX_BODY} characters.")
        chosen = _check_recipients(db, _recipient_ids(db, posted))
    except service_desk.SendError as exc:
        return _compose_page(request, db, user, posted, sel, subject=posted.subject, text=posted.text,
                             error=str(exc), subject_error=str(exc) == service_desk.SUBJECT_ERROR,
                             recipients=_recipient_ids(db, posted))
    hidden = (_selection_fields(posted, sel) + [("recipient", str(a.id)) for a in chosen]
              + [("template", posted.template), ("subject", subject), ("text", body), ("mode", posted.mode),
                 ("nonce", secrets.token_urlsafe(24))])  # #489: one-time, so a second submit sends nothing
    return render(request, "service_desk_preview.html", nav=NAV.get(posted.kind, "assets"),
                  title="Preview the email", kind=posted.kind, back_href=_back(posted.kind, posted.query),
                  count=len(sel.records), dropped=sel.dropped,
                  rows=service_desk.table(posted.kind, sel.records, site.register_address(db)),
                  subject=subject, text=body, chosen=chosen, per_record=posted.mode == "each", hidden=hidden)


@router.post("/send/confirm")
def confirm(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
            _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
            values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """Record the send and queue its emails: service_desk.send, then one commit; a job sends them after it (#489). The
    form's nonce is single use, so a double submit or a replayed form shows the request it already made and sends
    nothing more. A refused send shows on the compose page."""
    posted = _posted(fields, values)
    try:
        sel = _resolve(db, user, posted)
    except service_desk.SendError as exc:
        return _back_with_flash(request, posted, str(exc))
    if not posted.nonce:
        return _compose_page(request, db, user, posted, sel, subject=posted.subject, text=posted.text,
                             error="This form has expired. Preview the email again to send it.",
                             recipients=_recipient_ids(db, posted))
    try:
        sent = service_desk.send(db, user, sel, _recipient_ids(db, posted), posted.subject, posted.text,
                                 posted.template, posted.mode == "each", site.register_address(db), nonce=posted.nonce)
        db.commit()
    except service_desk.AlreadySent as again:
        db.rollback()
        if again.request.sender_id != user.id:  # someone else's request is not shown
            return _compose_page(request, db, user, posted, sel, subject=posted.subject, text=posted.text,
                                 error="This form has already been used. Preview the email again to send it.",
                                 recipients=_recipient_ids(db, posted))
        return _sent_page(request, db, user, posted, sel, again.request, repeated=True)
    except service_desk.SendError as exc:
        db.rollback()
        return _compose_page(request, db, user, posted, sel, subject=posted.subject, text=posted.text,
                             error=str(exc), recipients=_recipient_ids(db, posted))
    return _sent_page(request, db, user, posted, sel, sent)


def _sent_page(request: Request, db: Session, user: User, posted: Posted, sel: service_desk.Selection,
               sent, repeated: bool = False) -> Response:
    where = records.KINDS[sent.kind or posted.kind]
    shown = [r for r in (db.get(where.model, item_id) for item_id in _item_ids(db, sent)) if r is not None]
    return render(request, "service_desk_sent.html", nav=NAV.get(posted.kind, "assets"), title="Sent to the service desk",
                  kind=posted.kind, sent=sent, records=shown, dropped=0 if repeated else sel.dropped,
                  chosen=list(sent.recipients or []), repeated=repeated,
                  per_record=sent.per_record, back_href=_back(posted.kind, posted.query),
                  status=service_desk.mail_status(db, sent),
                  links=[(where.link(r.id), records.name_of(r)) for r in shown])


def _item_ids(db: Session, sent) -> list[int]:
    """The record ids of the request's items, in the order they were recorded."""
    column = records.KINDS[sent.kind or "asset"].column
    return [getattr(i, column) for i in db.query(ServiceRequestItem).filter_by(request_id=sent.id)
            .order_by(ServiceRequestItem.id)]


# ---------------------------------------------------------------------------- requests

@router.post("/service-requests/{request_id}/reference")
def request_reference(request_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                      fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        service_desk.set_reference(db, user, request_id, fields.get("reference", ""))
        db.commit()
        request.session["flash"] = "The ticket reference is saved."
    except service_desk.SendError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return RedirectResponse(selection.safe_next(fields.get("next")), status_code=303)


@router.post("/service-requests/{request_id}/close")
def request_close(request_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                  fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        service_desk.close(db, user, request_id)
        db.commit()
        request.session["flash"] = "The request is closed."
    except service_desk.SendError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return RedirectResponse(selection.safe_next(fields.get("next")), status_code=303)


@router.post("/service-requests/{request_id}/retry")
def request_retry(request_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                  fields: dict[str, str] = Depends(form_fields)) -> Response:
    """Queue another try for the emails of a request that were not sent; the ones already sent are not sent again."""
    try:
        queued = service_desk.retry(db, user, request_id)
        db.commit()
        request.session["flash"] = ("The emails not yet sent will be tried again in a moment." if queued
                                    else "Nothing is waiting to be sent for that request.")
    except service_desk.SendError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
    return RedirectResponse(selection.safe_next(fields.get("next")), status_code=303)


# ---------------------------------------------------------------------------- Admins' page

TEMPLATE_ERROR_FIELDS = (
    ("Give the template a name", "name"),
    (service_desk.SUBJECT_ERROR, "subject"),
    ("The text must be", "text"),
)


def _admin_page(request: Request, db: Session, error: str = "", *, template: str = "admin_service_desk.html",
                values: dict[str, str] | None = None, template_id: int | None = None) -> Response:
    """The summary, or (DDR-017) the edit page of the form that was refused, with what was submitted."""
    custom = db.query(SendTemplate).order_by(SendTemplate.name).all()
    editing = db.get(SendTemplate, template_id) if template_id is not None else None
    return render(request, template, nav="service_desk", title="Service desk",
                  addresses=service_desk.addresses(db), templates=service_desk.templates(db), custom=custom,
                  error=error, errors=[error] if error else [], values=values or {}, editing=editing,
                  max_body=service_desk.MAX_BODY, max_subject=service_desk.MAX_SUBJECT)


@router.get("/admin/service-desk")
def admin_service_desk(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin"))) -> Response:
    return _admin_page(request, db)


@router.get("/admin/service-desk/addresses/add")
def add_address_page(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("admin"))) -> Response:
    return _admin_page(request, db, template="admin_service_desk_address.html")


@router.get("/admin/service-desk/templates/add")
def add_template_page(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin"))) -> Response:
    return _admin_page(request, db, template="admin_service_desk_template.html")


@router.get("/admin/service-desk/templates/{template_id}/edit")
def edit_template_page(template_id: int, request: Request, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("admin"))) -> Response:
    if db.get(SendTemplate, template_id) is None:
        request.session["flash"] = "That template is no longer there."
        return RedirectResponse("/admin/service-desk", status_code=303)
    return _admin_page(request, db, template="admin_service_desk_template.html", template_id=template_id)


@router.post("/admin/service-desk/addresses/add")
def add_address(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        service_desk.add_address(db, fields.get("address", ""), fields.get("label", ""), user.email)
    except service_desk.SendError as exc:
        db.rollback()
        error = FieldError(str(exc), "address")
        # The service rejects a line break in either field with the same message.
        if (service_desk.CONTROL.search(fields.get("label", ""))
                and not service_desk.CONTROL.search(fields.get("address", ""))):
            error = FieldError("Enter the label on one line without control characters.", "label")
        return _admin_page(request, db, error=error, template="admin_service_desk_address.html", values=dict(fields))
    db.commit()
    request.session["flash"] = "The address is added."
    return RedirectResponse("/admin/service-desk", status_code=303)


@router.post("/admin/service-desk/addresses/{address_id}/remove")
def remove_address(address_id: int, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("admin")), _csrf: object = Depends(require_csrf)) -> Response:
    if service_desk.remove_address(db, address_id, user.email):
        db.commit()
        request.session["flash"] = "The address is removed."
    else:
        db.rollback()
        request.session["flash"] = "That address is no longer on the list."
    return RedirectResponse("/admin/service-desk", status_code=303)


@router.post("/admin/service-desk/templates/add")
def add_template(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                 _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        service_desk.save_template(db, fields.get("name", ""), fields.get("subject", ""), fields.get("text", ""),
                                   user.email)
    except service_desk.SendError as exc:
        db.rollback()
        return _admin_page(request, db, error=keyed(str(exc), TEMPLATE_ERROR_FIELDS),
                           template="admin_service_desk_template.html", values=dict(fields))
    db.commit()
    request.session["flash"] = "The template is added."
    return RedirectResponse("/admin/service-desk", status_code=303)


@router.post("/admin/service-desk/templates/{template_id}/edit")
def edit_template(template_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("admin")), _csrf: object = Depends(require_csrf),
                  fields: dict[str, str] = Depends(form_fields)) -> Response:
    try:
        service_desk.save_template(db, fields.get("name", ""), fields.get("subject", ""), fields.get("text", ""),
                                   user.email, template_id=template_id)
    except service_desk.SendError as exc:
        db.rollback()
        return _admin_page(request, db, error=keyed(str(exc), TEMPLATE_ERROR_FIELDS),
                           template="admin_service_desk_template.html", values=dict(fields), template_id=template_id)
    db.commit()
    request.session["flash"] = "The template is saved."
    return RedirectResponse("/admin/service-desk", status_code=303)


@router.post("/admin/service-desk/templates/{template_id}/remove")
def remove_template(template_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("admin")), _csrf: object = Depends(require_csrf)) -> Response:
    try:
        selection.delete_template(db, template_id, user.email)
    except service_desk.SendError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse("/admin/service-desk", status_code=303)
    db.commit()
    request.session["flash"] = "The template is removed."
    return RedirectResponse("/admin/service-desk", status_code=303)


# ---------------------------------------------------------------------------- bulk bar

@router.post("/bulk/tags")
def bulk_tags(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
              _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
              values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """Add or remove one tag on the selection (?op=add or ?op=remove). Reloaded under the reader's scope; audited per
    asset by services/selection.change_tags."""
    posted = _posted(fields, values)
    op = request.query_params.get("op", "")
    try:
        if posted.kind != "asset":
            raise service_desk.SendError("Tags apply to assets only.")
        confirmation = fields.get("confirmation")
        records = selection.selected_assets(db, user, posted.ids, posted.query, posted.all_matching,
                                            lock=bool(confirmation))
        sel = service_desk.Selection("asset", records)
        plan = selection.tag_plan(db, user, records, fields.get("tag"), op)
        if not confirmation or confirmation != plan.revision or request.session.pop("tag_preview", "") != confirmation:
            request.session["tag_preview"] = plan.revision
            return render(request, "bulk_tag_preview.html", nav="assets", plan=plan, count=len(records),
                          hidden=_selection_fields(posted, sel), back=_back("asset", posted.query),
                          stale=bool(confirmation), status_code=409 if confirmation else 200)
        selection.apply_tag_plan(db, plan, user.email)
        changed, unchanged, refused = len(plan.change), plan.unchanged, plan.refused
        db.commit()
    except service_desk.SendError as exc:
        db.rollback()
        return _back_with_flash(request, posted, str(exc))
    verb = "Added" if op == "add" else "Removed"
    message = f"{verb} the tag on {changed} asset{'s' if changed != 1 else ''}."
    if unchanged:
        message += f" {unchanged} already {'had it' if op == 'add' else 'did not have it by hand'}."
    if refused:
        message += f" {len(refused)} refused by the tag rules or your access: {', '.join(refused[:5])}."
    if sel.dropped:
        message += f" {sel.dropped} you cannot see were left out."
    return _back_with_flash(request, posted, message)


def _export_rows(db: Session, kind: str, rows: list, scope: SearchScope | None = None) -> tuple[list[str], list[list]]:
    """The export header and rows: the register's asset columns (the list's Export CSV) with custom fields, the
    people columns, or the contract columns; every kind ends with the Discussion column (call 22)."""
    notes = selection.discussions(db, kind, [row.id for row in rows])
    if kind == "asset":
        fields = custom_export_columns(db)
        columns = list(ASSET_COLUMNS) + [(f.csv_column, f.csv_column) for f in fields] + [(selection.DISCUSSION, selection.DISCUSSION)]
        body = [values + [notes.get(a.id, "")] for a, values in asset_export_rows(db, rows, fields, scope)]
        if scope is not None:
            person_keys = set()
            if not scope.allows("person"):
                person_keys = {"owner_email", "custodian_email", "owner_group"}
                person_keys.update(f.csv_column for f in fields if f.type == "person")
            if not scope.allows("supplier"):
                person_keys.add("supplier")
            keep = [i for i, (key, _) in enumerate(columns) if key not in person_keys]
            columns = [columns[i] for i in keep]
            body = [[row[i] for i in keep] for row in body]
        header = [h for _, h in columns]
    elif kind == "person":
        header = ["Name", "Email", "Department", "Role", "Active", selection.DISCUSSION]
        body = [[p.display_name, p.email, p.department or "", p.role or "", "Yes" if p.is_active else "No",
                 notes.get(p.id, "")] for p in rows]
    else:
        allowed_cols = contract_export_columns(scope) if scope is not None else list(CONTRACT_COLUMNS)
        keep = [i for i, col in enumerate(CONTRACT_COLUMNS) if col in allowed_cols]
        header = allowed_cols + [selection.DISCUSSION]
        body = [[row[i] for i in keep] + [notes.get(c.id, "")]
                for c, row in ((c, contract_row_values(c)) for c in rows)]
    return header, body


@router.post("/bulk/export")
def bulk_export(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
                _csrf: object = Depends(require_csrf), fields: dict[str, str] = Depends(form_fields),
                values: dict[str, list[str]] = Depends(form_values)) -> Response:
    """The selection as a CSV download, with the list's columns and a Discussion column. Cells that start with a
    formula character are neutralised by services/csvio.to_csv, as every other export does."""
    posted = _posted(fields, values)
    try:
        sel = _resolve(db, user, posted)
    except service_desk.SendError as exc:
        return _back_with_flash(request, posted, str(exc))
    if not sel.records:
        return _back_with_flash(request, posted, "Select at least one record you can see.")
    header, body = _export_rows(db, posted.kind, sel.records, scope=scope_for(user))
    filename = f"selection-{posted.kind}-{today_utc().isoformat()}.csv"
    return Response(content=csvio.to_csv(header, body), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


__all__ = ["router"]
