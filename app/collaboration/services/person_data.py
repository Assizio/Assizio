"""Person erasure and subject access: the collaboration domain's kinds of record (issue #498;
app/platform/services/pseudonymise.py)."""
from __future__ import annotations

import re

from sqlalchemy import and_, case, cast, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONPATH

from app.models import (
    AssetCheckout, AssetConfirmation, CheckoutTerms, Comment, CommentMention, Notification, NotificationPreference,
    RecordFollow, SendTemplate, ServiceDeskAddress, ServiceRequest, ServiceRequestMail,
    CaseEvent, EntityLink, FreshserviceReference, RelationshipDecision, Suggestion,
)
from app.models.common import utcnow
from app.platform.services.pseudonymise import Ident, Kind, delete_rows, replace


def _checkout_where(i: Ident):
    return or_(AssetCheckout.user_id == i.person_id, i.email_match(AssetCheckout.recipient_email),
               i.email_match(AssetCheckout.checked_out_by), i.email_match(AssetCheckout.returned_by),
               i.contains_email(AssetCheckout.notes), i.contains_email(AssetCheckout.return_notes))


def _comment_where(i: Ident):
    return or_(Comment.author_id == i.person_id, Comment.person_id == i.person_id, i.contains_email(Comment.body))


def _comments_scrub(db, i: Ident) -> int:
    """Comments written on the person's own page are about them: their text is emptied the way a deleted comment is.
    Comments they wrote elsewhere stay as the organisation's record, with their address (if any) swapped."""
    n = db.execute(update(Comment).where(Comment.person_id == i.person_id).values(body="", deleted_at=utcnow())
                   .execution_options(synchronize_session=False)).rowcount or 0
    return n + replace(Comment, text=["body"])(db, i)


def _follow_where(i: Ident):
    return or_(RecordFollow.user_id == i.person_id, RecordFollow.person_id == i.person_id)


def _notification_where(i: Ident):
    return or_(Notification.user_id == i.person_id, Notification.person_id == i.person_id)


def _service_where(i: Ident):
    return or_(ServiceRequest.sender_id == i.person_id, i.email_match(ServiceRequest.sender_email),
               i.email_match(ServiceRequest.closed_by), i.json_contains_email(ServiceRequest.recipients))


def _suggestion_account(i: Ident):
    keys = [Suggestion.subject_key.iendswith(oid, autoescape=True) for oid in i.object_ids]
    return or_(*keys) if keys else false()


def _suggestion_about(i: Ident):
    """3.12.0 (#522 Slice 3B): inbox suggestions about the person, or whose text names them (a leaver's assets)."""
    named = ([c.icontains(n, autoescape=True) for n in i.names for c in (Suggestion.title, Suggestion.rationale)]
             if i.name_safe else [])
    return or_(and_(Suggestion.entity_type == "person", Suggestion.entity_id == i.person_id),
               Suggestion.subject_key == f"person:{i.person_id}", *named)


def _suggestion_where(i: Ident):
    return or_(_suggestion_account(i), _suggestion_about(i), Suggestion.case_owner_id == i.person_id,
               i.email_match(Suggestion.resolved_by),
               i.contains_email(Suggestion.dismiss_reason), i.contains_email(Suggestion.title),
               i.contains_email(Suggestion.rationale), i.json_contains_email(Suggestion.evidence_json))


def _suggestion_scrub(db, i: Ident) -> int:
    n = delete_rows(Suggestion, _suggestion_account)(db, i) if i.object_ids else 0
    return n + replace(Suggestion, _suggestion_about, emails=["resolved_by"], text=["dismiss_reason", "rationale"],
                       tied_text=["title"], tied_json=["evidence_json"])(db, i)


def _case_about(i: Ident):
    return or_(CaseEvent.owner_id == i.person_id, i.email_match(CaseEvent.actor),
               i.name_match(CaseEvent.ticket["owner"].as_string()))


def _case_where(i: Ident):
    return or_(_case_about(i), i.contains_email(CaseEvent.reason), i.json_contains_email(CaseEvent.ticket))


def _decision_where(i: Ident):
    # Undo can restore a resolver address from a withdrawn proposal.
    return or_(RelationshipDecision.actor_id == i.person_id, i.json_contains_email(RelationshipDecision.snapshot))


def _link_where(i: Ident):
    return or_(EntityLink.metadata_json["verified_by"].as_string() == str(i.person_id),
               i.json_contains_email(EntityLink.metadata_json))


_REQUEST_KINDS = ("request", "software_decision")


def _freshservice_addresses(i: Ident):
    # Use the same whole-address boundaries in PostgreSQL and Python, including tagged local parts.
    atom = r"[\w!#$%&*+/=?^`{|}~@-]"
    prefix = rf"(?<!{atom})(?<!{atom}[.'])"
    return [rf"{prefix}{re.escape(e)}(?![\w@-]|\.\w)" for e in i.emails]


def _freshservice_roles(i: Ident):
    # Legacy references may hold one review object, a list or no reviews. PostgreSQL rejects
    # scalars and JSON null in jsonb_array_elements, which would block the whole privacy request.
    raw = FreshserviceReference.detail["reviews"]
    normalised = case((func.jsonb_typeof(raw) == "array", raw),
                      (func.jsonb_typeof(raw) == "object", func.jsonb_build_array(raw)),
                      else_=func.jsonb_build_array())
    reviews = func.jsonb_array_elements(normalised).table_valued("value")
    reviewer = func.jsonb_extract_path_text(reviews.c.value, "reviewer")
    mine = or_(i.name_match(reviewer), func.lower(func.btrim(reviewer)).in_(i.emails + i.object_ids))
    reviewed = select(1).select_from(reviews).where(mine).exists()

    # Match the decoded values, never keys, JSON punctuation or another person's longer address.
    strings = func.jsonb_path_query_array(FreshserviceReference.detail,
                                          cast('strict $.** ? (@.type() == "string")', JSONPATH))
    values = func.jsonb_array_elements_text(strings).table_valued("value")
    mentions = or_(func.lower(func.btrim(values.c.value)).in_(i.object_ids),
                   *(values.c.value.regexp_match(p, flags="i") for p in _freshservice_addresses(i)))
    return {
        "reviewer": and_(FreshserviceReference.kind.in_(_REQUEST_KINDS), reviewed),
        "mentioned": select(1).select_from(values).where(mentions).exists(),
    }


def _freshservice_where(i: Ident):
    return or_(*_freshservice_roles(i).values())


def _freshservice_scrub(db, i: Ident) -> int:
    patterns = [re.compile(p, re.I) for p in _freshservice_addresses(i)]
    names = {n.lower() for n in i.names} if i.name_safe else set()

    def scrub(value):
        if isinstance(value, str):
            if value.strip().lower() in i.object_ids:
                return i.ref
            for pattern in patterns:
                value = pattern.sub(i.token_email, value)
        elif isinstance(value, list):
            return [scrub(v) for v in value]
        elif isinstance(value, dict):
            return {k: scrub(v) for k, v in value.items()}
        return value

    model = FreshserviceReference
    rows = db.execute(select(model.id, model.kind, model.detail, model.updated_at)
                      .where(_freshservice_where(i)).order_by(model.id).with_for_update())
    changes = []
    for key, kind, detail, at in rows:
        new = scrub(detail)
        # A reviewer named "Approved" must never rewrite the decision or another reviewer's name.
        if kind in _REQUEST_KINDS and isinstance(new, dict):
            reviews = new.get("reviews")
            for review in reviews if isinstance(reviews, list) else [reviews]:
                if not isinstance(review, dict):
                    continue
                reviewer = review.get("reviewer")
                if isinstance(reviewer, str) and reviewer.strip().lower() in names:
                    review["reviewer"] = i.token_name
        if new != detail:
            changes.append({"id": key, "detail": new, "updated_at": at})
    if changes:
        db.execute(update(model), changes)
    return len(changes)


KINDS: tuple[Kind, ...] = (
    Kind("confirmations", "Owner confirmations", AssetConfirmation,
         lambda i: or_(AssetConfirmation.user_id == i.person_id, i.email_match(AssetConfirmation.actor)),
         replace(AssetConfirmation, emails=["actor"]),
         "That they confirmed an asset, and when (a link and their address as the actor)",
         "Address replaced by their token address; the link stays; the date and asset kept"),
    Kind("checkouts", "Device check-outs", AssetCheckout, _checkout_where,
         replace(AssetCheckout, emails=["recipient_email", "checked_out_by", "returned_by"], text=["notes", "return_notes"],
                 name_when=[("recipient_name", lambda i: or_(AssetCheckout.user_id == i.person_id,
                                                              i.email_match(AssetCheckout.recipient_email)))]),
         "Who received a device (link, copied name and address), who handed it out or took it back, and notes",
         "Copied name and address replaced by their token; the dates, acceptance and device kept as evidence",
         ("id", "asset_id", "user_id", "recipient_email", "recipient_name", "checked_out_at", "checked_out_by", "notes",
          "accepted_at", "accepted_via", "returned_at", "returned_by", "return_notes")),
    Kind("comments", "Discussion comments", Comment, _comment_where, _comments_scrub,
         "Comments they wrote (an author link), comments on their own page, and their address inside any comment",
         "Comments on their page emptied like a deleted comment; comments they wrote stay with the token as author",
         ("id", "asset_id", "person_id", "contract_id", "team_id", "author_id", "body", "created_at", "edited_at", "deleted_at")),
    Kind("comment_mentions", "Mentions", CommentMention, lambda i: CommentMention.user_id == i.person_id,
         lambda db, i: 0, "That they were mentioned in a comment (a link only)",
         "Kept: the link points at the token person and holds nothing identifying"),
    Kind("follows", "Followed records", RecordFollow, _follow_where, delete_rows(RecordFollow, _follow_where),
         "Records they follow, and people who follow their page", "Deleted"),
    Kind("notifications", "Notifications", Notification, _notification_where, delete_rows(Notification, _notification_where),
         "Notifications sent to them, and notifications about their page", "Deleted"),
    Kind("notification_preferences", "Notification preferences", NotificationPreference,
         lambda i: NotificationPreference.user_id == i.person_id,
         delete_rows(NotificationPreference, lambda i: NotificationPreference.user_id == i.person_id),
         "How they chose to be notified", "Deleted"),
    Kind("service_requests", "Sends to the service desk", ServiceRequest, _service_where,
         replace(ServiceRequest, emails=["sender_email", "closed_by"], json_cols=["recipients"]),
         "Who sent records to the service desk, who closed the send, and typed recipient addresses",
         "Addresses replaced by their token address"),
    # 3.7.0 (#489): each queued service desk email keeps its own recipient address.
    Kind("service_request_mails", "Service desk emails", ServiceRequestMail,
         lambda i: i.email_match(ServiceRequestMail.recipient), replace(ServiceRequestMail, emails=["recipient"]),
         "Their address as the recipient of a service desk email", "Replaced by their token address"),
    Kind("suggestions", "Governance inbox suggestions", Suggestion, _suggestion_where, _suggestion_scrub,
         "Suggestions about them or their Microsoft 365 account, text that names them, case ownership and resolution",
         "Account suggestions deleted. Other suggestions retain ownership and use the person's token"),
    Kind("case_events", "Case history", CaseEvent, _case_where,
         replace(CaseEvent, _case_about, emails=["actor"], tied_text=["reason"], tied_json=["ticket"]),
         "Case actors and owners, reasons and linked ticket details",
         "Actor addresses and identifying text replaced with tokens. Revisions, times, actions and owner links retained"),
    Kind("relationship_decisions", "Relationship decisions", RelationshipDecision, _decision_where,
         replace(RelationshipDecision, lambda i: RelationshipDecision.actor_id == i.person_id, tied_json=["snapshot"]),
         "Reviewers, decision reasons and saved values used for undo",
         "Identifying text replaced with tokens. Review history, evidence and actor links retained"),
    Kind("relationship_reviews", "Relationship review details", EntityLink, _link_where,
         replace(EntityLink, _link_where, tied_json=["metadata_json"]),
         "Acceptance addresses and manual verification reasons on links",
         "Identifying text replaced with tokens. Links and their status retained"),
    Kind("freshservice_references", "Freshservice reviews", FreshserviceReference, _freshservice_where,
         _freshservice_scrub,
         "Reviewers and addresses in software request details",
         "Identifying text replaced with tokens. Request links and decisions retained",
         ("id", "kind", "external_id", "local_id", "updated_at"), derived_columns=_freshservice_roles),
    Kind("checkout_terms", "Check-out terms authorship", CheckoutTerms, lambda i: i.email_match(CheckoutTerms.created_by),
         replace(CheckoutTerms, emails=["created_by"]), "Their address as who saved a version of the terms",
         "Replaced by their token address; the terms text is never touched", ("id", "created_at", "created_by")),
    Kind("service_desk_addresses", "Service desk list authorship", ServiceDeskAddress,
         lambda i: i.email_match(ServiceDeskAddress.created_by), replace(ServiceDeskAddress, emails=["created_by"]),
         "Their address as who added a service desk address", "Replaced by their token address",
         ("id", "created_at", "created_by")),
    Kind("send_templates", "Send templates authorship", SendTemplate, lambda i: i.email_match(SendTemplate.updated_by),
         replace(SendTemplate, emails=["updated_by"]), "Their address as who last changed a template",
         "Replaced by their token address", ("id", "name", "updated_at", "updated_by")),
)
