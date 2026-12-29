"""Collaboration models: software requests, owner confirmation, check-outs, comments, notifications, service desk sends.

Part of the ORM models; ``app.models`` re-exports every name here (issue #415).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from datetime import date, datetime
from decimal import Decimal

if TYPE_CHECKING:
    from app.platform.models import User
    from app.register.models import Asset, Supplier

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.common import utcnow


class SoftwareRequest(Base):
    """A new software / service request decided in Freshservice, recorded here once it is approved or denied.

    The request, DPIA detail and reviews are run in Freshservice and the GRC tool; this is the
    register's copy of the outcome, so approved software traces back to its approval and
    denied software is on record. Added in 1.1 (revision 0002).
    """

    __tablename__ = "software_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    fs_ticket: Mapped[str | None] = mapped_column(String(40), unique=True, default=None)  # e.g. SR-12345
    fs_url: Mapped[str | None] = mapped_column(String(500), default=None)
    application_name: Mapped[str] = mapped_column(String(300), index=True)
    application_type: Mapped[str | None] = mapped_column(String(30), default=None)  # APPLICATION_TYPES key
    version_required: Mapped[str | None] = mapped_column(String(100), default=None)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    purpose: Mapped[str | None] = mapped_column(Text, default=None)
    requester_email: Mapped[str | None] = mapped_column(String(254), default=None)
    application_owner: Mapped[str | None] = mapped_column(String(200), default=None)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    deployment: Mapped[str | None] = mapped_column(Text, default=None)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)  # exact (2.14.0)
    currency: Mapped[str] = mapped_column(String(3), default="GBP")
    needed_by: Mapped[date | None] = mapped_column(Date, default=None)
    contract_term: Mapped[str | None] = mapped_column(String(100), default=None)

    # company / supplier
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), index=True, default=None)
    company_is_supplier: Mapped[str | None] = mapped_column(String(10), default=None)  # YES_NO_UNKNOWN

    # data (the DPIA screening questions from the Freshservice form; the full DPIA lives in the GRC tool)
    data_types_processed: Mapped[str | None] = mapped_column(String(300), default=None)
    data_types_collected: Mapped[list | None] = mapped_column(JSONB, default=None)
    contains_personal_data: Mapped[str | None] = mapped_column(String(10), default=None)  # YES_NO_UNKNOWN
    data_storage: Mapped[str | None] = mapped_column(String(200), default=None)
    data_location: Mapped[str | None] = mapped_column(String(200), default=None)
    retained_for_contract: Mapped[str | None] = mapped_column(String(10), default=None)  # YES_NO_UNKNOWN
    data_retention: Mapped[str | None] = mapped_column(String(300), default=None)
    ai_used: Mapped[str | None] = mapped_column(String(10), default=None)  # YES_NO_UNKNOWN
    dpia_required: Mapped[str | None] = mapped_column(String(10), default=None)  # YES_NO_UNKNOWN
    grc_reference: Mapped[str | None] = mapped_column(String(120), default=None)

    # outcome
    decision: Mapped[str] = mapped_column(String(30), index=True)  # REQUEST_DECISIONS key
    decision_date: Mapped[date | None] = mapped_column(Date, default=None)
    decided_by: Mapped[str | None] = mapped_column(String(200), default=None)
    conditions: Mapped[str | None] = mapped_column(Text, default=None)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), index=True, default=None)

    created_by: Mapped[str | None] = mapped_column(String(254), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    supplier: Mapped[Supplier | None] = relationship()
    owner: Mapped[User | None] = relationship()
    asset: Mapped[Asset | None] = relationship()
    reviews: Mapped[list[SoftwareReview]] = relationship(
        back_populates="request", cascade="all, delete-orphan", order_by="SoftwareReview.id"
    )


class SoftwareReview(Base):
    """One review stage's outcome for a software request (exported from Freshservice when the process ends)."""

    __tablename__ = "software_reviews"
    __table_args__ = (UniqueConstraint("request_id", "stage"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("software_requests.id", ondelete="CASCADE"), index=True)
    stage: Mapped[str] = mapped_column(String(30))  # REVIEW_STAGES key
    outcome: Mapped[str] = mapped_column(String(30), default="not_recorded")  # REVIEW_OUTCOMES key
    reviewer: Mapped[str | None] = mapped_column(String(200), default=None)
    review_date: Mapped[date | None] = mapped_column(Date, default=None)
    reference: Mapped[str | None] = mapped_column(String(200), default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)

    request: Mapped[SoftwareRequest] = relationship(back_populates="reviews")


class AssetConfirmation(Base):
    """One confirmation that an asset is still held (2.9.0, migration 0012). Append-only.

    ``kind`` is "owner" (the owner, or a member of the owning team, confirmed), "editor" (an editor
    or admin who is not the owner marked it reviewed) or "automatic" (a connector saw it recently and
    the organisation counts that as confirmation; ``tool`` names the connector). People's and
    automatic confirmations are therefore kept apart. ``actor`` keeps the email even after the
    person is deleted.
    """

    __tablename__ = "asset_confirmations"
    __table_args__ = (Index("ix_asset_confirmations_asset_at", "asset_id", "confirmed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(20))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"), index=True, default=None)
    actor: Mapped[str] = mapped_column(String(254))
    tool: Mapped[str | None] = mapped_column(String(20), default=None)

    user: Mapped[User | None] = relationship()


class CheckoutTerms(Base):
    """One version of the organisation's terms and conditions for devices (2.10.0, migration 0013).

    Append-only: saving changed text adds a version, so every acceptance points at the exact text the
    person accepted. The newest row is the text in force.
    """

    __tablename__ = "checkout_terms"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(254))


class AssetCheckout(Base):
    """Who received a device and when it came back (2.10.0, migration 0013): evidence for ISO/IEC
    27002 control 5.11 (return of assets). 3.13.0 (#202 Loaner asset management, migration 0068) reverses the 26 Nov
    2026 decision: a loan may carry an optional expected return date, with a reminder before it and an overdue list
    after it, and the device's condition is recorded on return.

    At most one open (not returned) record per asset (partial unique index). The recipient's email
    and name are copied so the record still reads correctly after the person is renamed or deleted.
    When ``acceptance_required``, the recipient accepts in the app: ``accepted_at``, how they had
    signed in (``accepted_via``: "password" or "entra") and the terms version they accepted.
    """

    __tablename__ = "asset_checkouts"
    __table_args__ = (
        Index("uq_asset_checkouts_open", "asset_id", unique=True, postgresql_where=text("returned_at IS NULL")),
        CheckConstraint("return_condition IS NULL OR return_condition IN ('good', 'damaged', 'missing_parts', 'not_working')",
                        name="ck_asset_checkouts_return_condition"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # RESTRICT (2.12.0, migration 0015): deleting an asset must never delete its check-out evidence.
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    recipient_email: Mapped[str] = mapped_column(String(254))
    recipient_name: Mapped[str] = mapped_column(String(200))
    checked_out_at: Mapped[datetime] = mapped_column(DateTime)
    checked_out_by: Mapped[str] = mapped_column(String(254))
    notes: Mapped[str] = mapped_column(String(1000), default="")
    acceptance_required: Mapped[bool] = mapped_column(Boolean, default=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    accepted_via: Mapped[str | None] = mapped_column(String(20), default=None)
    terms_id: Mapped[int | None] = mapped_column(ForeignKey("checkout_terms.id", ondelete="RESTRICT"), default=None)
    returned_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    returned_by: Mapped[str | None] = mapped_column(String(254), default=None)
    return_notes: Mapped[str] = mapped_column(String(1000), default="")
    expected_return_date: Mapped[date | None] = mapped_column(Date, index=True, default=None)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # the reminder before the date
    overdue_notified_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # the notice after it
    return_condition: Mapped[str | None] = mapped_column(String(20), default=None)  # constants.RETURN_CONDITIONS

    asset: Mapped[Asset] = relationship()
    user: Mapped[User | None] = relationship()
    terms: Mapped[CheckoutTerms | None] = relationship()


class Comment(Base):
    """A comment in a record's Discussion (#267, docs/NOTES-NOTIFY-SPEC.md calls 1 to 10). Exactly one record foreign
    key is set; each cascades, so comments go with their record, and the access hook hides comments on an asset outside
    the reader's tags. ``author_id`` is set NULL when the author is removed ("removed person"). A deleted comment keeps
    its row with an empty body."""

    __tablename__ = "comments"
    __table_args__ = (CheckConstraint("(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + "
                                      "(licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1", name="ck_comments_one_record"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), default=None, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), default=None, index=True)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), default=None,
                                                    index=True)
    licence_product_id: Mapped[int | None] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"),
                                                           default=None, index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), default=None, index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    # The author's company when they wrote it (#1008): on a team, only that company reads it. Empty reads as nobody's.
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), default=None,
                                                   index=True)
    body: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)


class CommentMention(Base):
    """A person mentioned in a comment (#267 call 8). Goes with the comment and with the person."""

    __tablename__ = "comment_mentions"
    __table_args__ = (UniqueConstraint("comment_id", "user_id", name="uq_comment_mentions"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    comment_id: Mapped[int] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


class RecordFollow(Base):
    """A person following a record (#267 call 9)."""

    __tablename__ = "record_follows"
    __table_args__ = (CheckConstraint("(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + "
                                      "(licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1", name="ck_record_follows_one_record"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), default=None, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), default=None, index=True)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), default=None,
                                                    index=True)
    licence_product_id: Mapped[int | None] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"),
                                                           default=None, index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), default=None, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Notification(Base):
    """One notification for one person (#268, docs/NOTES-NOTIFY-SPEC.md calls 11 to 15). It stores the kind, the event,
    the actor and the record's id, never the record's or the comment's text; access is checked again when shown."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    event: Mapped[str] = mapped_column(String(40))
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), default=None, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), default=None, index=True)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), default=None,
                                                    index=True)
    licence_product_id: Mapped[int | None] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"),
                                                           default=None, index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), default=None, index=True)
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id", ondelete="CASCADE"), default=None)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("service_requests.id", ondelete="CASCADE"),
                                                   default=None)
    digest: Mapped[bool] = mapped_column(Boolean, default=False)  # waiting for the daily digest email
    # #429: the version a What's new notification announced (a version number, not a record's text); else empty
    release_version: Mapped[str | None] = mapped_column(String(20), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class NotificationPreference(Base):
    """A person's channel for one kind, overriding the organisation default (#268 call 13)."""

    __tablename__ = "notification_preferences"
    __table_args__ = (UniqueConstraint("user_id", "kind", name="uq_notification_preferences"),
                      CheckConstraint("channel IN ('app', 'email', 'both', 'off', 'digest')",
                                      name="ck_notification_preferences_channel"))

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(30))
    channel: Mapped[str] = mapped_column(String(10))


class ServiceDeskAddress(Base):
    """An address records may be emailed to (#266 call 16). Admins keep the list."""

    __tablename__ = "service_desk_addresses"

    id: Mapped[int] = mapped_column(primary_key=True)
    address: Mapped[str] = mapped_column(String(254), unique=True)
    label: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(254), default="")


class SendTemplate(Base):
    """A custom template for sending records (#266 call 19). Built-in templates live in app/collaboration/services/service_desk.py."""

    __tablename__ = "send_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    subject: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(254), default="")


class ServiceRequest(Base):
    """One send of records to the service desk (#266 call 20). ``ticket_reference`` is typed in afterwards.

    3.7.0 (#489): the request is committed first and its mails are sent by a job. ``kind``, ``body`` and ``base_url``
    are what the job needs to build them; ``nonce`` is the confirm form's one-time token, unique, so a double submit
    or a replayed form finds the request it already made instead of making another."""

    __tablename__ = "service_requests"
    __table_args__ = (UniqueConstraint("nonce", name="uq_service_requests_nonce"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sender_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    sender_email: Mapped[str] = mapped_column(String(254), default="")
    template: Mapped[str] = mapped_column(String(100), default="")
    subject: Mapped[str] = mapped_column(String(200), default="")
    recipients: Mapped[list] = mapped_column(JSONB, default=list)
    per_record: Mapped[bool] = mapped_column(Boolean, default=False)
    ticket_reference: Mapped[str] = mapped_column(String(100), default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    closed_by: Mapped[str] = mapped_column(String(254), default="")
    kind: Mapped[str] = mapped_column(String(30), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    base_url: Mapped[str] = mapped_column(String(300), default="")
    nonce: Mapped[str | None] = mapped_column(String(64), default=None)


class ServiceRequestMail(Base):
    """One email of a service desk request (#489): one per recipient, and per record when sent one per record. The
    job sends the ones not yet ``sent`` in ``position`` order; ``pending`` has not been tried, ``failed`` was tried and
    refused (``error`` says why). A retry sends only those two, so a mail recorded as sent is never sent again."""

    __tablename__ = "service_request_mails"
    __table_args__ = (UniqueConstraint("request_id", "position", name="uq_service_request_mails_position"),
                      CheckConstraint("status IN ('pending', 'sent', 'failed')", name="ck_service_request_mails_status"))

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("service_requests.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(default=0)
    recipient: Mapped[str] = mapped_column(String(254), default="")
    subject: Mapped[str] = mapped_column(String(200), default="")
    record_ids: Mapped[list] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(10), default="pending")
    error: Mapped[str] = mapped_column(String(300), default="")
    attempts: Mapped[int] = mapped_column(default=0)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class ServiceRequestItem(Base):
    """One record in a send (#266 call 20): ``outcome`` is open, confirmed (the next sync no longer lists it) or
    present (still listed after the send)."""

    __tablename__ = "service_request_items"
    __table_args__ = (CheckConstraint("(asset_id IS NOT NULL)::int + (person_id IS NOT NULL)::int + (contract_id IS NOT NULL)::int + "
                                      "(licence_product_id IS NOT NULL)::int + (team_id IS NOT NULL)::int = 1", name="ck_service_request_items_one_record"),
                      CheckConstraint("outcome IN ('open', 'confirmed', 'present')",
                                      name="ck_service_request_items_outcome"))

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("service_requests.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), default=None, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), default=None, index=True)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), default=None,
                                                    index=True)
    licence_product_id: Mapped[int | None] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"),
                                                           default=None, index=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), default=None, index=True)
    outcome: Mapped[str] = mapped_column(String(10), default="open")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class SuggestionDismissal(Base):
    """A suggestion dismissed for everyone (#97, docs/RECS-LABELS-SPEC.md call 3): until its facts change
    (``fingerprint``) or until a date (``until``, a snooze). Exactly one record is set."""

    __tablename__ = "suggestion_dismissals"
    __table_args__ = (CheckConstraint("(asset_id IS NOT NULL)::int + (licence_product_id IS NOT NULL)::int"
                                      " + (subject_key IS NOT NULL)::int = 1",
                                      name="ck_suggestion_dismissals_one_record"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    check_key: Mapped[str] = mapped_column(String(30))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), default=None, index=True)
    licence_product_id: Mapped[int | None] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"),
                                                           default=None, index=True)
    # 3.6.0 (#422): an identity suggestion names its subject instead ("person:<id>", "account:<tenant>:<object id>",
    # "app:<directory app id>"; docs/IDENTITY-SPEC.md call 17).
    subject_key: Mapped[str | None] = mapped_column(String(120), default=None, index=True)
    fingerprint: Mapped[str] = mapped_column(String(200), default="")
    until: Mapped[date | None] = mapped_column(Date, default=None)
    reason: Mapped[str] = mapped_column(String(300), default="")
    dismissed_by: Mapped[str] = mapped_column(String(254), default="")
    dismissed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# 3.12.0 (#522 Phase 3, Slice 3B, migration 0059): the unified suggestion record. Frozen vocabularies here; the
# migration keeps its own copy.
SUGGESTION_TIERS = ("deterministic", "ai_enrichment")
SUGGESTION_SEVERITIES = ("critical", "high", "medium", "low", "info")
SUGGESTION_STATUSES = ("pending", "accepted", "dismissed", "snoozed", "auto_resolved")
SUGGESTION_OPEN_STATUSES = ("pending", "snoozed")


def _suggestion_in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


class Suggestion(Base):
    """One proposal in the governance inbox (3.12.0, #522 Slice 3B): a deterministic risk found by a Tier 1 rule
    (app/collaboration/services/suggestion_rules.py) or, from Slice 3C, an AI enrichment proposal.

    ``fingerprint`` is the stable identity ``<rule_key>:<entity_type>:<entity_id>`` (or ``<rule_key>:subject:<key>``
    for an identity finding about something that is not a registry entity, kept in ``subject_key``). At most one open
    (pending or snoozed) row per company and fingerprint; dismissed, accepted and auto-resolved rows stay as history,
    and a later occurrence opens a new row. ``entity_type`` is an app/platform/services/entity_registry.py key.
    The lifecycle lives in app/collaboration/services/suggestion_inbox.py."""

    __tablename__ = "suggestions"
    __table_args__ = (
        Index("uq_suggestions_company_fingerprint_open", "company_id", "fingerprint", unique=True,
              postgresql_where=text(f"status IN ({_suggestion_in(SUGGESTION_OPEN_STATUSES)})")),
        Index("ix_suggestions_company_status", "company_id", "status"),
        Index("ix_suggestions_entity", "entity_type", "entity_id"),
        CheckConstraint(f"tier IN ({_suggestion_in(SUGGESTION_TIERS)})", name="ck_suggestions_tier"),
        CheckConstraint(f"severity IN ({_suggestion_in(SUGGESTION_SEVERITIES)})", name="ck_suggestions_severity"),
        CheckConstraint(f"status IN ({_suggestion_in(SUGGESTION_STATUSES)})", name="ck_suggestions_status"),
        CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)", name="ck_suggestions_confidence"),
        CheckConstraint("(entity_type IS NOT NULL AND entity_id IS NOT NULL) OR subject_key IS NOT NULL",
                        name="ck_suggestions_target"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True,
                                            server_default=text("first_company_id()"))
    tier: Mapped[str] = mapped_column(String(20), index=True, default="deterministic", server_default="deterministic")
    rule_key: Mapped[str] = mapped_column(String(40), index=True)
    fingerprint: Mapped[str] = mapped_column(String(200))
    case_owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    case_revision: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    investigating: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    severity: Mapped[str] = mapped_column(String(10), index=True, default="medium", server_default="medium")
    entity_type: Mapped[str | None] = mapped_column(String(20), default=None)
    entity_id: Mapped[int | None] = mapped_column(Integer, default=None)
    subject_key: Mapped[str | None] = mapped_column(String(120), default=None)
    title: Mapped[str] = mapped_column(String(300), default="")
    rationale: Mapped[str] = mapped_column(Text, default="")
    evidence_json: Mapped[dict | None] = mapped_column(JSONB, default=None)
    proposed_changes_json: Mapped[dict | None] = mapped_column(JSONB, default=None)
    confidence: Mapped[float | None] = mapped_column(Float, default=1.0)
    status: Mapped[str] = mapped_column(String(15), index=True, default="pending", server_default="pending")
    snoozed_until: Mapped[date | None] = mapped_column(Date, default=None)
    resolved_by: Mapped[str | None] = mapped_column(String(254), default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    dismiss_reason: Mapped[str | None] = mapped_column(String(300), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, server_default=text("now()"))


class CaseEvent(Base):
    """One reviewed change or external update, including failed updates."""
    __tablename__ = "case_events"
    __table_args__ = (UniqueConstraint("suggestion_id", "revision"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    suggestion_id: Mapped[int] = mapped_column(ForeignKey("suggestions.id", ondelete="CASCADE"))
    revision: Mapped[int]
    at: Mapped[datetime] = mapped_column(default=utcnow)
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    owner_id: Mapped[int | None]
    ticket: Mapped[dict | None] = mapped_column(JSONB)


class RelationshipDecision(Base):
    """Append-only revisions per directed pair. Snapshots retain the reviewed support across resets."""
    __tablename__ = "relationship_decisions"
    __table_args__ = (UniqueConstraint("company_id", "client_id", "server_id", "revision"),
                      CheckConstraint("client_id <> server_id", name="ck_decision_direction"),
                      CheckConstraint("revision > 0 AND threshold > 0 AND window_days >= threshold",
                                      name="ck_decision_threshold"))

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    client_id: Mapped[int]
    server_id: Mapped[int]
    revision: Mapped[int]
    actor_id: Mapped[int]
    at: Mapped[datetime] = mapped_column(default=utcnow)
    state: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    evidence_ids: Mapped[list] = mapped_column(JSONB)
    threshold: Mapped[int]
    window_days: Mapped[int]
    reset_id: Mapped[str | None] = mapped_column(Text)
    snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)


class FreshserviceReference(Base):
    """Company and connection scoped asset, mapping, ticket and software request references."""
    __tablename__ = "freshservice_references"
    __table_args__ = (UniqueConstraint("company_id", "integration_id", "kind", "external_id"),
                      UniqueConstraint("company_id", "integration_id", "kind", "local_id"),
                      CheckConstraint("kind IN ('asset','mapping','ticket','request')",
                                      name="ck_freshservice_reference_kind"))

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    integration_id: Mapped[int] = mapped_column(ForeignKey("integrations.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str] = mapped_column(Text)
    local_id: Mapped[int]
    detail: Mapped[dict] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
