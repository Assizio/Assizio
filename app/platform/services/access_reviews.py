"""Company access reviews (#571). Decisions are evidence, never instructions to edit the source."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Iterable, Literal

from fastapi import HTTPException
from sqlalchemy import select

from app.models import SCOPES, ApiToken, ServiceAccount, User
from app.platform.services import access, csvio, permissions
from app.register.services import supplier_directory


@dataclass(frozen=True)
class Subject:
    kind: Literal["person", "service", "integration", "assistant"]
    id: int
    company_id: int | None
    name: str
    active: bool
    permissions: tuple[str, ...]
    last_used_at: datetime | None
    owner_only: bool = False
    usage_known: bool = True


@dataclass(frozen=True)
class Decision:
    subject: Subject
    reviewer_id: int
    owner_id: int
    outcome: str
    reason: str
    reviewed_at: datetime
    next_review: date


@dataclass(frozen=True)
class Review:
    subject: Subject
    owner_id: int | None = None
    purpose: str = ""
    next_review: date | None = None
    previous: Decision | None = None

    def flags(self, today: date) -> tuple[str, ...]:
        flags = []
        if self.owner_id is None:
            flags.append("Unassigned")
        if self.subject.kind != "person" and not self.purpose.strip():
            flags.append("Purpose missing")
        if self.next_review is None:
            flags.append("Date missing")
        elif self.next_review < today:
            flags.append("Overdue")
        elif self.next_review == today:
            flags.append("Due today")
        if not self.subject.active:
            flags.append("Inactive")
        if self.subject.last_used_at is None:
            flags.append("Never used" if self.subject.usage_known else "Use unknown")
        return tuple(flags)

    def outstanding(self, today: date) -> bool:
        return (self.previous is None or self.owner_id is None or self.next_review is None
                or self.next_review <= today or (self.subject.kind != "person" and not self.purpose.strip()))


def cell_status(review, owner: str | None, today: date, kind: str) -> tuple[str, str, str]:
    """DDR-017 (Review 1): the Access review cell as one chip and one line, worded here so every review link changes
    together. ``review`` is the stored review or None; ``owner`` its owner's name. Returns (tone, chip, line):
    warn "Review incomplete" naming only what is missing, warn when due or overdue, or ok "Reviewed"."""
    from app.templating import fmt_date

    purpose = (getattr(review, "purpose", "") or "").strip()
    next_review = getattr(review, "next_review", None)
    missing = []
    if not owner:
        missing.append("owner")
    if kind != "person" and not purpose:
        missing.append("purpose")
    if next_review is None:
        missing.append("review date")
    if missing:
        words = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + " or " + missing[-1]
        return "warn", "Review incomplete", f"No {words}"
    if next_review < today:
        return "warn", "Review overdue", f"Was due {fmt_date(next_review)}"
    if next_review == today:
        return "warn", "Review due today", f"Owner {owner}"
    return "ok", "Reviewed", f"Next review {fmt_date(next_review)}"


def rights_in_words(rights: Iterable[str]) -> list[str]:
    """``Subject.permissions`` as people read them: a connector's capability codes and an assistant's tool names become
    their labels. The stored evidence and the revision keep the codes, so earlier decisions still compare."""
    from app.connectors.base import CAPABILITY_LABELS
    from app.platform import extensions

    tool_titles_fn = extensions.load().capability("ai.tool_titles")
    titles = tool_titles_fn() if tool_titles_fn is not None else {}
    out = []
    for right in rights:
        label, bracket, name = right.partition(" (")
        if bracket and name.removesuffix(")") in titles:
            right = f"{label} ({titles[name.removesuffix(')')]})"
        out.append(CAPABILITY_LABELS.get(right, right))
    return out


def review_company(db, actor: User, company_id: int) -> int:
    """Reuse the installed #606 scope. Tag access to an asset cannot confer account review rights."""
    if not isinstance(actor, User) or actor.role != "admin" or not actor.is_active or not actor.id or actor.id < 0:
        raise HTTPException(403, "An active administrator is required.")
    scope = supplier_directory.scope_for_user(db, actor, company_id, require_supplier=False)
    if not scope.allowed() or not scope.unrestricted:
        raise HTTPException(403, "Account reviews require unrestricted access.")
    return scope.company


def _check_row(actor: User, company_id: int, row: Review) -> None:
    subject = row.subject
    if subject.company_id != company_id or (subject.owner_only and not actor.is_owner):
        raise HTTPException(403, "This record is outside the review.")
    if row.previous:
        old = row.previous.subject
        if (old.kind, old.id, old.company_id) != (subject.kind, subject.id, company_id):
            raise ValueError("The previous decision belongs to a different record.")


def person_subject(db, person: User) -> Subject:
    """Detail for a selected sign-in account, including team limits and current custom grants."""
    if not person.account or person.id <= 0:
        raise ValueError("Choose a person with a sign-in account.")
    rights = ["Owner" if person.is_owner else person.role.title()]
    if person.is_active:
        grants = permissions.grants_of(db, person)
        if grants is not None:
            rights.extend(f"{permissions.AREAS[k]} ({v})" for k, v in sorted(grants.areas.items()))
            rights.extend(permissions.ACTIONS[k] for k in sorted(grants.actions))
        if person.role == "staff":
            rights.append("Own items")
        else:
            tags = access.limit_for(db, person)
            rights.append("Unrestricted by tag" if tags is None else
                          "Permitted tag IDs " + ", ".join(map(str, sorted(tags))) if tags else "No assets")
    else:
        rights.append("Sign-in disabled")
    return Subject("person", person.id, person.company_id, person.display_name, person.is_active,
                   tuple(rights), person.last_sign_in_at, owner_only=person.is_owner)


def unassigned_service(db, actor: User, account_id: int, now: datetime) -> Subject:
    """Legacy service detail for Owner assignment only. Never infer company from a creator or token."""
    review_company(db, actor, actor.company_id)
    if not actor.is_owner:
        raise HTTPException(403, "Only the Owner can assign an unallocated service account.")
    account = db.get(ServiceAccount, account_id)
    if account is None or account.company_id is not None:
        raise HTTPException(404, "Service account not found.")
    return service_subject(db, account, now)


def service_subject(db, account, now):
    tokens = db.execute(select(ApiToken.scopes, ApiToken.is_active, ApiToken.expires_at, ApiToken.last_used_at)
                        .where(ApiToken.service_account_id == account.id))
    latest = None
    allowed = set()
    for scopes, active, expires, used in tokens:
        if used is not None and (latest is None or used > latest):
            latest = used
        if account.is_active and active and expires > now and isinstance(scopes, list):
            allowed.update(key for key in SCOPES if key in scopes and (key == "read" or account.role == "editor"))
    rights = (account.role.title(), *(SCOPES[k] for k in sorted(allowed)), "No inventory grant")
    return Subject("service", account.id, account.company_id, account.name, bool(allowed), rights, latest,
                   owner_only=account.company_id is None, usage_known=False)


def decide(db, actor: User, row: Review, *, owner_id: int, outcome: str, reason: str,
           next_review: date, now: datetime) -> Review:
    """Prepare a decision from a server-loaded row. The write route must authenticate afresh before saving."""
    if row.subject.company_id is None:
        raise ValueError("Assign a company before recording a decision.")
    company = review_company(db, actor, row.subject.company_id)
    _check_row(actor, company, row)
    if outcome not in ("retain", "change", "remove"):
        raise ValueError("Choose retain, change or remove.")
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise ValueError("Give a reason of up to 500 characters.")
    if type(next_review) is not date or next_review <= now.date():
        raise ValueError("Choose a future review date.")
    if type(owner_id) is not int or not 0 < owner_id <= 2147483647 or not db.scalar(
            select(User.id).where(User.id == owner_id, User.company_id == company, User.is_active.is_(True))):
        raise ValueError("Choose an active owner in this company.")
    decision = Decision(row.subject, actor.id, owner_id, outcome, reason, now, next_review)
    return replace(row, owner_id=owner_id, next_review=next_review, previous=decision)


def evidence_csv(db, actor: User, company_id: int, rows: Iterable[Review], now: datetime) -> str:
    """Only explicitly selected evidence fields. Leave free-text reasons and purpose in the review."""
    company = review_company(db, actor, company_id)

    def records():
        for row in rows:
            _check_row(actor, company, row)
            subject, prior = row.subject, row.previous
            yield (now.isoformat(), company, subject.kind, subject.id, subject.name,
                   tuple(rights_in_words(subject.permissions)),
                   subject.last_used_at, row.owner_id, row.next_review, row.flags(now.date()),
                   row.outstanding(now.date()), prior.outcome if prior else None,
                   prior.reviewed_at.isoformat() if prior else None, prior.reviewer_id if prior else None,
                   prior.owner_id if prior else None,
                   tuple(rights_in_words(prior.subject.permissions)) if prior else None)

    return csvio.to_csv(
        ["Exported UTC", "Company ID", "Type", "Record ID", "Name", "Current permissions", "Last use UTC",
         "Owner ID", "Next review", "Flags", "Outstanding", "Last decision", "Reviewed UTC", "Reviewer ID",
         "Owner at review", "Permissions at review"], records())
