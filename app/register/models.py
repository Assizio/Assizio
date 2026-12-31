"""Register models: assets, locations, suppliers, contracts, categories, classification, custom fields, tags, teams, saved filters, stock takes, warranty.

Part of the ORM models; ``app.models`` re-exports every name here (issue #415).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, object_session, relationship

from app import constants
from app.db import Base
from app.models.common import utcnow

if TYPE_CHECKING:
    from app.connectors.models import SourceRecord
    from app.platform.models import User


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str | None] = mapped_column(String(80), default=None)  # Office, DC, Cloud region ...
    address: Mapped[str | None] = mapped_column(Text, default=None)


class Supplier(Base):
    __tablename__ = "suppliers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    website: Mapped[str | None] = mapped_column(String(300), default=None)
    contact_name: Mapped[str | None] = mapped_column(String(200), default=None)
    contact_email: Mapped[str | None] = mapped_column(String(254), default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)

    # --- added in 1.1 (revision 0002): due diligence for ISO 27001 A.5.19-5.22 ---
    privacy_url: Mapped[str | None] = mapped_column(String(300), default=None)
    trust_url: Mapped[str | None] = mapped_column(String(300), default=None)  # trust / security centre
    country: Mapped[str | None] = mapped_column(String(100), default=None)  # headquarters
    company_number: Mapped[str | None] = mapped_column(String(40), default=None)
    criticality: Mapped[int | None] = mapped_column(Integer, default=None)  # 1..4, RATING_LABELS
    processes_personal_data: Mapped[bool] = mapped_column(Boolean, default=False)
    dpa_in_place: Mapped[bool] = mapped_column(Boolean, default=False)  # data processing agreement signed
    certifications: Mapped[list | None] = mapped_column(JSONB, default=None)  # e.g. ["ISO 27001", "SOC 2 Type II"]
    review_outcome: Mapped[str | None] = mapped_column(String(30), default=None)  # SUPPLIER_REVIEW_OUTCOMES
    last_review_date: Mapped[date | None] = mapped_column(Date, default=None)
    next_review_date: Mapped[date | None] = mapped_column(Date, index=True, default=None)
    grc_reference: Mapped[str | None] = mapped_column(String(120), default=None)  # record in the GRC tool
    catalogue_key: Mapped[str | None] = mapped_column(String(60), default=None)  # built-in vendor list entry used


class PublisherLink(Base):
    """A reviewed relationship, independent of shared due diligence and contracts."""
    __tablename__ = "publisher_links"
    __table_args__ = (UniqueConstraint("company_id", "publisher", "role", name="uq_publisher_role"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    publisher: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id", ondelete="RESTRICT"), index=True)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))


class PortfolioRevision(Base):
    """One reviewed operation. Keep the reviewed set with the revision, including for standing rules."""
    __tablename__ = "portfolio_revisions"
    __table_args__ = (Index("ix_portfolio_scope", "company_id", "context", "delivery", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    context: Mapped[str] = mapped_column(Text)
    delivery: Mapped[str] = mapped_column(Text)
    profile: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    products: Mapped[list] = mapped_column(JSONB)
    product_labels: Mapped[dict | None] = mapped_column(JSONB, default=None)
    reason: Mapped[str] = mapped_column(Text)
    conditions: Mapped[str | None] = mapped_column(Text)
    owner: Mapped[str | None] = mapped_column(Text)
    review_date: Mapped[date | None] = mapped_column(Date)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))
    mapping_revision: Mapped[int] = mapped_column(Integer)


class Asset(Base):
    __tablename__ = "assets"
    __table_args__ = (
        CheckConstraint("sanitisation_level IS NULL OR sanitisation_level IN ('clear', 'purge', 'destroy')",
                        name="ck_assets_sanitisation_level"),
        Index("ix_assets_category_stage", "category", "lifecycle_stage"),
        Index("ix_assets_company_id_id", "company_id", "id"),
        Index("ix_assets_serial", "serial_number"),
        Index("ix_assets_hostname", "hostname"),
        # Functional match indexes for batched connector & CSV matching (Wave 12, Item 20, migration 0009).
        Index(
            "ix_assets_lower_tag",
            "company_id",
            text("lower(btrim(asset_tag, ' \t\r\n'))"),
            postgresql_where=text("merged_into_asset_id IS NULL"),
        ),
        Index(
            "ix_assets_lower_serial",
            "company_id",
            text("lower(btrim(serial_number, ' \t\r\n'))"),
            postgresql_where=text("serial_number IS NOT NULL AND merged_into_asset_id IS NULL"),
        ),
        Index(
            "ix_assets_lower_entra",
            "company_id",
            text("lower(btrim(entra_device_id, ' \t\r\n'))"),
            postgresql_where=text("entra_device_id IS NOT NULL AND merged_into_asset_id IS NULL"),
        ),
        Index(
            "ix_assets_short_host",
            "company_id",
            text("lower(split_part(btrim(hostname, ' \t\r\n'), '.', 1))"),
            postgresql_where=text("hostname IS NOT NULL AND merged_into_asset_id IS NULL"),
        ),
        # How an asset finds its team (app/register/services/teams.py, confirmations.py): 2.12.0, migration 0015.
        Index("ix_assets_owner_group_key", text("lower(btrim(owner_group))")),
        Index("ix_assets_attributes_gin", "attributes", postgresql_using="gin",
              postgresql_ops={"attributes": "jsonb_path_ops"}),
        Index("ix_assets_custom_attrs_gin", text("(attributes -> 'custom')"), postgresql_using="gin",
              postgresql_where=text("attributes ? 'custom'")),
        Index("ix_assets_tags_gin", "tags", postgresql_using="gin"),
        Index("ix_assets_mac_addresses_gin", "mac_addresses", postgresql_using="gin"),
        Index("ix_assets_ip_addresses_gin", "ip_addresses", postgresql_using="gin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_tag: Mapped[str] = mapped_column(String(40), unique=True, index=True)  # e.g. HW-000123
    name: Mapped[str] = mapped_column(String(300), index=True)
    category: Mapped[str] = mapped_column(String(30), index=True)  # constants.CATEGORIES key
    subtype: Mapped[str | None] = mapped_column(String(100), default=None)
    description: Mapped[str | None] = mapped_column(Text, default=None)

    # --- ownership (ISO 27002 5.9: owner is an individual or a group) ---
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    owner_group: Mapped[str | None] = mapped_column(String(200), default=None)  # used when the owner is a team
    custodian_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    assigned_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    department: Mapped[str | None] = mapped_column(String(200), index=True, default=None)
    # 2.47.0 (migration 0035, design call 5): the company of the connection that created it, or the one a person
    # chose; the first company when nobody chose (the database default, migration 0035).
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))

    # --- classification and criticality (5.12, 5.13) ---
    classification: Mapped[str | None] = mapped_column(String(60), default=None)
    criticality: Mapped[int | None] = mapped_column(Integer, default=None)  # 1..4
    confidentiality: Mapped[int | None] = mapped_column(Integer, default=None)  # 1..4
    integrity: Mapped[int | None] = mapped_column(Integer, default=None)
    availability: Mapped[int | None] = mapped_column(Integer, default=None)
    contains_personal_data: Mapped[bool] = mapped_column(Boolean, default=False)

    # --- lifecycle ---
    lifecycle_stage: Mapped[str] = mapped_column(String(20), default="in_use", index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), index=True, default=None)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), index=True, default=None)
    purchase_date: Mapped[date | None] = mapped_column(Date, default=None)
    purchase_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)  # exact (2.14.0, migration 0017)
    currency: Mapped[str] = mapped_column(String(3), default="GBP")
    purchase_order: Mapped[str | None] = mapped_column(String(100), default=None)
    deployed_date: Mapped[date | None] = mapped_column(Date, default=None)
    warranty_start: Mapped[date | None] = mapped_column(Date, default=None)
    warranty_end: Mapped[date | None] = mapped_column(Date, index=True, default=None)
    support_end: Mapped[date | None] = mapped_column(Date, index=True, default=None)  # vendor support / maintenance end
    end_of_life: Mapped[date | None] = mapped_column(Date, index=True, default=None)  # vendor EOL / planned refresh
    next_review: Mapped[date | None] = mapped_column(Date, index=True, default=None)  # owner attestation due
    last_reviewed: Mapped[date | None] = mapped_column(Date, default=None)
    # Owner confirmation (2.9.0, migration 0012): months between confirmations for this asset,
    # overriding its category's and the organisation's (app/collaboration/services/confirmations.py). None: inherit.
    confirm_every_months: Mapped[int | None] = mapped_column(Integer, default=None)
    disposal_date: Mapped[date | None] = mapped_column(Date, default=None)
    disposal_method: Mapped[str | None] = mapped_column(String(40), default=None)
    # Before 3.13.0 the only disposal evidence; migration 0068 copied every value into a DisposalEvidence item. Kept
    # read-only for old records: new evidence is a DisposalEvidence item (#204).
    disposal_evidence: Mapped[str | None] = mapped_column(String(500), default=None)  # certificate ref / ticket
    # 3.13.0 (#204 Disposal and decommissioning workflow, migration 0068): who did it, how far the media was sanitised
    # (constants.SANITISATION_LEVELS), where it went and who carried and recycled it; a batch when disposed together.
    disposal_performed_by: Mapped[str | None] = mapped_column(String(200), default=None)
    sanitisation_level: Mapped[str | None] = mapped_column(String(10), default=None)
    disposal_destination: Mapped[str | None] = mapped_column(String(200), default=None)
    disposal_carrier: Mapped[str | None] = mapped_column(String(200), default=None)
    disposal_recycler: Mapped[str | None] = mapped_column(String(200), default=None)
    disposal_batch_id: Mapped[int | None] = mapped_column(
        ForeignKey("disposal_batches.id", ondelete="SET NULL", name="fk_assets_disposal_batch_id"), index=True,
        default=None)
    # 3.13.0 (#201, migration 0068): when the asset entered its current stage (time in stage). Set with every
    # AssetStageChange; migration 0068 filled it from the audit log, or the asset's creation when the log had none.
    stage_changed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    # --- identifiers used for matching discovered records ---
    serial_number: Mapped[str | None] = mapped_column(String(120), default=None)
    hostname: Mapped[str | None] = mapped_column(String(255), default=None)
    entra_device_id: Mapped[str | None] = mapped_column(String(64), index=True, default=None)
    mac_addresses: Mapped[list | None] = mapped_column(JSONB, default=None)
    ip_addresses: Mapped[list | None] = mapped_column(JSONB, default=None)
    manufacturer: Mapped[str | None] = mapped_column(String(200), default=None)
    model: Mapped[str | None] = mapped_column(String(200), default=None)
    os_name: Mapped[str | None] = mapped_column(String(200), default=None)
    os_version: Mapped[str | None] = mapped_column(String(100), default=None)

    attributes: Mapped[dict | None] = mapped_column(JSONB, default=None)  # category-specific extras
    tags: Mapped[list | None] = mapped_column(JSONB, default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)

    # --- provenance ---
    source: Mapped[str] = mapped_column(String(20), default="manual")  # constants.SOURCES
    discovered: Mapped[bool] = mapped_column(Boolean, default=False)  # created by a connector, not yet triaged
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # newest across all sources
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # #95 (migration 0043): set when someone marks the asset missing after a stock-take; cleared when next seen.
    missing_since: Mapped[date | None] = mapped_column(Date, default=None)
    missing_stock_take_id: Mapped[int | None] = mapped_column(
        ForeignKey("stock_takes.id", ondelete="SET NULL", name="fk_assets_missing_stock_take_id"), default=None)

    # 3.13.0 (#537, migration 0065): set on an asset merged into another (app/register/services/asset_merge.py). It is kept
    # retired so its tag, links and history still resolve; its page and /a/<tag> go to the asset that took its place.
    merged_into_asset_id: Mapped[int | None] = mapped_column(
        ForeignKey("assets.id", ondelete="SET NULL", name="fk_assets_merged_into_asset_id"), index=True, default=None)

    owner: Mapped[User | None] = relationship(foreign_keys=[owner_id])
    custodian: Mapped[User | None] = relationship(foreign_keys=[custodian_id])
    assigned_user: Mapped[User | None] = relationship(foreign_keys=[assigned_user_id])
    location: Mapped[Location | None] = relationship()
    supplier: Mapped[Supplier | None] = relationship()
    source_records: Mapped[list[SourceRecord]] = relationship(back_populates="asset", cascade="all, delete-orphan")
    contract_links: Mapped[list[ContractAsset]] = relationship(back_populates="asset", cascade="all, delete-orphan")


class AssetLink(Base):
    """Directed relationship between two assets (ISO 27002 5.9 d: components are listed and linked)."""

    __tablename__ = "asset_links"
    __table_args__ = (UniqueConstraint("from_asset_id", "to_asset_id", "relation"),
                      # 3.12.0 (#141, migration 0062): the database refuses a link from an asset to itself too.
                      CheckConstraint("from_asset_id <> to_asset_id", name="ck_asset_links_not_self"))

    id: Mapped[int] = mapped_column(primary_key=True)
    from_asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    to_asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    relation: Mapped[str] = mapped_column(String(30))  # constants.LINK_RELATIONS key
    # 2.42.0 (migration 0030): the connector kind that made this link and keeps it in step on every sync, or None for a
    # link a person added. A sync adds and removes only its own links (app/connectors/services/connector_links.py).
    made_by: Mapped[str | None] = mapped_column(String(20), index=True, default=None)

    from_asset: Mapped[Asset] = relationship(foreign_keys=[from_asset_id])
    to_asset: Mapped[Asset] = relationship(foreign_keys=[to_asset_id])


def _sql_in(values) -> str:
    return ", ".join(f"'{v}'" for v in values)


class EntityLink(Base):
    """One directed edge of the relationship graph between any two of the entity types (3.11.0, #521 Slice 2A,
    migration 0058; docs in app/connectors/services/connector_links.py).

    ``source_type``/``target_type`` are ``constants.ENTITY_TYPES`` keys resolved through
    app/platform/services/entity_registry.py, so the ids carry no foreign key; a database trigger removes a record's
    edges when the record is deleted. ``origin`` is ``"manual"`` (a person) or ``"connector:<kind>"`` (a sync, which
    only ever touches its own origin within its own company). An edge a sync no longer reports turns ``stale`` after
    ``stale_after_misses`` runs (``miss_count``) and back to ``active`` when it is seen again."""

    __tablename__ = "entity_links"
    __table_args__ = (
        UniqueConstraint("company_id", "source_type", "source_id", "target_type", "target_id", "relationship_type",
                         "origin", name="uq_entity_links_edge"),
        Index("ix_entity_links_company_source_status", "company_id", "source_type", "source_id", "status"),
        Index("ix_entity_links_company_target_status", "company_id", "target_type", "target_id", "status"),
        Index("ix_entity_links_company_status_id", "company_id", "status", "id"),
        Index("ix_entity_links_observed", "company_id",
              postgresql_where=text("status = 'active' AND origin LIKE 'observed:%'")),
        Index("ix_entity_links_metadata_gin", "metadata_json", postgresql_using="gin",
              postgresql_ops={"metadata_json": "jsonb_path_ops"}),
        CheckConstraint(f"source_type IN ({_sql_in(constants.ENTITY_LINK_TYPES)})", name="ck_entity_links_source_type"),
        CheckConstraint(f"target_type IN ({_sql_in(constants.ENTITY_LINK_TYPES)})", name="ck_entity_links_target_type"),
        CheckConstraint(f"relationship_type IN ({_sql_in(constants.EDGE_RELATIONSHIPS)})",
                        name="ck_entity_links_relationship_type"),
        CheckConstraint(f"status IN ({_sql_in(constants.EDGE_STATUSES)})", name="ck_entity_links_status"),
        # 3.13.0 (#185, migration 0069): "observed:<source>" for an edge a person accepted from an observed connection.
        CheckConstraint("origin = 'manual' OR origin ~ '^(connector|observed):[a-z0-9_]+$'", name="ck_entity_links_origin"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_entity_links_confidence"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    source_type: Mapped[str] = mapped_column(String(20))
    source_id: Mapped[int] = mapped_column(Integer, index=True)
    target_type: Mapped[str] = mapped_column(String(20))
    target_id: Mapped[int] = mapped_column(Integer, index=True)
    relationship_type: Mapped[str] = mapped_column(String(30))
    origin: Mapped[str] = mapped_column(String(60), index=True, default="manual", server_default="manual")
    confidence: Mapped[float] = mapped_column(Float, default=1.0, server_default=text("1.0"))
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, default=None)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow,
                                                    server_default=text("timezone('utc', now())"))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow,
                                                   server_default=text("timezone('utc', now())"))
    status: Mapped[str] = mapped_column(String(10), default="active", server_default="active")
    miss_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class Contract(Base):
    """Anything that renews or expires: licences, subscriptions, support, domains, certificates.

    3.10.0 (#520 Slice 1B, migration 0056): a contract is either written here (``source_system`` "manual") or a thin
    mirror of a record in a specialist tool (Freshservice), synced read-only. On a synced contract the fields the tool
    owns (app/register/services/contracts.py SOURCE_FIELDS) change only in a sync; the supplier, owner, quantity, notes
    and asset links stay the register's own governance and remain editable. A synced contract is never deleted: when it
    leaves the tool it is marked ``stale``."""

    __tablename__ = "contracts"
    __table_args__ = (
        # One synced record per company, tool and key; manual contracts carry no key and never collide.
        Index("uq_contracts_company_source_external", "company_id", "source_system", "external_id", unique=True,
              postgresql_where=text("external_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # constants.CONTRACT_KINDS key
    reference: Mapped[str | None] = mapped_column(String(120), default=None)  # contract / subscription number
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), index=True, default=None)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    start_date: Mapped[date | None] = mapped_column(Date, default=None)
    end_date: Mapped[date | None] = mapped_column(Date, index=True, default=None)
    notice_days: Mapped[int | None] = mapped_column(Integer, default=None)  # days before end_date to give notice
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False)
    annual_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)  # exact (2.14.0)
    currency: Mapped[str] = mapped_column(String(3), default="GBP")
    quantity: Mapped[int | None] = mapped_column(Integer, default=None)  # seats / units entitled
    status: Mapped[str] = mapped_column(String(20), default="upcoming")  # constants.RENEWAL_STATUSES key
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # --- 3.10.0 (#520 Slice 1B, migration 0056): tenancy and the thin mirror ---
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    # active_history: setting it loads the old value first, so the read-only hook below always knows whether the
    # contract was synced, even on an expired instance.
    source_system: Mapped[str] = mapped_column(String(30), index=True, default="manual", server_default="manual",
                                               active_history=True)
    external_id: Mapped[str | None] = mapped_column(String(100), index=True, default=None)  # the tool's own key
    external_url: Mapped[str | None] = mapped_column(String(500), default=None)  # the record in the tool
    external_vendor_id: Mapped[str | None] = mapped_column(String(100), default=None)  # the tool's vendor key
    raw_vendor_name: Mapped[str | None] = mapped_column(String(200), default=None)  # as the tool names the vendor
    sync_status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")  # SYNC_STATUSES
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    supplier: Mapped[Supplier | None] = relationship()
    owner: Mapped[User | None] = relationship()
    asset_links: Mapped[list[ContractAsset]] = relationship(back_populates="contract", cascade="all, delete-orphan")

    @property
    def is_synced(self) -> bool:
        """Mirrored from a specialist tool, so its source fields are read-only here."""
        return bool(self.source_system) and self.source_system != "manual"

    @property
    def is_stale(self) -> bool:
        return self.is_synced and self.sync_status == "stale"

    @property
    def safe_external_url(self) -> str | None:
        from urllib.parse import urlparse

        raw = self.external_url
        if not isinstance(raw, str) or len(raw) > 500:
            return None
        parsed = urlparse(raw)
        return raw if parsed.scheme == "https" and parsed.hostname else None

    @property
    def vendor_unmatched(self) -> bool:
        """The tool named a vendor that matched no supplier: a governance owner links it by hand."""
        return self.is_synced and self.supplier_id is None and bool(self.raw_vendor_name)


def _guard_synced_contract(target: Contract, delete: bool) -> None:
    """Refuse a change to a source field, or a delete, of a synced contract outside a sync (#520 Slice 1B). The rule
    lives in app/register/services/contracts.py; this hook makes every write path keep it."""
    from app.register.services import contracts as rules  # imported here: the service imports these models

    state = inspect(target)
    history = state.attrs.source_system.history
    original = history.deleted[0] if history.deleted else target.source_system
    if (original or "manual") == "manual" or rules.in_sync(object_session(target)):
        return
    if delete:
        raise rules.ReadOnlySyncedRecordError(target, delete=True)
    changed = tuple(field for field in rules.GUARDED_FIELDS
                    if state.attrs[field].history.has_changes()
                    and state.attrs[field].history.deleted != state.attrs[field].history.added)
    if changed:
        raise rules.ReadOnlySyncedRecordError(target, changed)


@event.listens_for(Contract, "before_update")
def _contract_before_update(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    _guard_synced_contract(target, delete=False)


@event.listens_for(Contract, "before_delete")
def _contract_before_delete(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    _guard_synced_contract(target, delete=True)


class ContractAsset(Base):
    __tablename__ = "contract_assets"
    __table_args__ = (UniqueConstraint("contract_id", "asset_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)

    contract: Mapped[Contract] = relationship(back_populates="asset_links")
    asset: Mapped[Asset] = relationship(back_populates="contract_links")


class BusinessApplication(Base):
    """A business application or SaaS service the organisation runs (3.10.0, #520 Slice 1C, migration 0057).

    The core ISO 27001 register of applications, kept apart from the software a connector finds installed on devices
    (software assets and app/connectors/models.py DeviceSoftwarePosture). Written here only: its owner, supplier,
    ratings, personal data and links to contracts and infrastructure assets are the register's own governance.
    ``company_id`` keeps it in one company; its contract and asset links stay within that company
    (app/register/services/business_apps.py). ``name_key`` is lower(trim(name)), unique per company."""

    __tablename__ = "business_applications"
    __table_args__ = (
        UniqueConstraint("company_id", "name_key", name="uq_business_applications_company_name"),
        Index("uq_business_applications_company_entra", "company_id", "entra_app_id", unique=True,
              postgresql_where=text("entra_app_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")  # APP_STATUSES
    hosting_type: Mapped[str | None] = mapped_column(String(20), default=None)  # APP_HOSTING_TYPES
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    owner_team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"), index=True,
                                                      default=None)
    # 1..4, RATING_LABELS, as on assets and suppliers (ISO 27002 5.12, 5.13)
    criticality: Mapped[int | None] = mapped_column(Integer, default=None)
    confidentiality: Mapped[int | None] = mapped_column(Integer, default=None)
    integrity: Mapped[int | None] = mapped_column(Integer, default=None)
    availability: Mapped[int | None] = mapped_column(Integer, default=None)
    processes_pii: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    data_classification: Mapped[str | None] = mapped_column(String(60), default=None)  # a ClassificationLevel name
    entra_app_id: Mapped[str | None] = mapped_column(String(64), default=None)  # Entra enterprise app (SSO)
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), index=True,
                                                    default=None)
    last_owner_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    owner: Mapped[User | None] = relationship()
    owner_team: Mapped[Team | None] = relationship()
    supplier: Mapped[Supplier | None] = relationship()
    contract_links: Mapped[list[BusinessApplicationContract]] = relationship(
        back_populates="application", cascade="all, delete-orphan", passive_deletes=True)
    asset_links: Mapped[list[BusinessApplicationAsset]] = relationship(
        back_populates="application", cascade="all, delete-orphan", passive_deletes=True)

    @property
    def is_unowned(self) -> bool:
        return self.owner_id is None and self.owner_team_id is None

    @property
    def is_unclassified(self) -> bool:
        return not self.data_classification

    @property
    def pii_supplier_without_dpa(self) -> bool:
        """It processes personal data through a supplier that has no data processing agreement on record."""
        return bool(self.processes_pii) and self.supplier is not None and not self.supplier.dpa_in_place


@event.listens_for(BusinessApplication, "before_insert")
@event.listens_for(BusinessApplication, "before_update")
def _business_application_name_key(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    target.name = (target.name or "").strip()[:200]
    target.name_key = target.name.lower()


class SoftwareApplicationLink(Base):
    """Reviewed relationship. A publisher is never inferred from a purchase."""
    __tablename__ = "software_application_links"
    __table_args__ = (UniqueConstraint("company_id", "product", "application_id", name="uq_software_app_link"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    product: Mapped[str] = mapped_column(Text)
    application_id: Mapped[int] = mapped_column(ForeignKey("business_applications.id", ondelete="CASCADE"), index=True)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))


class BusinessApplicationContract(Base):
    """A contract a business application runs under (3.10.0, #520 Slice 1C)."""

    __tablename__ = "business_application_contracts"
    __table_args__ = (UniqueConstraint("application_id", "contract_id", name="uq_business_application_contracts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("business_applications.id", ondelete="CASCADE"),
                                                index=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contracts.id", ondelete="CASCADE"), index=True)

    application: Mapped[BusinessApplication] = relationship(back_populates="contract_links")
    contract: Mapped[Contract] = relationship()


class BusinessApplicationAsset(Base):
    """An infrastructure asset a business application runs on or depends on (3.10.0, #520 Slice 1C)."""

    __tablename__ = "business_application_assets"
    __table_args__ = (UniqueConstraint("application_id", "asset_id", name="uq_business_application_assets"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("business_applications.id", ondelete="CASCADE"),
                                                index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)

    application: Mapped[BusinessApplication] = relationship(back_populates="asset_links")
    asset: Mapped[Asset] = relationship()


class TagCounter(Base):
    """Last asset tag number issued per prefix (1.1.1, revision 0003).

    next_asset_tag() writes this row before reading the highest existing tag. The write takes a
    row lock for the rest of the caller's transaction, so two requests (or a request and a
    connector sync) cannot both read the same maximum and issue the same tag: the second waits
    until the first commits or rolls back.
    """

    __tablename__ = "tag_counters"

    prefix: Mapped[str] = mapped_column(String(10), primary_key=True)
    last: Mapped[int] = mapped_column(Integer, default=0)


class ClassificationLevel(Base):
    """An information classification level (ISO 27002 5.12), managed by admins (1.3.0).

    Assets store the level's name in Asset.classification, so a rename updates those rows
    (app/register/services/classification.py does it in one audited transaction). rank orders the list,
    least sensitive first. An inactive level stays on the assets that carry it but is not
    offered for new choices.
    """

    __tablename__ = "classification_levels"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    rank: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(String(500), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class Category(Base):
    """An asset category (1.4.0). Built-ins are seeded by migration 0006 from what
    constants.CATEGORIES defined; admins can relabel, re-prefix, change the subtype
    suggestions of, and hide them, and can add custom categories.

    Asset.category holds the key, which never changes. Read categories through
    app/register/services/categories.py (a per-session registry), never by querying this table directly.
    """

    __tablename__ = "categories"

    key: Mapped[str] = mapped_column(String(30), primary_key=True)
    label: Mapped[str] = mapped_column(String(100))
    tag_prefix: Mapped[str] = mapped_column(String(10), unique=True)
    subtypes: Mapped[list] = mapped_column(JSONB, default=list)
    hidden_fields: Mapped[list] = mapped_column(JSONB, default=list)
    field_labels: Mapped[dict] = mapped_column(JSONB, default=dict)
    detail_fields: Mapped[list] = mapped_column(JSONB, default=list)
    built_in: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    rank: Mapped[int] = mapped_column(Integer, default=0)
    # Migration 0039 (app/register/services/areas.py): the asset area an admin chose for a custom category; None keeps the
    # built-in area, or Other for a custom category.
    area: Mapped[str | None] = mapped_column(String(20), default=None)
    # Owner confirmation (2.9.0, migration 0012): months between confirmations for assets in this
    # category, unless an asset sets its own. None: the organisation's default.
    confirm_every_months: Mapped[int | None] = mapped_column(Integer, default=None)
    # 2.40.0 (migration 0029): the icon on the asset list, a key from services/category_icons.ICONS.
    icon: Mapped[str] = mapped_column(String(30), default="tag", server_default="tag")


class CustomField(Base):
    """An admin-defined asset field (1.5.0). Values live in Asset.attributes["custom"][key].

    key and type never change (stored values depend on both). categories empty means every
    category. Read definitions through app/register/services/custom_fields.py (cached per session).
    """

    __tablename__ = "custom_fields"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(20))
    categories: Mapped[list] = mapped_column(JSONB, default=list)
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    help_text: Mapped[str] = mapped_column(String(300), default="")
    choices: Mapped[list] = mapped_column(JSONB, default=list)
    rank: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class Team(Base):
    """A team that can own assets (2.9.0, migration 0012).

    An asset belongs to a team when its ``owner_group`` text equals the team's name, ignoring case
    and surrounding spaces (``name_key``), so the owner_group column, its CSV column and its API
    field keep working unchanged. Renaming a team renames ``owner_group`` on its assets
    (app/register/services/teams.py). Members of a team may confirm its assets.
    """

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200), unique=True)  # lower(trim(name))
    # "manual" (added by hand), "csv" (imported from a file), "entra" (an Entra department),
    # "existing" (created by migration 0012 from an owner_group already in use).
    source: Mapped[str] = mapped_column(String(20), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # #267 (docs/NOTES-NOTIFY-SPEC.md call 3): plain text written in the register, never by an import.
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    # The company that wrote the two above (#1008): only it reads or changes them. Empty with words in them reads as
    # nobody's.
    notes_company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), default=None,
                                                         index=True)

    members: Mapped[list[TeamMember]] = relationship(back_populates="team", cascade="all, delete-orphan",
                                                     passive_deletes=True)


class TeamMember(Base):
    """One person in one team (2.9.0). ``source`` says how they got there: Entra imports replace
    only the members they added."""

    __tablename__ = "team_members"
    __table_args__ = (UniqueConstraint("team_id", "user_id", name="uq_team_members_team_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")  # manual, csv or entra
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    team: Mapped[Team] = relationship(back_populates="members")
    user: Mapped[User] = relationship()


class ListView(Base):
    """Named views and the personal column order (an empty name) for a single list."""

    __tablename__ = "list_views"
    __table_args__ = (
        UniqueConstraint("company_id", "user_id", "list_key", "name_key", name="uq_list_views_name"),
        Index("uq_list_views_default", "company_id", "user_id", "list_key", unique=True,
              postgresql_where=text("is_default")),
        Index("ix_list_views_team", "company_id", "team_id", "list_key"),
        CheckConstraint("name_key <> '' OR (team_id IS NULL AND NOT is_default)", name="ck_list_views_private_order"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    list_key: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100))
    query: Mapped[str] = mapped_column(Text)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SavedFilter(Base):
    """A filtered view of the asset list one person saved under a name (2.22.0, migration 0023;
    app/register/services/saved_filters.py). ``query`` is a query string in the shared filter rules
    (app/register/services/asset_filters.py) plus the list's sort and direction, stored in canonical order."""

    __tablename__ = "saved_filters"
    __table_args__ = (
        UniqueConstraint("user_id", "name_key", name="uq_saved_filters_user_name"),
        # 2.43.0 (migration 0031): a shared filter has no owner and a fixed key; an owned one has no key.
        CheckConstraint("(user_id IS NULL) = (shared_key IS NOT NULL)", name="ck_saved_filters_owner_or_shared"),
        Index("uq_saved_filters_shared_key", "shared_key", unique=True),
        Index("uq_saved_filters_shared_name", "name_key", unique=True, postgresql_where=text("user_id IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # None for a shared filter (2.43.0), which everyone sees and only admins rename (app/register/services/saved_filters.py).
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None)
    shared_key: Mapped[str | None] = mapped_column(String(60), default=None)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100))  # lower(trim(name)), one name per person
    query: Mapped[str] = mapped_column(String(1000), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Tag(Base):
    """A tag in the admin-managed list (2.44.0, migration 0032; app/register/services/tags.py). ``name_key`` is the name in
    lower case with spaces collapsed, so one tag cannot be added twice in different spellings."""

    __tablename__ = "tags"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TagRule(Base):
    """A rule that adds its tag to every asset its filter matches (2.44.0). ``query`` holds the 2.39.0 builder's
    filter parameters, as a saved filter does; app/register/services/tags.py evaluates it with no person's limit."""

    __tablename__ = "tag_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id", ondelete="RESTRICT"), index=True)
    query: Mapped[str] = mapped_column(String(1000), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    tag: Mapped[Tag] = relationship()


class AssetTag(Base):
    """One tag on one asset, by hand (``rule_id`` empty) or by a rule (2.44.0). The same tag can be on an asset by
    hand and by a rule at once; each source has at most one row."""

    __tablename__ = "asset_tags"
    __table_args__ = (
        Index("uq_asset_tags_hand", "asset_id", "tag_id", unique=True, postgresql_where=text("rule_id IS NULL")),
        Index("uq_asset_tags_rule", "asset_id", "tag_id", "rule_id", unique=True,
              postgresql_where=text("rule_id IS NOT NULL")),
        Index("ix_asset_tags_tag_asset", "tag_id", "asset_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id", ondelete="CASCADE"), index=True)
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("tag_rules.id", ondelete="CASCADE"), index=True,
                                                default=None)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    tag: Mapped[Tag] = relationship()


class AccessLimit(Base):
    """A limit: the person, or every member of the team, sees only assets carrying one of their limit tags
    (2.44.0; app/platform/services/access.py). Exactly one of ``user_id`` and ``team_id`` is set."""

    __tablename__ = "access_limits"
    __table_args__ = (
        CheckConstraint("(user_id IS NULL) <> (team_id IS NULL)", name="ck_access_limits_person_or_team"),
        Index("uq_access_limits_user_tag", "user_id", "tag_id", unique=True, postgresql_where=text("user_id IS NOT NULL")),
        Index("uq_access_limits_team_tag", "team_id", "tag_id", unique=True, postgresql_where=text("team_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"), index=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    tag: Mapped[Tag] = relationship()


class StockTake(Base):
    """A stock-take (#95 calls 13 to 16): open, paused or finished; never deleted. ``location_name`` keeps the
    place's name as it was, for the evidence, if the location is later removed. ``company_id`` (#1008) is the company
    of the person who started it; empty only where the upgrade could not tell, and then nobody sees it in a register
    with several companies."""

    __tablename__ = "stock_takes"
    __table_args__ = (CheckConstraint("status IN ('open', 'paused', 'finished')", name="ck_stock_takes_status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), default=None,
                                                   index=True)
    location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), default=None,
                                                    index=True)
    location_name: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(10), default="open")
    started_by: Mapped[str] = mapped_column(String(254), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_by: Mapped[str] = mapped_column(String(254), default="")
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # #495: when the outcome of every asset was written to stock_take_results (the moment of finishing), and True when
    # that happened at an upgrade for a stock-take finished earlier, from the register as it was then.
    snapshot_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    snapshot_from_upgrade: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    location: Mapped[Location | None] = relationship()


class StockTakeItem(Base):
    """One asset seen in a stock-take: by whom, when and how (scan or typed). The tag is kept for the evidence."""

    __tablename__ = "stock_take_items"
    __table_args__ = (UniqueConstraint("stock_take_id", "asset_id", name="uq_stock_take_items_asset"),
                      CheckConstraint("how IN ('scan', 'typed')", name="ck_stock_take_items_how"))

    id: Mapped[int] = mapped_column(primary_key=True)
    stock_take_id: Mapped[int] = mapped_column(ForeignKey("stock_takes.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), default=None, index=True)
    asset_tag: Mapped[str] = mapped_column(String(40), default="")
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    seen_by: Mapped[str] = mapped_column(String(254), default="")
    how: Mapped[str] = mapped_column(String(8), default="typed")


class StockTakeResult(Base):
    """One asset's outcome in a finished stock-take, written when it is finished (#495), with the asset and location
    labels as they were, so the finished page and CSV no longer depend on rows that change or vanish. ``outcome`` is
    found, wrong_place, missing, or removed (seen, then the asset was deleted before the snapshot was taken)."""

    __tablename__ = "stock_take_results"
    __table_args__ = (UniqueConstraint("stock_take_id", "asset_id", name="uq_stock_take_results_asset"),
                      CheckConstraint("outcome IN ('found', 'wrong_place', 'missing', 'removed')",
                                      name="ck_stock_take_results_outcome"))

    id: Mapped[int] = mapped_column(primary_key=True)
    stock_take_id: Mapped[int] = mapped_column(ForeignKey("stock_takes.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="SET NULL"), default=None, index=True)
    outcome: Mapped[str] = mapped_column(String(12))
    asset_tag: Mapped[str] = mapped_column(String(40), default="")
    asset_name: Mapped[str] = mapped_column(String(300), default="")
    location_name: Mapped[str] = mapped_column(String(200), default="")  # where the asset was recorded, as it was named
    seen_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    seen_by: Mapped[str] = mapped_column(String(254), default="")
    how: Mapped[str] = mapped_column(String(8), default="")


# --- 3.13.0 (#201 End-to-end lifecycle workflows, migration 0068) -----------------------------------------------------


class AssetStageChange(Base):
    """One change of an asset's lifecycle stage, with the optional reason a person gave (#201). Written for every
    change, by a person or a sync (app/register/services/lifecycle.py); migration 0068 seeded it from the audit log.
    Time in stage and stage reports read it."""

    __tablename__ = "asset_stage_changes"
    __table_args__ = (Index("ix_asset_stage_changes_asset_at", "asset_id", "changed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    from_stage: Mapped[str | None] = mapped_column(String(20), default=None)  # None: the asset was created
    to_stage: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str] = mapped_column(String(300), default="", server_default="")
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    changed_by: Mapped[str] = mapped_column(String(254), default="")  # email, or "connector:<kind>"

    asset: Mapped[Asset] = relationship()


class DisposalBatch(Base):
    """Assets disposed of together, under one collection, certificate and set of disposal details (#204). Open while
    assets are added; closing it disposes every asset in it at once. Evidence on the batch counts for each asset."""

    __tablename__ = "disposal_batches"
    __table_args__ = (CheckConstraint("status IN ('open', 'closed')", name="ck_disposal_batches_status"),
                      CheckConstraint("sanitisation_level IS NULL OR sanitisation_level IN ('clear', 'purge', 'destroy')",
                                      name="ck_disposal_batches_sanitisation_level"))

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    reference: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    disposal_date: Mapped[date | None] = mapped_column(Date, default=None)
    disposal_method: Mapped[str | None] = mapped_column(String(40), default=None)  # constants.DISPOSAL_METHODS
    sanitisation_level: Mapped[str | None] = mapped_column(String(10), default=None)
    performed_by: Mapped[str | None] = mapped_column(String(200), default=None)
    destination: Mapped[str | None] = mapped_column(String(200), default=None)
    carrier: Mapped[str | None] = mapped_column(String(200), default=None)
    recycler: Mapped[str | None] = mapped_column(String(200), default=None)
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_by: Mapped[str] = mapped_column(String(254), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_by: Mapped[str | None] = mapped_column(String(254), default=None)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class DisposalEvidence(Base):
    """One piece of disposal evidence (#204): a reference to a document held elsewhere (a certificate number, a waste
    transfer note, a link to the recycler's portal). The register keeps no files. Exactly one of the asset and the
    batch is set; a batch's evidence counts for every asset in it."""

    __tablename__ = "disposal_evidence_items"
    __table_args__ = (
        CheckConstraint("(asset_id IS NOT NULL)::int + (batch_id IS NOT NULL)::int = 1",
                        name="ck_disposal_evidence_items_one_owner"),
        CheckConstraint(f"kind IN ({_sql_in(constants.DISPOSAL_EVIDENCE_KINDS)})", name="ck_disposal_evidence_items_kind"),
        CheckConstraint("url IS NULL OR url LIKE 'https://%'", name="ck_disposal_evidence_items_url"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True, default=None)
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("disposal_batches.id", ondelete="CASCADE"), index=True,
                                                 default=None)
    kind: Mapped[str] = mapped_column(String(30))
    reference: Mapped[str] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(500), default=None)  # https only
    added_by: Mapped[str] = mapped_column(String(254), default="")
    added_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AssetRepair(Base):
    """One repair of an asset (#205): the fault, who repaired it, the vendor and RMA reference, when it went and came
    back, the cost and warranty claim, the outcome, and what was done to its data before it left. At most one open
    (not closed) repair per asset; closing needs an outcome."""

    __tablename__ = "asset_repairs"
    __table_args__ = (
        Index("uq_asset_repairs_open", "asset_id", unique=True, postgresql_where=text("closed_at IS NULL")),
        CheckConstraint(f"outcome IS NULL OR outcome IN ({_sql_in(constants.REPAIR_OUTCOMES)})",
                        name="ck_asset_repairs_outcome"),
        CheckConstraint(f"data_check IS NULL OR data_check IN ({_sql_in(constants.REPAIR_DATA_CHECKS)})",
                        name="ck_asset_repairs_data_check"),
        CheckConstraint("(closed_at IS NULL) = (outcome IS NULL)", name="ck_asset_repairs_closed_outcome"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # RESTRICT: deleting an asset must never delete its repair history.
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="RESTRICT"), index=True)
    fault: Mapped[str] = mapped_column(Text, default="", server_default="")
    repaired_by: Mapped[str] = mapped_column(String(200), default="", server_default="")
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("suppliers.id", ondelete="SET NULL"), index=True,
                                                    default=None)
    rma_reference: Mapped[str | None] = mapped_column(String(120), default=None)
    sent_on: Mapped[date | None] = mapped_column(Date, default=None)
    returned_on: Mapped[date | None] = mapped_column(Date, default=None)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), default=None)
    currency: Mapped[str] = mapped_column(String(3), default="GBP", server_default="GBP")
    warranty_claim: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    outcome: Mapped[str | None] = mapped_column(String(15), default=None)
    data_check: Mapped[str | None] = mapped_column(String(15), default=None)
    data_checked_by: Mapped[str | None] = mapped_column(String(254), default=None)
    data_checked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    notes: Mapped[str] = mapped_column(Text, default="", server_default="")
    opened_by: Mapped[str] = mapped_column(String(254), default="")
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_by: Mapped[str | None] = mapped_column(String(254), default=None)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    asset: Mapped[Asset] = relationship()
    supplier: Mapped[Supplier | None] = relationship()


class AssetMove(Base):
    """One move of an asset between locations or people (#206), with a reason and date. A move sent "in transit"
    stays open until someone confirms receipt; at most one open move per asset. The names are copied so the record
    reads correctly after a location or person is renamed or removed."""

    __tablename__ = "asset_moves"
    __table_args__ = (
        Index("uq_asset_moves_open", "asset_id", unique=True, postgresql_where=text("status = 'in_transit'")),
        CheckConstraint(f"status IN ({_sql_in(constants.MOVE_STATUSES)})", name="ck_asset_moves_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), default=None)
    to_location_id: Mapped[int | None] = mapped_column(ForeignKey("locations.id", ondelete="SET NULL"), index=True,
                                                       default=None)
    from_location_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    to_location_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    from_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    to_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    from_user_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    to_user_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    reason: Mapped[str] = mapped_column(String(300), default="", server_default="")
    moved_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), default="done", server_default="done")
    stage_before: Mapped[str | None] = mapped_column(String(20), default=None)  # restored on receipt
    moved_by: Mapped[str] = mapped_column(String(254), default="")
    received_by: Mapped[str | None] = mapped_column(String(254), default=None)
    received_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    asset: Mapped[Asset] = relationship()


# --- 3.13.0 (#186 Business service views, migration 0070) -------------------------------------------------------------


class BusinessService(Base):
    """A business outcome the organisation delivers ("Payroll", "Email and collaboration"), supported by business
    applications, assets, suppliers and contracts through ``supports`` edges in the relationship graph (#186). A
    deliberately thin record: owner, criticality, the continuity figures (ISO 27001 5.30: RTO, RPO, maximum tolerable
    downtime, business impact analysis dates, plan link, last recovery test) and owner confirmation. One company each;
    ``name_key`` is lower(trim(name)), unique per company."""

    __tablename__ = "business_services"
    __table_args__ = (
        UniqueConstraint("company_id", "name_key", name="uq_business_services_company_name"),
        CheckConstraint(f"status IN ({_sql_in(constants.SERVICE_STATUSES)})", name="ck_business_services_status"),
        CheckConstraint("criticality IS NULL OR criticality BETWEEN 1 AND 4", name="ck_business_services_criticality"),
        CheckConstraint("(rto_minutes IS NULL OR rto_minutes >= 0) AND (rpo_minutes IS NULL OR rpo_minutes >= 0)"
                        " AND (mtd_minutes IS NULL OR mtd_minutes >= 0)", name="ck_business_services_minutes"),
        CheckConstraint("continuity_plan_url IS NULL OR continuity_plan_url LIKE 'https://%'",
                        name="ck_business_services_plan_url"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    name: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[str] = mapped_column(String(10), default="live", server_default="live")  # SERVICE_STATUSES
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    owner_team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"), index=True,
                                                      default=None)
    criticality: Mapped[int | None] = mapped_column(Integer, default=None)  # 1..4, RATING_LABELS
    rto_minutes: Mapped[int | None] = mapped_column(Integer, default=None)  # recovery time objective
    rpo_minutes: Mapped[int | None] = mapped_column(Integer, default=None)  # recovery point objective
    mtd_minutes: Mapped[int | None] = mapped_column(Integer, default=None)  # maximum tolerable downtime
    bia_reviewed_on: Mapped[date | None] = mapped_column(Date, default=None)
    bia_next_review: Mapped[date | None] = mapped_column(Date, index=True, default=None)
    continuity_plan_url: Mapped[str | None] = mapped_column(String(500), default=None)  # https only
    last_recovery_test: Mapped[date | None] = mapped_column(Date, default=None)
    last_owner_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    owner: Mapped[User | None] = relationship()
    owner_team: Mapped[Team | None] = relationship()

    @property
    def is_unowned(self) -> bool:
        return self.owner_id is None and self.owner_team_id is None


@event.listens_for(BusinessService, "before_insert")
@event.listens_for(BusinessService, "before_update")
def _business_service_name_key(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    target.name = (target.name or "").strip()[:200]
    target.name_key = target.name.lower()


# --- Wave 12 (v4.12.0, migration 0009): CSV import mappings, Postgres-backed jobs & reconciliation queue ---


class CsvImportMapping(Base):
    """Remembered header-to-field column mapping for CSV/spreadsheet asset imports (Wave 12, Item 11)."""

    __tablename__ = "csv_import_mappings"
    __table_args__ = (
        UniqueConstraint("company_id", "header_signature", name="uq_csv_import_mappings_company_sig"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    header_signature: Mapped[str] = mapped_column(String(64))
    header_names: Mapped[list] = mapped_column(JSONB, default=list)
    column_map: Mapped[dict] = mapped_column(JSONB, default=dict)
    updated_by: Mapped[str] = mapped_column(String(254), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CsvImportJob(Base):
    """Multi-container-safe CSV import job storing compressed CSV payload in PostgreSQL until applied
    or expired (Wave 12, Item 11 / C5 — no shared /tmp required between app and worker containers)."""

    __tablename__ = "csv_import_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('mapping', 'preview', 'queued', 'running', 'completed', 'failed', 'expired')",
            name="ck_csv_import_jobs_status",
        ),
        Index("ix_csv_import_jobs_company_created", "company_id", "created_at"),
        Index("ix_csv_import_jobs_status_expires", "status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None)
    actor_email: Mapped[str] = mapped_column(String(254), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(24), default="preview", server_default="preview")
    payload_gzip: Mapped[bytes | None] = mapped_column(LargeBinary, default=None)
    raw_headers: Mapped[list] = mapped_column(JSONB, default=list)
    column_map: Mapped[dict] = mapped_column(JSONB, default=dict)
    auto_create_lookups: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    total_rows: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    processed_rows: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    created_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    updated_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    unchanged_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    ambiguous_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    error_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    summary_json: Mapped[dict | None] = mapped_column(JSONB, default=None)
    error_message: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class ReconciliationQueueItem(Base):
    """Core review queue for ambiguous or conflicting matches from CSV imports and connectors (Wave 12, Item 11)."""

    __tablename__ = "reconciliation_queue_items"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'resolved', 'dismissed')", name="ck_reconciliation_queue_items_status"),
        Index("ix_reconciliation_queue_company_status_created", "company_id", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True,
                                            server_default=text("first_company_id()"))
    source_kind: Mapped[str] = mapped_column(String(30))
    import_job_id: Mapped[int | None] = mapped_column(
        ForeignKey("csv_import_jobs.id", ondelete="SET NULL"), index=True, default=None
    )
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="SET NULL"), index=True, default=None
    )
    status: Mapped[str] = mapped_column(String(20), default="open", server_default="open")
    reason: Mapped[str] = mapped_column(String(40))
    incoming_label: Mapped[str] = mapped_column(String(300), default="")
    incoming_payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    candidate_asset_ids: Mapped[list] = mapped_column(JSONB, default=list)
    match_key: Mapped[str] = mapped_column(String(60), default="")
    match_value: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    resolved_by: Mapped[str | None] = mapped_column(String(254), default=None)


class AssetDoNotMerge(Base):
    """Permanent reviewer decision keeping two assets separate (Wave 13, Item 18 / #638).

    Canonical pair ordering ``asset_low_id < asset_high_id`` ensures every pair is stored once.
    Enforced by both connector reconciliation and manual ``asset_merge.merge()``.
    """

    __tablename__ = "asset_do_not_merge"
    __table_args__ = (
        CheckConstraint("asset_low_id < asset_high_id", name="ck_asset_do_not_merge_order"),
        UniqueConstraint("company_id", "asset_low_id", "asset_high_id", name="uq_asset_do_not_merge_pair"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    asset_low_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    asset_high_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(500))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    created_by_email: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReconciliationDecision(Base):
    """Immutable structured audit history of every reconciliation decision (Wave 13, Item 18 / #638).

    Kept independently of asset notes so editing an asset never erases why two records were merged,
    kept separate, deferred, or had a relationship corrected.
    """

    __tablename__ = "reconciliation_decisions"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('merged', 'kept_separate', 'deferred', 'relationship_corrected')",
            name="ck_reconciliation_decisions_decision",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    queue_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("reconciliation_queue_items.id", ondelete="SET NULL"), default=None, index=True
    )
    decision: Mapped[str] = mapped_column(String(32))
    candidate_asset_ids: Mapped[list] = mapped_column(JSONB, default=list)
    surviving_asset_id: Mapped[int | None] = mapped_column(
        ForeignKey("assets.id", ondelete="SET NULL"), default=None, index=True
    )
    merged_asset_id: Mapped[int | None] = mapped_column(
        ForeignKey("assets.id", ondelete="SET NULL"), default=None, index=True
    )
    matching_keys: Mapped[dict] = mapped_column(JSONB, default=dict)
    conflicting_keys: Mapped[dict] = mapped_column(JSONB, default=dict)
    rule_outcome: Mapped[str] = mapped_column(String(120), default="", server_default="")
    reason: Mapped[str] = mapped_column(String(500), default="", server_default="")
    reviewer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    reviewer_email: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
