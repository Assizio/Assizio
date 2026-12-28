"""Review the current source records within one company. Historical evidence cannot grant access."""

from dataclasses import replace
from datetime import date
import hashlib

from fastapi import HTTPException
from sqlalchemy import Date, and_, cast, func, literal, or_, select, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.ids import parse_id
from app.models import (
    AccessDecision, AccessReview, Integration, ServiceAccount, SignInAccount, User,
)
from app.platform.services import access_reviews as reviews, admin_lists, audit, connection_reviews, csvio
from app.platform.services.review_auth import PATH
from app.register.services.list_filters import Column, Field

KINDS = {"person": "Sign-in account", "service": "Service account", "integration": "Integration",
         "assistant": "Assistant grant"}
OUTCOMES = {"retain": "Retain", "change": "Change", "remove": "Remove"}


def sources(company, actor):
    from app.platform import extensions
    from app.platform.services import entitlements

    people = (select(literal("person").label("kind"), User.id.label("subject_id"), User.display_name.label("name"))
              .join(SignInAccount, SignInAccount.person_id == User.id).where(User.company_id == company))
    if not actor.is_owner:
        people = people.where(SignInAccount.is_owner.is_(False))
    integrations = select(literal("integration"), Integration.id, Integration.name).where(Integration.company_id == company)
    parts = [people]
    if entitlements.active_can_read(entitlements.INTELLIGENCE):
        parts.append(select(literal("service"), ServiceAccount.id, ServiceAccount.name)
                     .where(ServiceAccount.company_id == company))
    else:
        core = [kind for kind, module in entitlements.CONNECTOR_ENTITLEMENTS.items() if not module]
        integrations = integrations.where(Integration.kind.in_(core))
    parts.append(integrations)
    assistants = extensions.load().capability("ai.assistant_review_source")
    if callable(assistants) and entitlements.active_can_read(entitlements.INTELLIGENCE):
        parts.insert(1, assistants(company, actor))
    return union_all(*parts).subquery()


def register(db, actor, params, now, *, export=False):
    params, options = admin_lists.settings(db, actor, "access_reviews", PATH, params)
    company = reviews.review_company(db, actor, params.get("company_id", actor.company_id))
    src = sources(company, actor).c
    profile, decision = AccessReview, AccessDecision
    pending = or_(User.id.is_(None), profile.next_review <= now.date(), decision.id.is_(None),
                  and_(src.kind != "person", profile.purpose == ""))
    query = (db.query(src.kind, src.subject_id, User.display_name.label("owner"), User.id.label("active_owner"),
                      profile, decision)
             .outerjoin(profile, and_(profile.company_id == company, profile.kind == src.kind,
                                      profile.subject_id == src.subject_id))
             .outerjoin(User, and_(User.id == profile.owner_id, User.company_id == company, User.is_active.is_(True)))
             .outerjoin(decision, and_(decision.review_id == profile.id, decision.revision == profile.revision))
             .order_by(profile.next_review.asc().nullsfirst(), src.kind, src.subject_id))
    fields = [Field("name", "Record", "text", src.name),
              Field("kind", "Type", "choice", src.kind, tuple(KINDS.items())),
              Field("owner", "Accountable owner", "text", User.display_name),
              Field("purpose", "Approved purpose", "text", profile.purpose),
              Field("next_review", "Next review", "date", profile.next_review),
              Field("outcome", "Decision", "choice", decision.outcome, tuple(OUTCOMES.items())),
              Field("reviewed", "Reviewed", "date", cast(decision.reviewed_at, Date)),
              Field("outstanding", "Outstanding", "boolean", pending),
              Field("overdue", "Overdue", "boolean", func.coalesce(profile.next_review < now.date(), False))]
    columns = [Column(f.key, f.label, f.key == "name") for f in fields[:7]]
    columns.extend([Column("flags", "Review status"), Column("permissions", "Effective access"),
                    Column("last_used", "Last recorded use")])
    rows, context = admin_lists.page(query, "access_reviews", PATH, params, fields, columns,
                                     (src.kind + cast(src.subject_id, src.name.type)), legacy=("company_id",),
                                     size=25, options=options, export=export)
    context["selection"] = hashlib.sha256(str(params).encode()).hexdigest()
    return company, rows, context


def visible_csv(db, app, actor, company, items, now, listing):
    """Project only the selected exportable columns. Keep free text in the restricted record."""
    company = reviews.review_company(db, actor, company)
    keys = [key for key in listing["controls"]["selected"] if key != "purpose"]

    def records():
        for item in items:
            row = listed(db, app, actor, company, item, now)
            subject, prior = row.subject, row.previous
            state = "Outstanding" if row.outstanding(now.date()) else "Reviewed"
            values = {
                "name": subject.name, "kind": KINDS[subject.kind], "owner": item.owner or "Unassigned",
                "next_review": row.next_review, "outcome": OUTCOMES[prior.outcome] if prior else "No decision",
                "reviewed": prior.reviewed_at if prior else None,
                "flags": (state, *row.flags(now.date())), "permissions": tuple(reviews.rights_in_words(subject.permissions)),
                "last_used": subject.last_used_at or ("Never used" if subject.usage_known else "Use unknown"),
            }
            yield [values[key] for key in keys]

    return csvio.to_csv([listing["labels"][key] for key in keys], records())


def load(db, app, actor, company, kind, ident, now):
    company = reviews.review_company(db, actor, company)
    src = sources(company, actor).c
    if not ident or not db.scalar(select(src.subject_id).where(src.kind == kind, src.subject_id == ident)):
        raise HTTPException(404, "Review record unavailable.")
    profile = db.query(AccessReview).filter_by(company_id=company, kind=kind, subject_id=ident).one_or_none()
    owner = last = None
    if profile:
        owner = db.query(User.id).filter_by(id=profile.owner_id, company_id=company, is_active=True).scalar()
        last = db.query(AccessDecision).filter_by(review_id=profile.id).order_by(AccessDecision.revision.desc()).first()
    return _review(db, app, actor, company, kind, ident, now, profile, owner, last), profile


def listed(db, app, actor, company, item, now):
    """Reuse the scoped ownership and decision joins for both display and evidence."""
    return _review(db, app, actor, company, item.kind, item.subject_id, now,
                   item.AccessReview, item.active_owner, item.AccessDecision)


def _review(db, app, actor, company, kind, ident, now, profile, owner, last):
    if kind == "person":
        subject = reviews.person_subject(db, db.get(User, ident))
    elif kind == "service":
        subject = reviews.service_subject(db, db.get(ServiceAccount, ident), now)
    elif kind == "integration":
        subject = connection_reviews.integration_subject(db, actor, company, ident)
    else:
        subject = connection_reviews.assistant_subject(db, app, actor, company, ident, now)
    row = reviews.Review(subject)
    if profile:
        previous = None
        if last:
            previous = reviews.Decision(replace(subject, permissions=tuple(last.permissions)), last.reviewer_id,
                                        last.owner_id, last.outcome, last.reason, last.reviewed_at, last.next_review)
        row = reviews.Review(subject, owner, profile.purpose, profile.next_review, previous)
    reviews._check_row(actor, company, row)
    return row


def revision(row, profile):
    item = row.subject
    values = (item.company_id, item.kind, item.id, item.name, item.active, item.permissions, row.owner_id,
              profile.revision if profile else 0)
    return hashlib.sha256(repr(values).encode()).hexdigest()


def save(db, actor, row, profile, form, now):
    if revision(row, profile) != form.get("revision"):
        raise HTTPException(409, "The record has changed. Reload and review the current permissions.")
    purpose = form.get("purpose", "").strip()
    item = row.subject
    if len(purpose) > 500 or (item.kind != "person" and not purpose):
        raise ValueError("Give an approved purpose of up to 500 characters.")
    try:
        due = date.fromisoformat(form.get("next_review", ""))
    except ValueError:
        raise ValueError("Give the next review date.") from None
    reviewed = reviews.decide(db, actor, row, owner_id=parse_id(form.get("owner_id")), outcome=form.get("outcome"),
                              reason=form.get("reason", ""), next_review=due, now=now)
    decision = reviewed.previous
    if profile is None:
        profile = AccessReview(company_id=item.company_id, kind=item.kind, subject_id=item.id, revision=1)
        db.add(profile)
    else:
        profile.revision += 1
    profile.owner_id, profile.purpose, profile.next_review = reviewed.owner_id, purpose, due
    try:
        db.flush()
        db.add(AccessDecision(review_id=profile.id, revision=profile.revision, reviewer_id=actor.id,
                              owner_id=profile.owner_id, purpose=purpose, outcome=decision.outcome,
                              reason=decision.reason, reviewed_at=now, next_review=due,
                              permissions=list(item.permissions)))
        audit.record(db, actor.email, "review", "access_review", profile.id,
                     f"Company {item.company_id}, {item.kind} {item.id}, decision {decision.outcome}, "
                     f"owner {profile.owner_id}, next review {due}")
        db.commit()
    except (IntegrityError, StaleDataError):
        db.rollback()
        raise HTTPException(409, "The review changed. Reload before submitting again.") from None
