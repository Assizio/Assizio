"""Notes and discussion on every record (#267, docs/NOTES-NOTIFY-SPEC.md calls 3 to 10; FINAL).

Comments are plain text. Mentions are ``@`` followed by an email address; every mentioned person must be able to see
the record, otherwise the comment is refused (call 8). Commenting follows the record; mentioned people and followers
are notified through services/notifications (never the author). Edit within 15 minutes by the author; delete by the
author or an Admin leaves "comment removed" and an audit event without the text. Functions flush; callers commit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Comment, CommentMention, RecordFollow, User, utcnow
from app.platform.services import audit
from app.collaboration.services import notifications, records

MAX_BODY = 5000
EDIT_MINUTES = 15
MENTION_RE = re.compile(r"(?<![\w.@])@([A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
LINK_RE = re.compile(r"https://[^\s<>\"']{1,500}")
REFUSE_MENTION = "You can mention only people who can see this record."
REMOVED = "comment removed"


class CommentError(Exception):
    """A comment change refused; the message is safe to show."""


@dataclass
class View:
    comment: Comment
    author: str
    can_edit: bool
    can_delete: bool


def _audit_entity(kind: str) -> str:
    return {"licence_product": "licence"}.get(kind, kind)


def thread(db: Session, kind: str, record_id: int, show_resolved: bool = False, *,
           viewer: User | None = None) -> list[Comment]:
    """Oldest first, the pinned comment first of all; resolved ones only when asked. On a team, only the comments of
    ``viewer``'s company (records.comment_clause)."""
    column = getattr(Comment, records.KINDS[kind].column)
    q = db.query(Comment).filter(column == int(record_id))
    if kind == "team":
        q = q.filter(records.comment_clause(db, viewer))
    if not show_resolved:
        q = q.filter(Comment.resolved_at.is_(None))
    rows = q.order_by(Comment.created_at, Comment.id).all()
    return sorted(rows, key=lambda c: not c.pinned)


def author_name(db: Session, comment: Comment) -> str:
    if comment.author_id is None:
        return "removed person"
    person = db.get(User, comment.author_id)
    return person.display_name if person else "removed person"


def mentioned_people(db: Session, body: str) -> list[User]:
    emails = {m.lower() for m in MENTION_RE.findall(body or "")}
    if not emails:
        return []
    from sqlalchemy import func

    return db.query(User).filter(func.lower(User.email).in_(sorted(emails))).all()


def _check_body(body: str) -> str:
    text = (body or "").replace("\r\n", "\n").strip()
    if not text:
        raise CommentError("Write something first.")
    if len(text) > MAX_BODY:
        raise CommentError(f"A comment can be at most {MAX_BODY} characters.")
    return text


def _check_mentions(db: Session, author: User, kind: str, record_id: int, text: str) -> list[User]:
    emails = {m.lower() for m in MENTION_RE.findall(text)}
    people = mentioned_people(db, text)
    if len(people) != len(emails) or any(
            not records.same_side(db, author, p, kind) or not records.can_see(db, p, kind, record_id) for p in people):
        raise CommentError(REFUSE_MENTION)  # the same answer for an unknown address and a person who cannot see it
    return people


def follow(db: Session, user: User, kind: str, record_id: int) -> bool:
    column = records.KINDS[kind].column
    exists = db.query(RecordFollow).filter(RecordFollow.user_id == user.id,
                                           getattr(RecordFollow, column) == int(record_id)).first()
    if exists:
        return False
    db.add(RecordFollow(user_id=user.id, **records.refs(kind, record_id)))
    db.flush()
    return True


def unfollow(db: Session, user: User, kind: str, record_id: int) -> bool:
    column = records.KINDS[kind].column
    count = db.query(RecordFollow).filter(RecordFollow.user_id == user.id,
                                          getattr(RecordFollow, column) == int(record_id)).delete()
    db.flush()
    return bool(count)


def is_following(db: Session, user: User, kind: str, record_id: int) -> bool:
    column = records.KINDS[kind].column
    return db.query(RecordFollow).filter(RecordFollow.user_id == user.id,
                                         getattr(RecordFollow, column) == int(record_id)).first() is not None


def followers(db: Session, kind: str, record_id: int) -> list[int]:
    column = records.KINDS[kind].column
    return [f.user_id for f in db.query(RecordFollow).filter(getattr(RecordFollow, column) == int(record_id))]


def add(db: Session, user: User, kind: str, record_id: int, body: str, mailer=None,
        now: datetime | None = None) -> Comment:
    if not records.can_write(db, user, kind, record_id):
        raise CommentError("You cannot comment on this record.")
    text = _check_body(body)
    people = _check_mentions(db, user, kind, record_id, text)
    now = now or utcnow()
    comment = Comment(author_id=user.id, company_id=user.company_id, body=text, created_at=now,
                      **records.refs(kind, record_id))
    db.add(comment)
    db.flush()
    for person in people:
        db.add(CommentMention(comment_id=comment.id, user_id=person.id))
    db.flush()
    earlier = {c.author_id for c in thread(db, kind, record_id, show_resolved=True, viewer=user)
               if c.id != comment.id and c.author_id}
    already = followers(db, kind, record_id)
    follow(db, user, kind, record_id)
    record = (kind, record_id)
    mentioned = [p.id for p in people]
    later = mailer is None  # #489: without a mailer of the caller's own, the emails go out from a job after the commit
    notifications.emit(db, mentioned, "mention", "mentioned", record, user, comment_id=comment.id, now=now,
                       mailer=mailer, queue_emails=later)
    repliers = [a for a in earlier if a not in mentioned]
    notifications.emit(db, repliers, "reply", "replied", record, user, comment_id=comment.id, now=now, mailer=mailer,
                       queue_emails=later)
    rest = [f for f in already if f not in mentioned and f not in repliers]
    notifications.emit(db, rest, "followed", "commented", record, user, comment_id=comment.id, now=now,
                       mailer=mailer, queue_emails=later)
    audit.record(db, user.email, "comment", _audit_entity(kind), record_id, f"Comment {comment.id} added")
    return comment


def _get(db: Session, user: User, comment_id: int) -> Comment:
    comment = db.get(Comment, int(comment_id))
    if comment is None or not records.can_see_comment(db, user, comment):
        raise CommentError("No such comment.")
    return comment


def _where(comment: Comment) -> tuple[str, int]:
    found = records.kind_of(comment)
    if found is None:
        raise CommentError("No such comment.")
    kind, rid = found
    return kind.key, rid


def can_edit(comment: Comment, user: User, now: datetime | None = None) -> bool:
    return (comment.deleted_at is None and comment.author_id == user.id
            and (now or utcnow()) - comment.created_at <= timedelta(minutes=EDIT_MINUTES))


def can_delete(comment: Comment, user: User) -> bool:
    return comment.deleted_at is None and (comment.author_id == user.id or getattr(user, "role", None) == "admin")


def edit(db: Session, user: User, comment_id: int, body: str, now: datetime | None = None) -> Comment:
    comment = _get(db, user, comment_id)
    kind, rid = _where(comment)
    if not records.can_write(db, user, kind, rid) or not can_edit(comment, user, now):
        raise CommentError("This comment can no longer be changed.")
    text = _check_body(body)
    people = _check_mentions(db, user, kind, rid, text)
    known = {m.user_id for m in db.query(CommentMention).filter_by(comment_id=comment.id)}
    comment.body, comment.edited_at = text, now or utcnow()
    new = [p for p in people if p.id not in known]
    for person in new:
        db.add(CommentMention(comment_id=comment.id, user_id=person.id))
    db.flush()
    notifications.emit(db, [p.id for p in new], "mention", "mentioned", (kind, rid), user, comment_id=comment.id,
                       queue_emails=True)
    audit.record(db, user.email, "comment", _audit_entity(kind), rid, f"Comment {comment.id} edited")
    return comment


def delete(db: Session, user: User, comment_id: int, now: datetime | None = None) -> Comment:
    comment = _get(db, user, comment_id)
    kind, rid = _where(comment)
    if not records.can_see(db, user, kind, rid) or not can_delete(comment, user):
        raise CommentError("You cannot remove this comment.")
    comment.body, comment.deleted_at, comment.pinned = "", now or utcnow(), False
    db.query(CommentMention).filter_by(comment_id=comment.id).delete()
    db.flush()
    audit.record(db, user.email, "comment", _audit_entity(kind), rid, f"Comment {comment.id} removed")
    return comment


def resolve(db: Session, user: User, comment_id: int, resolved: bool = True, now: datetime | None = None) -> Comment:
    comment = _get(db, user, comment_id)
    kind, rid = _where(comment)
    if not records.can_write(db, user, kind, rid) or comment.deleted_at is not None:
        raise CommentError("You cannot change this comment.")
    comment.resolved_at = (now or utcnow()) if resolved else None
    db.flush()
    audit.record(db, user.email, "comment", _audit_entity(kind), rid,
                 f"Comment {comment.id} {'resolved' if resolved else 'reopened'}")
    return comment


def pin(db: Session, user: User, comment_id: int, pinned: bool = True) -> Comment:
    """At most one pinned comment per record: pinning one unpins the others."""
    comment = _get(db, user, comment_id)
    kind, rid = _where(comment)
    if not records.can_write(db, user, kind, rid) or comment.deleted_at is not None:
        raise CommentError("You cannot change this comment.")
    if pinned:
        column = getattr(Comment, records.KINDS[kind].column)
        others = db.query(Comment).filter(column == rid, Comment.id != comment.id)
        if kind == "team":  # each company's own pin
            others = others.filter(records.comment_clause(db, user))
        others.update({Comment.pinned: False}, synchronize_session="fetch")
    comment.pinned = pinned
    db.flush()
    audit.record(db, user.email, "comment", _audit_entity(kind), rid,
                 f"Comment {comment.id} {'pinned' if pinned else 'unpinned'}")
    return comment


def split_links(text: str) -> list[tuple[str, str]]:
    """The text as (kind, value) pieces, kind "text" or "link", for templates to escape and link (call 4)."""
    out, last = [], 0
    for match in LINK_RE.finditer(text or ""):
        if match.start() > last:
            out.append(("text", text[last:match.start()]))
        out.append(("link", match.group(0)))
        last = match.end()
    if last < len(text or ""):
        out.append(("text", text[last:]))
    return out
