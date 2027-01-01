"""Sending selected records to the service desk (#266, docs/NOTES-NOTIFY-SPEC.md calls 16 to 21; FINAL).

Recipients come only from the Admins' list. The selection is reloaded under the sender's scope on the server (posted
ids the sender cannot see are dropped and counted; "all matching" is re-run by the caller's filter function). The
subject is refused if it holds any control character; record values go only into the body, escaped in the HTML part.
Every send is a request with one item per record and an audit event on each record. Functions flush; callers commit.

3.7.0 (#489): ``send`` writes the request, its items and one ``ServiceRequestMail`` per email, queues the
``service_desk.send`` job and sends nothing. The caller commits, and only then does the job (``deliver``) send, so a
mail never leaves before the request is committed. ``deliver`` records each mail's outcome as it goes, sends only the
mails not yet sent (a retry never repeats a sent one) and continues after an individual failure. ``nonce`` is the confirm form's one-time token: a second send with the same one makes nothing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.models import (Asset, Job, ServiceDeskAddress, ServiceRequest, ServiceRequestItem, ServiceRequestMail,
                        SendTemplate, User, utcnow)
from app.platform.services import audit, jobs, mail, site
from app.collaboration.services import notifications, records

MAX_SELECTION = 500
RAW_ID_LIMIT = MAX_SELECTION * 20  # posted ids read before duplicates are dropped (APPSEC-002)
MAX_SUBJECT = 200
MAX_BODY = 10_000
MAX_EMAILS = 1000  # one send may not make more emails than this (records x recipients when sent one per record)
CONTROL = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
BUILT_IN = {  # key -> (name, subject, body); {count} and {sender} are filled in
    "review": ("Review these records", "Please review {count} records",
               "Please review the records below and tell us what you find.\n\nSent by {sender}."),
    "switch_off": ("Switch these off", "Please switch off {count} records",
                   "Please switch off the records below.\n\nSent by {sender}."),
    "remove": ("Remove these", "Please remove {count} records",
               "Please remove the records below.\n\nSent by {sender}."),
    "leaver": ("A leaver still holds these", "A leaver still holds {count} records",
               "The records below are still held by someone who has left. Please recover them.\n\nSent by {sender}."),
    "no_owner": ("Apps and agents with no owner", "{count} apps or agents have no owner",
                 "The apps and agents below have no owner. Please find one or switch them off.\n\nSent by {sender}."),
}
SEND_JOB = "service_desk.send"  # the job kind (app/platform/services/job_handlers.py)
MAIL_ATTEMPTS = 4  # tries of the job (the pause grows between them, app/platform/services/jobs.py)
ADDRESS_ERROR = "Enter a plain email address."
SUBJECT_ERROR = "The subject must be one line of at most 200 characters."


class SendError(Exception):
    """A send refused; the message is safe to show."""


class AlreadySent(SendError):
    """The confirm form's nonce was used before: ``request`` is the request that send made (#489)."""

    def __init__(self, request: ServiceRequest):
        super().__init__("This send was already made.")
        self.request = request


# ------------------------------------------------------------------ addresses and templates

def addresses(db: Session) -> list[ServiceDeskAddress]:
    return db.query(ServiceDeskAddress).order_by(ServiceDeskAddress.label, ServiceDeskAddress.address).all()


def add_address(db: Session, address: str, label: str, actor: str) -> ServiceDeskAddress:
    raw = address or ""
    if CONTROL.search(raw) or CONTROL.search(label or ""):
        raise SendError(ADDRESS_ERROR)
    clean = mail.valid_address(raw.strip())
    if not clean:
        raise SendError(ADDRESS_ERROR)
    if db.query(ServiceDeskAddress).filter(ServiceDeskAddress.address == clean.lower()).first():
        raise SendError("That address is already on the list.")
    row = ServiceDeskAddress(address=clean.lower(), label=(label or "").strip()[:100], created_by=actor[:254])
    db.add(row)
    db.flush()
    audit.record(db, actor, "create", "setting", None, f"Added service desk address {row.address}")
    return row


def remove_address(db: Session, address_id: int, actor: str) -> bool:
    row = db.get(ServiceDeskAddress, int(address_id))
    if row is None:
        return False
    db.delete(row)
    db.flush()
    audit.record(db, actor, "delete", "setting", None, f"Removed service desk address {row.address}")
    return True


@dataclass(frozen=True)
class Template:
    key: str
    name: str
    subject: str
    body: str
    built_in: bool


def templates(db: Session) -> list[Template]:
    out = [Template(k, n, s, b, True) for k, (n, s, b) in BUILT_IN.items()]
    out += [Template(f"custom:{t.id}", t.name, t.subject, t.body, False)
            for t in db.query(SendTemplate).order_by(SendTemplate.name)]
    return out


def template(db: Session, key: str) -> Template | None:
    return next((t for t in templates(db) if t.key == key), None)


def save_template(db: Session, name: str, subject: str, body: str, actor: str,
                  template_id: int | None = None) -> SendTemplate:
    name, subject, body = (name or "").strip(), (subject or "").strip(), (body or "").replace("\r\n", "\n").strip()
    if not name or len(name) > 100 or CONTROL.search(name):
        raise SendError("Give the template a name of at most 100 characters.")
    if not subject or len(subject) > MAX_SUBJECT or CONTROL.search(subject):
        raise SendError(SUBJECT_ERROR)
    if not body or len(body) > MAX_BODY:
        raise SendError(f"The text must be between 1 and {MAX_BODY} characters.")
    row = db.get(SendTemplate, int(template_id)) if template_id else SendTemplate()
    if row is None:
        raise SendError("No such template.")
    row.name, row.subject, row.body, row.updated_at, row.updated_by = name, subject, body, utcnow(), actor[:254]
    db.add(row)
    db.flush()
    audit.record(db, actor, "update", "setting", None, f"Saved the send template {name}")
    return row


# ------------------------------------------------------------------ selection

@dataclass
class Selection:
    kind: str
    records: list = field(default_factory=list)
    dropped: int = 0


def reload(db: Session, user: User, kind: str, ids: list) -> Selection:
    """The posted ids reloaded under ``user``'s scope (call 17). Ids the user cannot see, or that do not exist, are
    dropped and counted; duplicates are ignored; at most MAX_SELECTION."""
    if kind not in records.KINDS:
        raise SendError("Those records cannot be sent.")
    # Truncate before deduplicating (APPSEC-002): a post of more than RAW_ID_LIMIT entries is refused outright, and
    # the ids seen are tracked in a set, so a huge repetitive post is a short linear pass, never a quadratic one.
    if len(ids) > RAW_ID_LIMIT:
        raise SendError(f"Select at most {MAX_SELECTION} records at a time.")
    wanted: list[int] = []
    seen: set[int] = set()
    for raw in ids[:RAW_ID_LIMIT]:
        try:
            value = int(str(raw))
        except ValueError:
            continue
        if value not in seen:
            seen.add(value)
            wanted.append(value)
            if len(wanted) > MAX_SELECTION:
                raise SendError(f"Select at most {MAX_SELECTION} records at a time.")
    from sqlalchemy.orm import selectinload

    from app.models import Contract, ContractAsset
    from app.register.services.search_scope import scope_for

    target = records.KINDS[kind]
    out = Selection(kind)
    scope = scope_for(user)
    if not wanted or user.role == "staff" or not scope.allows("licence" if kind == "licence_product" else kind):
        out.dropped = len(wanted)
        return out
    query = db.query(target.model).filter(target.model.id.in_(wanted))
    if hasattr(target.model, "company_id"):
        query = query.filter(target.model.company_id == user.company_id)
    if kind == "asset":
        query = query.filter(scope.asset_clause())
        query = query.options(selectinload(Asset.owner), selectinload(Asset.custodian),
                              selectinload(Asset.location), selectinload(Asset.supplier))
    if kind == "contract":
        query = query.options(selectinload(Contract.supplier), selectinload(Contract.owner),
                              selectinload(Contract.asset_links).selectinload(ContractAsset.asset))
    if kind == "licence_product":
        from app.m365.services.listing_guard import tenant

        query = query.filter(tenant(db, user, target.model.tenant_id))
    found = {row.id: row for row in query}
    out.records = [found[rid] for rid in wanted if rid in found]
    out.dropped = len(wanted) - len(out.records)
    return out


def table(kind: str, rows: list, base_url: str = "") -> list[list[str]]:
    """The records as a table for the email: header first. Text only; escaping happens in mail.html_body.
    ``base_url`` is the register's own address; with it the Address column links to each asset."""
    if kind == "asset":
        head = ["Tag", "Name", "Category", "Serial", "Owner", "Address"]
        base = (base_url or "").rstrip("/")
        body = [[a.asset_tag, a.name, a.category, a.serial_number or "", a.owner.display_name if a.owner else "",
                 base + records.KINDS["asset"].link(a.id) if base else ""] for a in rows]
    else:
        head = ["Record"]
        body = [[records.name_of(r)] for r in rows]
    return [head] + [[str(c)[:300] for c in row] for row in body]


# ------------------------------------------------------------------ sending

def check_subject(subject: str) -> str:
    """Refuse (never strip) a subject with any control character, CR and LF included (call 18)."""
    if subject is None or CONTROL.search(subject) or not subject.strip() or len(subject.strip()) > MAX_SUBJECT:
        raise SendError(SUBJECT_ERROR)
    return subject.strip()


def send(db: Session, user: User, selection: Selection, recipient_ids: list, subject: str, body: str,
         template_key: str, per_record: bool, base_url: str = "", now: datetime | None = None,
         nonce: str | None = None) -> ServiceRequest:
    """Record a send: the request, one item per record, one mail row per email and the job that sends them. Nothing is
    emailed here. Raises ``AlreadySent`` when ``nonce`` was used before (a double submit or a replayed form)."""
    from app.platform.services import permissions

    if getattr(user, "role", None) == "staff" or not permissions.may_send_records(db, user):
        raise SendError("You cannot send records by email.")
    if not selection.records:
        raise SendError("Select at least one record you can see.")
    subject = check_subject(subject)
    text = (body or "").replace("\r\n", "\n").strip()
    if not text or len(text) > MAX_BODY:
        raise SendError(f"The text must be between 1 and {MAX_BODY} characters.")
    allowed = {a.id: a.address for a in addresses(db)}
    chosen = []
    for raw in recipient_ids:
        try:
            value = int(str(raw))
        except ValueError:
            raise SendError("Choose recipients from the list.") from None
        if value not in allowed:
            raise SendError("Choose recipients from the list.")
        if allowed[value] not in chosen:  # the same address ticked twice is sent to once
            chosen.append(allowed[value])
    if not chosen:
        raise SendError("Choose at least one recipient from the list.")
    groups = [[r] for r in selection.records] if per_record else [selection.records]
    if len(groups) * len(chosen) > MAX_EMAILS:
        raise SendError(f"That would send more than {MAX_EMAILS} emails at once. Select fewer records or recipients.")
    nonce = (nonce or "").strip()[:64] or None
    if nonce is not None:
        earlier = db.query(ServiceRequest).filter(ServiceRequest.nonce == nonce).first()
        if earlier is not None:
            raise AlreadySent(earlier)
    now = now or utcnow()
    request = ServiceRequest(sender_id=user.id, sender_email=user.email[:254], template=template_key[:100],
                             subject=subject, recipients=chosen, per_record=per_record, sent_at=now,
                             kind=selection.kind, body=text, base_url=(base_url or "")[:300], nonce=nonce)
    try:
        with db.begin_nested():  # two submits at once: the second meets the unique nonce here
            db.add(request)
            db.flush()
    except IntegrityError:
        earlier = db.query(ServiceRequest).filter(ServiceRequest.nonce == nonce).first() if nonce else None
        if earlier is None:
            raise
        raise AlreadySent(earlier) from None
    position = 0
    for group in groups:
        group_subject = subject if not per_record else f"{subject} ({records.name_of(group[0])})"[:MAX_SUBJECT]
        group_subject = CONTROL.sub(" ", group_subject)  # a record name never adds a line break to a header
        for address in chosen:
            db.add(ServiceRequestMail(request_id=request.id, position=position, recipient=address,
                                      subject=group_subject, record_ids=[int(r.id) for r in group]))
            position += 1
    for record in selection.records:
        rid = int(record.id)
        db.add(ServiceRequestItem(request_id=request.id, **records.refs(selection.kind, rid)))
        audit.record(db, user.email, "send", {"licence_product": "licence"}.get(selection.kind, selection.kind), rid,
                     f"Sent to the service desk ({', '.join(chosen)}), request {request.id}, template "
                     f"{template_key or 'none'}")
    db.flush()
    queue(db, request, user.email)
    return request


def queue(db: Session, request: ServiceRequest, actor: str) -> bool:
    """Queue the job that sends the request's unsent mails, in the caller's transaction (it commits). False when one
    is already waiting or running for this request."""
    return jobs.enqueue(db, SEND_JOB, {"request_id": request.id}, actor=actor, max_attempts=MAIL_ATTEMPTS,
                        active_key=f"{SEND_JOB}:{request.id}") is not None


@dataclass
class Delivery:
    sent: int = 0
    failed: int = 0
    pending: int = 0
    error: str = ""  # the first transport failure reported to the worker


def deliver(db: Session, request_id: int, encryption_key: str, branding, now: datetime | None = None) -> Delivery:
    """Send the mails of a committed request that are not yet ``sent``, in order, and record each outcome. Commits after
    every mail, so a crash never loses a mail already sent. A failed mail can be retried independently.
    A mail already ``sent`` is never touched."""
    from app.platform.services import permissions

    request = db.get(ServiceRequest, int(request_id))
    out = Delivery()
    if request is None:
        return out
    heading = branding.organisation_name or branding.product_name
    todo = (db.query(ServiceRequestMail).filter(ServiceRequestMail.request_id == request.id,
                                                ServiceRequestMail.status != "sent")
            .order_by(ServiceRequestMail.position).all())
    sender = db.get(User, request.sender_id) if request.sender_id else None
    allowed = {desk.address for desk in addresses(db)}
    for row in todo:
        found = []
        if (sender and sender.is_active and permissions.may_send_records(db, sender)
                and row.recipient in allowed and request.kind in records.KINDS):
            selection = reload(db, sender, request.kind, row.record_ids or [])
            if not selection.dropped:
                found = selection.records
        row.attempts += 1
        row.attempted_at = now or utcnow()
        if not found:
            row.status, row.error = "failed", "The records or destination are no longer available to the sender."
            db.commit()
            out.failed += 1
            continue
        # The address saved now, never the stored one: before #1008 that could be the Host header of the request.
        rows = table(request.kind, found, site.register_address(db))
        message = mail.Message(to=row.recipient, subject=row.subject, text=request.body + "\n\n" + _plain(rows),
                               html=mail.html_body(request.body, heading, branding.primary, table=rows))
        result = mail.send_message(db, encryption_key, "service_desk", message, request.sender_email)
        if result.ok:
            row.status, row.error, row.sent_at = "sent", "", now or utcnow()
            out.sent += 1
            # Queue one receipt atomically with the last successful delivery, including on retry.
            if row is todo[-1] and not out.failed:
                _receipt(db, request, "request_sent", row.sent_at)
            db.commit()
            continue
        row.status, row.error = "failed", (result.error or "failed")[:300]
        db.commit()
        out.failed += 1
        out.error = out.error or row.error
    return out


def _receipt(db: Session, request: ServiceRequest, event: str, now: datetime, actor: User | None = None) -> None:
    """Notify the sender once per request, linking the first record without exposing the rest of the selection."""
    if not request.sender_id:
        return
    sender = db.get(User, request.sender_id)
    if not sender or (actor and sender.company_id != actor.company_id):
        return
    item = db.query(ServiceRequestItem).filter_by(request_id=request.id).order_by(ServiceRequestItem.id).first()
    where = records.kind_of(item)
    if where:
        notifications.emit(db, [sender.id], "service_desk", event, (where[0].key, where[1]),
                           actor=actor, request_id=request.id, now=now, queue_emails=True)


@dataclass(frozen=True)
class MailStatus:
    total: int
    sent: int
    failed: int
    pending: int
    retrying: bool  # a job is queued or running for this request
    text: str  # one short plain sentence for the page; empty for a request made before 3.7.0 (it has no mail rows)
    failures: list[str]


def mail_status(db: Session, request: ServiceRequest) -> MailStatus:
    rows = db.query(ServiceRequestMail).filter_by(request_id=request.id).order_by(ServiceRequestMail.position).all()
    sent = sum(r.status == "sent" for r in rows)
    failed = [r for r in rows if r.status == "failed"]
    pending = sum(r.status == "pending" for r in rows)
    retrying = db.query(Job.id).filter(Job.active_key == f"{SEND_JOB}:{request.id}").first() is not None
    total = len(rows)
    plural = lambda n: f"{n} email{'' if n == 1 else 's'}"  # noqa: E731
    if not total:
        text = ""
    elif sent == total:
        text = "Sent." if total == 1 else f"All {total} emails are sent."
    elif not failed:
        text = f"Queued: {plural(total - sent)} will be sent in a moment."
    else:
        text = f"{sent} of {total} sent. {plural(len(failed))} could not be sent"
        text += (" and will be tried again." if retrying else ". Use Try again.")
        if pending:
            text += f" {pending} more wait{'s' if pending == 1 else ''} behind {'it' if len(failed) == 1 else 'them'}."
    return MailStatus(total, sent, len(failed), pending, retrying, text,
                      [f"{r.recipient}: {r.error}" for r in failed])


def retry(db: Session, user: User, request_id: int) -> bool:
    """Queue another try for the mails of a request that are not yet sent (caller commits). Only mails not yet sent
    are tried. False when nothing is unsent or a try is already waiting."""
    request = _request_for(db, user, request_id)
    unsent = (db.query(ServiceRequestMail.id).filter(ServiceRequestMail.request_id == request.id,
                                                    ServiceRequestMail.status != "sent").first())
    if unsent is None:
        return False
    return queue(db, request, user.email)


def _plain(rows: list[list[str]]) -> str:
    return "\n".join(" | ".join(row) for row in rows)


def open_requests(db: Session, kind: str, record_id: int) -> list[ServiceRequest]:
    column = getattr(ServiceRequestItem, records.KINDS[kind].column)
    ids = [i.request_id for i in db.query(ServiceRequestItem).filter(column == int(record_id))]
    if not ids:
        return []
    return (db.query(ServiceRequest).filter(ServiceRequest.id.in_(ids), ServiceRequest.closed_at.is_(None))
            .order_by(ServiceRequest.sent_at.desc()).all())


def _request_for(db: Session, user: User, request_id: int) -> ServiceRequest:
    """#343: the request, only for someone who may send records and can see every record in it (tag limits included).
    Anything else reads as "No such request.", so a hidden request is not confirmed to exist."""
    from app.platform.services import access, permissions

    request = db.get(ServiceRequest, int(request_id))
    if request is None or not permissions.may_send_records(db, user):
        raise SendError("No such request.")
    with access.unlimited(db):  # items on assets the reader cannot see would otherwise be left out of the list
        items = db.query(ServiceRequestItem).filter_by(request_id=request.id).all()
    for item in items:
        where = records.kind_of(item)
        if where and not records.can_see(db, user, where[0].key, where[1]):
            raise SendError("No such request.")
    return request


def set_reference(db: Session, user: User, request_id: int, reference: str) -> ServiceRequest:
    request = _request_for(db, user, request_id)
    clean = (reference or "").strip()
    if len(clean) > 100 or CONTROL.search(clean):
        raise SendError("The ticket reference must be one line of at most 100 characters.")
    request.ticket_reference = clean
    db.flush()
    _audit_items(db, user, request, f"Ticket reference for request {request.id} set to {clean or '(none)'}")
    return request


def close(db: Session, user: User, request_id: int, now: datetime | None = None) -> ServiceRequest:
    request = _request_for(db, user, request_id)
    db.refresh(request, with_for_update=True)
    if request.closed_at is not None:
        return request
    request.closed_at, request.closed_by = now or utcnow(), user.email[:254]
    db.flush()
    _audit_items(db, user, request, f"Closed service desk request {request.id}")
    _receipt(db, request, "request_closed", request.closed_at, user)
    return request


def _audit_items(db: Session, user: User, request: ServiceRequest, message: str) -> None:
    for item in db.query(ServiceRequestItem).filter_by(request_id=request.id):
        where = records.kind_of(item)
        if where:
            audit.record(db, user.email, "update", {"licence_product": "licence"}.get(where[0].key, where[0].key),
                         where[1], message)


def check_after_sync(db: Session, now: datetime | None = None) -> int:
    """Mark open asset items confirmed (the asset is retired, disposed, lost or gone) or still present, once per
    sync (call 20). Returns how many changed."""
    from app.platform.services import access

    now = now or utcnow()
    changed = 0
    with access.unlimited(db):
        q = (db.query(ServiceRequestItem).join(ServiceRequest, ServiceRequest.id == ServiceRequestItem.request_id)
             .filter(ServiceRequest.closed_at.is_(None), ServiceRequestItem.asset_id.isnot(None),
                     ServiceRequestItem.outcome != "confirmed"))
        for item in q.all():
            asset = db.get(Asset, item.asset_id)
            request = db.get(ServiceRequest, item.request_id)
            if asset is None or request is None:
                continue
            gone = asset.lifecycle_stage in constants.INACTIVE_STAGES
            outcome = "confirmed" if gone else "present"
            if item.checked_at is not None and item.checked_at < request.sent_at:
                continue
            if outcome != item.outcome:
                item.outcome, item.checked_at = outcome, now
                changed += 1
                if request.sender_id:
                    notifications.emit(db, [request.sender_id], "service_desk",
                                       "request_confirmed" if gone else "request_present", ("asset", asset.id),
                                       None, request_id=request.id, now=now, queue_emails=True)
            else:
                item.checked_at = now
    db.flush()
    return changed
