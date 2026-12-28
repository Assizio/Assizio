"""Notes and discussion on record pages (#267, #282; docs/NOTES-NOTIFY-SPEC.md, Task X1).

The X1 routes of the spec's route map: comments, follow and unfollow on a record, the mention suggestions, and
edit, delete, resolve, reopen, pin and unpin on a comment. Also the Notes form on team and licence product pages,
and the helper every record page route calls for the Discussion panel.

The services decide every rule (who may comment, mention, edit, delete, resolve or pin; who can see a record).
This module reads the form, calls the service, commits or rolls back, puts the answer in a flash and redirects
303 to the record page. A refused change keeps the typed text in the session for the form.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import Comment, Team, User
from app.security import require_csrf
from app.platform.services import audit, companies, permissions
from app.collaboration.services import comments, records, selection
from app.collaboration.services.comments import CommentError
from app.platform.services.form_errors import FieldError
from app.deps import form_fields, get_db, user_dep

router = APIRouter()

NOTES_MAX = 5000
NOTES_FIELDS = ("description", "notes")
NOTES_KINDS = ("team", "licence_product")  # person notes are in the person's edit form; asset and contract have their own
DRAFT_KEY = "discussion_draft"
EXCERPT = 200
MENTION_MIN = 3
MENTION_LIMIT = 10


@dataclass
class ThreadItem:
    """One comment as the Discussion panel shows it."""

    comment: Comment
    author: str
    pieces: list[tuple[str, str]]
    removed: bool
    edited: bool
    can_edit: bool
    can_delete: bool
    can_resolve: bool
    can_pin: bool
    edit_text: str | None  # the text to show in the open edit form (a refused edit), else None


@dataclass
class HistoryComment:
    """A comment shown among the audit events on the asset History tab (the fields _timeline.html reads)."""

    at: datetime
    actor: str
    action: str
    summary: str
    changes: None = None


def _kind_or_404(kind: str) -> records.Kind:
    if kind not in records.KINDS:
        raise HTTPException(404)
    return records.KINDS[kind]


def _comment_or_404(db: Session, comment_id: int, user: User) -> Comment:
    """The comment, or 404 when there is none or its record is not one this person can see (#393): checked before any
    redirect is built, so the record's type and id never reach a person who may not see it."""
    comment = db.get(Comment, int(comment_id))
    if comment is None:
        raise HTTPException(404)
    found = records.kind_of(comment)
    if (found is None or not records.can_see(db, user, found[0].key, found[1])
            or not records.can_see_comment(db, user, comment)):
        raise HTTPException(404)
    return comment


def _link_of(comment: Comment) -> str:
    found = records.kind_of(comment)
    if found is None:
        raise HTTPException(404)
    kind, rid = found
    return kind.link(rid)


def _done(request: Request, url: str, message: str) -> Response:
    request.session["flash"] = message
    return RedirectResponse(url, status_code=303)


def _refused(request: Request, url: str, message: str, draft_key: str | None = None, text: str = "") -> Response:
    request.session["flash"] = message
    if draft_key is not None:
        request.session[DRAFT_KEY] = {"key": draft_key, "text": text}
    return RedirectResponse(url, status_code=303)


def _take_draft(request: Request, key: str) -> str | None:
    draft = request.session.get(DRAFT_KEY)
    if isinstance(draft, dict) and draft.get("key") == key:
        request.session.pop(DRAFT_KEY, None)
        return str(draft.get("text") or "")
    return None


def _href(request: Request, **changes: str) -> str:
    """The page's own address with its query changed (empty value removes the key), anchored to the panel."""
    query = dict(request.query_params)
    for key, value in changes.items():
        if value:
            query[key] = value
        else:
            query.pop(key, None)
    text = urlencode(query)
    return request.url.path + (f"?{text}" if text else "") + "#discussion"


# ---------------------------------------------------------------------------
# The Discussion panel: one call from each record page route
# ---------------------------------------------------------------------------

def thread_context(db: Session, request: Request, user: User, kind: str, record_id: int, *,
                   history_card: bool = False, events: list | None = None) -> dict:
    """The template context for ``_discussion.html`` on a record page.

    ``history_card`` is True on the asset page, which has a History tab; ``events`` is that tab's audit events,
    passed only when the History tab is shown. With ``?history=comments`` the comments (not removed) join the
    events, newest first. A draft kept after a refused change is shown again here, once.
    """
    spec = records.KINDS[kind]
    rid = int(record_id)
    show_resolved = request.query_params.get("resolved") == "1"
    history_on = request.query_params.get("history") == "comments"
    is_open = records.can_see(db, user, kind, rid)
    everything = comments.thread(db, kind, rid, show_resolved=True, viewer=user) if is_open else []
    shown = [c for c in everything if show_resolved or c.resolved_at is None]
    can_write = records.can_write(db, user, kind, rid)
    notes_open = records.notes_open(db, user, kind, rid)
    compose_draft = _take_draft(request, f"{kind}:{rid}") or ""
    items = []
    for c in shown:
        removed = c.deleted_at is not None
        edit_text = _take_draft(request, f"comment:{c.id}")
        items.append(ThreadItem(
            comment=c,
            author=comments.author_name(db, c),
            pieces=[] if removed else comments.split_links(c.body or ""),
            removed=removed,
            edited=c.edited_at is not None and not removed,
            can_edit=can_write and comments.can_edit(c, user),
            can_delete=comments.can_delete(c, user),
            can_resolve=can_write and not removed,
            can_pin=can_write and not removed,
            edit_text=edit_text,
        ))
    context = {
        "thread": items,
        "discussion_kind": kind,
        "discussion_id": rid,
        "discussion_link": spec.link(rid),
        "discussion_following": comments.is_following(db, user, kind, rid),
        "can_write": can_write,
        "discussion_open": is_open,  # False on a team no one of the reader's company has a part in (#1008)
        "notes_open": notes_open,
        "notes_editable": can_write and notes_open,  # the notes route checks both itself
        "show_resolved": show_resolved,
        "resolved_count": sum(1 for c in everything if c.resolved_at is not None),
        "resolved_href": _href(request, resolved="" if show_resolved else "1"),
        "history_card": history_card,
        "history_on": history_on,
        "compose_draft": compose_draft,
        "mentions_url": f"/records/{kind}/{rid}/mentions" if can_write and permissions.can(db, user, "people", "view") else "",
        "edit_minutes": comments.EDIT_MINUTES,
        "max_body": comments.MAX_BODY,
        # #266: the record's open service desk requests, for _request_chips.html (included next to the thread)
        **selection.request_chips(db, user, kind, rid, request.url.path),
    }
    if events is not None:
        merged = list(events)
        if history_on:
            merged += [HistoryComment(at=c.created_at, actor=comments.author_name(db, c), action="comment",
                                      summary=_excerpt(c.body))
                       for c in everything if c.deleted_at is None]
            merged.sort(key=lambda e: e.at, reverse=True)
        context["events"] = merged
    return context


def _excerpt(text: str) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= EXCERPT else flat[:EXCERPT] + "…"


# ---------------------------------------------------------------------------
# Comments, follow and mentions on a record
# ---------------------------------------------------------------------------

@router.post("/records/{kind}/{record_id}/comments")
def add_comment(kind: str, record_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf),
                form: dict[str, str] = Depends(form_fields)) -> Response:
    _kind_or_404(kind)
    link = records.KINDS[kind].link(record_id)
    text = form.get("body", "")
    try:
        comment = comments.add(db, user, kind, record_id, text)  # #489: the emails go from a job after the commit
    except CommentError as error:
        db.rollback()
        return _refused(request, f"{link}#discussion", str(error), f"{kind}:{int(record_id)}", text)
    db.commit()
    return _done(request, f"{link}#comment-{comment.id}", "Comment added.")


@router.post("/records/{kind}/{record_id}/follow")
def follow_record(kind: str, record_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    _kind_or_404(kind)
    if not records.can_see(db, user, kind, record_id):
        raise HTTPException(404)
    comments.follow(db, user, kind, record_id)
    db.commit()
    return _done(request, records.KINDS[kind].link(record_id) + "#discussion", "You follow this record.")


@router.post("/records/{kind}/{record_id}/unfollow")
def unfollow_record(kind: str, record_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    _kind_or_404(kind)
    if not records.can_see(db, user, kind, record_id):
        raise HTTPException(404)
    comments.unfollow(db, user, kind, record_id)
    db.commit()
    return _done(request, records.KINDS[kind].link(record_id) + "#discussion",
                 "You no longer follow this record.")


@router.get("/records/{kind}/{record_id}/mentions")
def mention_suggestions(kind: str, record_id: int, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("viewer")), q: str = "") -> JSONResponse:
    """People who can see the record whose name or email matches ``q`` (three characters or more), at most ten.
    Looking up names requires both record edit rights and access to People."""
    _kind_or_404(kind)
    if not records.can_see(db, user, kind, record_id):
        raise HTTPException(404)
    if not records.can_write(db, user, kind, record_id) or not permissions.can(db, user, "people", "view"):
        raise HTTPException(403, "You cannot look up people on this record.")
    query = (q or "").strip()
    if len(query) < MENTION_MIN:
        return JSONResponse([])
    people = records.visible_people(db, kind, record_id, query, limit=MENTION_LIMIT, viewer=user)
    return JSONResponse([{"name": person.display_name, "email": person.email} for person in people])


# ---------------------------------------------------------------------------
# Changes to one comment
# ---------------------------------------------------------------------------

@router.post("/comments/{comment_id}/edit")
def edit_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf),
                 form: dict[str, str] = Depends(form_fields)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    anchor = f"#comment-{comment.id}"
    link = _link_of(comment)
    text = form.get("body", "")
    try:
        comments.edit(db, user, comment.id, text, now=None)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + anchor, str(error), f"comment:{comment.id}", text)
    db.commit()
    return _done(request, link + anchor, "Comment changed.")


@router.post("/comments/{comment_id}/delete")
def delete_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    anchor = f"#comment-{comment.id}"
    link = _link_of(comment)
    try:
        comments.delete(db, user, comment.id)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + "#discussion", str(error))
    db.commit()
    return _done(request, link + anchor, "Comment removed.")


@router.post("/comments/{comment_id}/resolve")
def resolve_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                    user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    link = _link_of(comment)
    try:
        comments.resolve(db, user, comment.id, True)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + "#discussion", str(error))
    db.commit()
    return _done(request, link + "#discussion", "Comment resolved.")


@router.post("/comments/{comment_id}/reopen")
def reopen_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    anchor = f"#comment-{comment.id}"
    link = _link_of(comment)
    try:
        comments.resolve(db, user, comment.id, False)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + anchor, str(error))
    db.commit()
    return _done(request, link + anchor, "Comment reopened.")


@router.post("/comments/{comment_id}/pin")
def pin_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    anchor = f"#comment-{comment.id}"
    link = _link_of(comment)
    try:
        comments.pin(db, user, comment.id, True)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + anchor, str(error))
    db.commit()
    return _done(request, link + anchor, "Comment pinned.")


@router.post("/comments/{comment_id}/unpin")
def unpin_comment(comment_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("viewer")), _csrf: object = Depends(require_csrf)) -> Response:
    comment = _comment_or_404(db, comment_id, user)
    anchor = f"#comment-{comment.id}"
    link = _link_of(comment)
    try:
        comments.pin(db, user, comment.id, False)
    except CommentError as error:
        db.rollback()
        return _refused(request, link + anchor, str(error))
    db.commit()
    return _done(request, link + anchor, "Comment unpinned.")


# ---------------------------------------------------------------------------
# Description and Notes on teams and licence products (the person's are in the person's edit form)
# ---------------------------------------------------------------------------

def _clean(text: object) -> str:
    return str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def notes_errors(form: dict[str, str]) -> list[FieldError]:
    """Each of Description and Notes at most NOTES_MAX characters (plain text)."""
    labels = {"description": "Description", "notes": "Notes"}
    out = []
    for field in NOTES_FIELDS:
        if field in form and len(_clean(form.get(field))) > NOTES_MAX:
            out.append(FieldError(f"{labels[field]} must be at most {NOTES_MAX:,} characters.", field))
    return out


def save_notes(db: Session, actor: str, kind: str, record, form: dict[str, str]) -> list[str]:
    """Set the Description and Notes the form carries (a field not in the form is left alone). Imports never call
    this. One audit line names the fields that changed; the text itself is not written to the audit trail."""
    changed = []
    for field in NOTES_FIELDS:
        if field not in form:
            continue
        new = _clean(form.get(field))
        if (getattr(record, field, None) or "") != new:
            setattr(record, field, new)
            changed.append(field)
    if changed:
        spec = records.KINDS[kind]
        audit.record(db, actor, "update", spec.label, record.id,
                     f"Changed {' and '.join(changed)} on {spec.label} {records.name_of(record)}")
    return changed


@router.post("/records/{kind}/{record_id}/notes")
def save_record_notes(kind: str, record_id: int, request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("editor", unlimited=True)),
                      _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    if kind not in NOTES_KINDS:
        raise HTTPException(404)
    link = records.KINDS[kind].link(record_id)
    if kind == "team":  # two companies writing the first words at once: the second waits, then finds them taken
        db.query(Team).filter(Team.id == record_id).populate_existing().with_for_update().first()
    if not records.notes_open(db, user, kind, record_id):
        raise HTTPException(404)
    if not records.can_write(db, user, kind, record_id):
        return _refused(request, link + "#notes", "You cannot change these notes.")
    errors = notes_errors(form)
    if errors:
        db.rollback()
        return _refused(request, link + "#notes", "; ".join(errors))
    record = db.get(records.KINDS[kind].model, int(record_id))
    changed = save_notes(db, user.email, kind, record, form)
    if isinstance(record, Team):  # the words are the company's that wrote them, and anyone's to write once emptied
        record.notes_company_id = companies.own_company(db, user) if record.description or record.notes else None
    db.commit()
    return _done(request, link + "#notes", "Notes saved." if changed else "No change to the notes.")
