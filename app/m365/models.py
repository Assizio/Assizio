"""Microsoft 365 models: licences, directory accounts and apps, SharePoint sites, mailboxes.

Part of the ORM models; ``app.models`` re-exports every name here (issue #415).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from datetime import date, datetime

if TYPE_CHECKING:
    from app.platform.models import User

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import false

from app.db import Base
from app.models.common import utcnow


class LicenceProduct(Base):
    """One Microsoft 365 product (a SKU) of the tenant the People import reads (2.38.0).

    Written by app/m365/services/licences.py from GET /subscribedSkus. A SKU missing from a complete import gets
    ``gone_at`` and is never deleted, so its description and notes survive a short absence.
    """

    __tablename__ = "licence_products"
    __table_args__ = (
        UniqueConstraint("tenant_id", "sku_id", name="uq_licence_products_tenant_sku"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    sku_id: Mapped[str] = mapped_column(String(36))
    sku_part_number: Mapped[str] = mapped_column(String(120), default="")
    product_name: Mapped[str] = mapped_column(String(200), default="")
    applies_to: Mapped[str] = mapped_column(String(20), default="")
    capability_status: Mapped[str] = mapped_column(String(20), default="")
    # #267 (docs/NOTES-NOTIFY-SPEC.md call 3): plain text written in the register, never by an import.
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    holders: Mapped[list[LicenceHolder]] = relationship(back_populates="product", cascade="all, delete-orphan")


class LicenceHolder(Base):
    """One Entra account holding one product's licence (2.38.0, migration 0028): a snapshot from GET /users with
    assignedLicenses, which includes group-based licences. ``user_id`` is the matched register person, or None
    (app/m365/services/licences.py matches by Entra identity, then by email for a person with no identity; guests by
    identity only). Name and address are as Graph gave them."""

    __tablename__ = "licence_holders"
    __table_args__ = (UniqueConstraint("product_id", "entra_object_id", name="uq_licence_holders_product_account"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"), index=True)
    entra_object_id: Mapped[str] = mapped_column(String(36))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(254), default="")
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False)
    account_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    via_group: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    product: Mapped[LicenceProduct] = relationship(back_populates="holders")
    user: Mapped[User | None] = relationship()


class DirectoryAccount(Base):
    """One Entra account from the last directory import (2.45.0, migration 0033; app/m365/services/directory.py): a snapshot.
    ``user_id`` is the register person with the same Entra identity (tenant and object id), never matched by name or
    address (docs/M365-DIRECTORY-SPEC.md, design call 1)."""

    __tablename__ = "directory_accounts"
    __table_args__ = (UniqueConstraint("tenant_id", "entra_object_id", name="uq_directory_accounts_tenant_object"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    entra_object_id: Mapped[str] = mapped_column(String(36))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    email: Mapped[str] = mapped_column(String(254), default="")
    is_guest: Mapped[bool] = mapped_column(Boolean, default=False)
    account_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md calls 2 and 3): creation and last sign-in times. ``sign_in_known`` is True only
    # when the sign-in part was read in full in the import that wrote this row; otherwise the times mean "not known".
    created_in_source: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    last_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    last_non_interactive_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    last_successful_sign_in_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    sign_in_known: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class PersonDirectoryLink(Base):
    """A directory (Entra) account an admin linked to a person by hand (migration 0039, #270; app/register/services/people_links.py),
    for example a separate admin account. Kept across imports (``DirectoryAccount`` rows are snapshots). Information
    only: Microsoft sign-in never reads it (docs/PEOPLE-AREAS-SPEC.md, design call 5)."""

    __tablename__ = "person_directory_links"
    __table_args__ = (UniqueConstraint("tenant_id", "entra_object_id", name="uq_person_directory_links_tenant_object"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    entra_object_id: Mapped[str] = mapped_column(String(36))
    created_by: Mapped[str] = mapped_column(String(254), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DirectoryRoleAssignment(Base):
    """One directory role assignment from the last import (2.45.0): a snapshot. ``principal_object_id`` is the account,
    app or agent holding the role."""

    __tablename__ = "directory_role_assignments"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    principal_object_id: Mapped[str] = mapped_column(String(36), index=True)
    role_definition_id: Mapped[str] = mapped_column(String(64))
    role_name: Mapped[str] = mapped_column(String(200), default="")
    scope: Mapped[str] = mapped_column(String(300), default="")


class DirectoryApp(Base):
    """An enterprise app or AI agent read from Microsoft 365 (2.45.0), matched across imports by object id. Its asset
    is created on the first import; ``gone_at`` is set when Microsoft no longer lists it."""

    __tablename__ = "directory_apps"
    __table_args__ = (
        UniqueConstraint("tenant_id", "object_id", name="uq_directory_apps_tenant_object"),
        CheckConstraint("kind IN ('app', 'agent')", name="ck_directory_apps_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    object_id: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(10))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), unique=True,
                                                 default=None)
    app_id: Mapped[str] = mapped_column(String(36), default="")
    display_name: Mapped[str] = mapped_column(String(300), default="")
    publisher: Mapped[str] = mapped_column(String(200), default="")
    account_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    owner_object_ids: Mapped[list] = mapped_column(JSONB, default=list)
    assigned_users: Mapped[int] = mapped_column(Integer, default=0)
    assigned_groups: Mapped[int] = mapped_column(Integer, default=0)
    assigned_apps: Mapped[int] = mapped_column(Integer, default=0)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md calls 5 and 6): the publisher's tenant (Graph appOwnerOrganizationId) and
    # whether the users assigned to the app (``assignments``) were read in full on the last import.
    owner_tenant_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    assignments_known: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    permissions: Mapped[list[DirectoryAppPermission]] = relationship(
        back_populates="app", cascade="all, delete-orphan", passive_deletes=True)
    assignments: Mapped[list[DirectoryAppAssignment]] = relationship(
        back_populates="app", cascade="all, delete-orphan", passive_deletes=True)


class DirectoryAppAssignment(Base):
    """One user account assigned to an enterprise app (3.6.0, #422, docs/IDENTITY-SPEC.md call 5): users only, from the
    app's appRoleAssignedTo listing; groups are not expanded. Replaced on every import that reads the app."""

    __tablename__ = "directory_app_assignments"
    __table_args__ = (UniqueConstraint("directory_app_id", "principal_object_id",
                                       name="uq_directory_app_assignments_app_principal"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    directory_app_id: Mapped[int] = mapped_column(ForeignKey("directory_apps.id", ondelete="CASCADE"), index=True)
    principal_object_id: Mapped[str] = mapped_column(String(36), index=True)

    app: Mapped[DirectoryApp] = relationship(back_populates="assignments")


class DirectoryAppPermission(Base):
    """One permission an app or agent holds (2.45.0): an application permission (``kind`` application) or a delegated
    one (``kind`` delegated, ``consent`` admin or user with ``user_count``). Stored and shown as text only."""

    __tablename__ = "directory_app_permissions"
    __table_args__ = (
        CheckConstraint("kind IN ('application', 'delegated')", name="ck_directory_app_permissions_kind"),
        CheckConstraint("consent IN ('admin', 'user')", name="ck_directory_app_permissions_consent"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    directory_app_id: Mapped[int] = mapped_column(ForeignKey("directory_apps.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    resource: Mapped[str] = mapped_column(String(200), default="")
    permission: Mapped[str] = mapped_column(String(200), default="")
    consent: Mapped[str] = mapped_column(String(10), default="admin")
    user_count: Mapped[int] = mapped_column(Integer, default=0)

    app: Mapped[DirectoryApp] = relationship(back_populates="permissions")


class SharePointSite(Base):
    """A SharePoint site read from Microsoft 365 (2.46.0, docs/CONNECTORS-FIXES-2.46.0-SPEC.md), matched across imports
    by Graph's site id. Its asset is created on the first import. ``group_id`` is the Microsoft 365 group whose root site
    it is (None for a site with no group); ``owners_known`` is True only when that group's owners were read in full;
    ``gone_at`` is set when Microsoft no longer lists the site."""

    __tablename__ = "sharepoint_sites"
    __table_args__ = (UniqueConstraint("tenant_id", "site_id", name="uq_sharepoint_sites_tenant_site"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    site_id: Mapped[str] = mapped_column(String(300))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), unique=True,
                                                 default=None)
    display_name: Mapped[str] = mapped_column(String(300), default="")
    web_url: Mapped[str] = mapped_column(String(1000), default="")
    group_id: Mapped[str | None] = mapped_column(String(36), default=None)
    group_name: Mapped[str] = mapped_column(String(300), default="")
    owner_object_ids: Mapped[list] = mapped_column(JSONB, default=list)
    owners_known: Mapped[bool] = mapped_column(Boolean, default=False)
    created_in_source: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    modified_in_source: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md calls 7 and 8): True only when the group's members were read in full.
    members_known: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class SharePointSiteMember(Base):
    """One account that is a member of a SharePoint site's Microsoft 365 group (3.6.0, #422, docs/IDENTITY-SPEC.md
    calls 7 and 8). Membership of the group, not a per-site permission: Assizio does not read those."""

    __tablename__ = "sharepoint_site_members"
    __table_args__ = (UniqueConstraint("sharepoint_site_id", "entra_object_id",
                                       name="uq_sharepoint_site_members_site_object"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sharepoint_site_id: Mapped[int] = mapped_column(ForeignKey("sharepoint_sites.id", ondelete="CASCADE"))
    entra_object_id: Mapped[str] = mapped_column(String(36), index=True)


class Mailbox(Base):
    """An Exchange Online mailbox read from Microsoft 365 (#271, docs/MAILBOXES-SPEC.md), matched across imports by its
    tenant and Entra object id. Its asset is created on the first import; ``person_id`` is the register person linked
    to that object id (user mailboxes only). Delegates are lists of names as Exchange gives them, each replaced only
    when its part answered for this mailbox in full (``permissions_read_at``, ``send_on_behalf_read_at``). The row
    points at its asset, so the access hook hides it, delegates included, from anyone who cannot see that asset."""

    __tablename__ = "mailboxes"
    __table_args__ = (UniqueConstraint("tenant_id", "object_id", name="uq_mailboxes_tenant_object"),
                      CheckConstraint("kind IN ('user', 'shared', 'room', 'equipment', 'other')",
                                      name="ck_mailboxes_kind"))

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    object_id: Mapped[str] = mapped_column(String(36))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), unique=True,
                                                 default=None)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    display_name: Mapped[str] = mapped_column(String(300), default="")
    user_principal_name: Mapped[str] = mapped_column(String(320), default="")
    primary_smtp: Mapped[str] = mapped_column(String(320), default="")
    kind: Mapped[str] = mapped_column(String(12), default="other")
    recipient_type: Mapped[str] = mapped_column(String(80), default="")
    created_in_source: Mapped[date | None] = mapped_column(Date, default=None)
    last_activity_on: Mapped[date | None] = mapped_column(Date, default=None)
    item_count: Mapped[int | None] = mapped_column(BigInteger, default=None)
    storage_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    warning_quota_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    send_quota_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    send_receive_quota_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    has_archive: Mapped[bool | None] = mapped_column(Boolean, default=None)
    usage_on: Mapped[date | None] = mapped_column(Date, default=None)  # the usage report's refresh date
    full_access: Mapped[list] = mapped_column(JSONB, default=list)
    send_as: Mapped[list] = mapped_column(JSONB, default=list)
    send_on_behalf: Mapped[list] = mapped_column(JSONB, default=list)
    permissions_read_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    send_on_behalf_read_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    gone_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class ExchangeWorkerJob(Base):
    """One Full Access and Send As read handed to the PowerShell worker (#271, docs/MAILBOXES-SPEC.md calls 15 to 17).
    ``result_key_hash`` is the SHA-256 of the one-time key the worker must send back with the result."""

    __tablename__ = "exchange_worker_jobs"
    __table_args__ = (CheckConstraint("status IN ('queued', 'claimed', 'done', 'failed', 'expired')",
                                      name="ck_exchange_worker_jobs_status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(10), default="queued", index=True)
    result_key_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    requested_by: Mapped[str] = mapped_column(String(254), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    message: Mapped[str] = mapped_column(String(500), default="")
    counts: Mapped[dict] = mapped_column(JSONB, default=dict)
