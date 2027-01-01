"""Connector models: connections and their runs, source records, device security, on-site collectors.

Part of the ORM models; ``app.models`` re-exports every name here (issue #415).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    event,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.common import utcnow

if TYPE_CHECKING:
    from app.register.models import Asset


class Integration(Base):
    """A configured connector instance. Secrets are Fernet-encrypted and never shown again."""

    __tablename__ = "integrations"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 2.47.0 (migration 0035): more than one connection per kind, each named and in one company.
    kind: Mapped[str] = mapped_column(String(20), index=True)  # constants.SYNC_CONNECTOR_KINDS and the outbound kinds
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)  # lower(trim(name))
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    settings: Mapped[dict | None] = mapped_column(JSONB, default=None)  # non-secret: tenant id, base URL, client id ...
    secrets_encrypted: Mapped[str | None] = mapped_column(Text, default=None)  # Fernet token of a JSON object
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    last_status: Mapped[str | None] = mapped_column(String(20), default=None)  # ok / error / running
    # 4.5.0 (migration 0006, #697): earliest completed (ok or partial) sync; anchors first-sync gating & grace clocks.
    first_synced_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # 2.55.0 (migration 0041, docs/COLLECTOR-SPEC.md): the on-site collector that runs this connection, the
    # envelopes of its on-site passwords (encrypted in the browser to that collector's key; the register cannot
    # decrypt them) and "Sync now" waiting for the collector's next contact.
    collector_id: Mapped[int | None] = mapped_column(ForeignKey("collectors.id", ondelete="RESTRICT"), default=None,
                                                     index=True)
    collector_secrets: Mapped[str | None] = mapped_column(Text, default=None)
    sync_requested_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    runs: Mapped[list[IntegrationRun]] = relationship(back_populates="integration", cascade="all, delete-orphan")


class IntegrationRun(Base):
    __tablename__ = "integration_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integrations.id", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    status: Mapped[str] = mapped_column(String(20), default="running")
    fetched: Mapped[int] = mapped_column(Integer, default=0)
    created: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, default=None)  # never contains secrets

    integration: Mapped[Integration] = relationship(back_populates="runs")


class SourceRecord(Base):
    """The latest raw record a connector reported for one thing, kept per source."""

    __tablename__ = "source_records"
    __table_args__ = (
        # 2.47.0 (migration 0035, design call 3): keyed by connection, so two tenants' identical ids never collide.
        UniqueConstraint("integration_id", "external_id", name="uq_source_records_integration_external"),
        # "Which tools see each asset" (2.7.0, migration 0010): the seen/not-seen filters are
        # EXISTS lookups on (asset, source, last listed), one index probe per asset.
        Index("ix_source_records_asset_source_synced", "asset_id", "source", "synced_at"),
        Index("ix_source_records_payload_gin", "payload", postgresql_using="gin",
              postgresql_ops={"payload": "jsonb_path_ops"}),
        Index(
            "ix_source_records_bios_uuid",
            text("lower(btrim(bios_uuid, ' \t\r\n'))"),
            postgresql_where=text("bios_uuid IS NOT NULL"),
        ),
        Index(
            "ix_source_records_cloud_instance_id",
            text("lower(btrim(cloud_instance_id, ' \t\r\n'))"),
            postgresql_where=text("cloud_instance_id IS NOT NULL"),
        ),
        Index(
            "ix_source_records_edr_agent_id",
            text("lower(btrim(edr_agent_id, ' \t\r\n'))"),
            postgresql_where=text("edr_agent_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20), index=True)  # the connection's kind
    # 2.47.0: the connection that listed it; null once that connection is deleted (the record stays as history).
    integration_id: Mapped[int | None] = mapped_column(ForeignKey("integrations.id", ondelete="SET NULL"),
                                                       index=True, default=None)
    external_id: Mapped[str] = mapped_column(String(200))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True, default=None)
    payload: Mapped[dict | None] = mapped_column(JSONB, default=None)  # normalised fields, not secrets
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, default=None)  # the tool's own last-activity date
    synced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)  # when a successful sync last listed it
    # The tool lists it but reports it retired, terminated or inactive (2.7.0, migration 0010;
    # copied from payload["retired_in_source"] by reconcile). Such a record never counts as "seen".
    retired_in_source: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # When a sync first listed it (2.8.0, migration 0011; existing rows got their synced_at). The
    # coverage gap alerts' grace period runs from the first tool's first listing.
    first_listed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, server_default=func.now())

    # 3.13.0 (#537, migration 0065): the key that linked this record to its asset: external_id, entra_id, bios_uuid,
    # cloud_instance_id, edr_agent_id, serial, mac or hostname. None for a record written before then.
    matched_on: Mapped[str | None] = mapped_column(String(20), default=None)
    # Wave 13 (#638, migration 0010): expanded durable match keys reported by connectors.
    bios_uuid: Mapped[str | None] = mapped_column(String(100), default=None)
    cloud_instance_id: Mapped[str | None] = mapped_column(String(200), default=None)
    edr_agent_id: Mapped[str | None] = mapped_column(String(200), default=None)

    asset: Mapped[Asset | None] = relationship(back_populates="source_records")


class DeviceSecurity(Base):
    """The latest vulnerability and end-of-life counts for one device from one tool (2.11.0, migration 0014).

    Sensor integrations record the state and last complete contact only. All their
    vulnerability and support counts remain NULL. Sensor facts live in the optional extension.
    Written only by app/connectors/services/device_security.py during a successful sync of that tool: Tenable
    fills the severities, Defender the end-of-support and weakness counts. ``synced_at`` is when that
    sync ran, and the device page shows it. Counts only: the detail stays in the tool.
    """

    __tablename__ = "device_security"
    __table_args__ = (
        Index(
            "uq_device_security_asset_integration",
            "asset_id",
            "integration_id",
            unique=True,
            postgresql_where=text("integration_id IS NOT NULL"),
        ),
        Index(
            "uq_device_security_asset_source_legacy",
            "asset_id",
            "source",
            unique=True,
            postgresql_where=text("integration_id IS NULL"),
        ),
        CheckConstraint(
            "evidence_state IN ('measured', 'measured_zero', 'missing_row', 'incomplete_import', 'stale_observation')",
            name="ck_device_security_evidence_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="CASCADE"), default=None, index=True
    )
    source: Mapped[str] = mapped_column(String(20))
    synced_at: Mapped[datetime] = mapped_column(DateTime)
    evidence_state: Mapped[str] = mapped_column(String(24), default="measured", server_default="measured")
    last_measured_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    critical: Mapped[int | None] = mapped_column(Integer, default=None)
    high: Mapped[int | None] = mapped_column(Integer, default=None)
    medium: Mapped[int | None] = mapped_column(Integer, default=None)
    low: Mapped[int | None] = mapped_column(Integer, default=None)
    eos: Mapped[int | None] = mapped_column(Integer, default=None)
    eos_upcoming: Mapped[int | None] = mapped_column(Integer, default=None)
    weaknesses: Mapped[int | None] = mapped_column(Integer, default=None)


class DeviceSecurityHistory(Base):
    """The same counts, one row per device per tool per sync, for trends later (2.11.0, migration 0014).
    Rows older than device_security.HISTORY_DAYS are deleted by the sync that writes new ones."""

    __tablename__ = "device_security_history"
    __table_args__ = (
        Index("ix_device_security_history_asset_at", "asset_id", "synced_at"),
        CheckConstraint(
            "evidence_state IN ('measured', 'measured_zero', 'missing_row', 'incomplete_import', 'stale_observation')",
            name="ck_device_security_history_evidence_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="SET NULL"), default=None, index=True
    )
    source: Mapped[str] = mapped_column(String(20))
    synced_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    evidence_state: Mapped[str] = mapped_column(String(24), default="measured", server_default="measured")
    last_measured_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    critical: Mapped[int | None] = mapped_column(Integer, default=None)
    high: Mapped[int | None] = mapped_column(Integer, default=None)
    medium: Mapped[int | None] = mapped_column(Integer, default=None)
    low: Mapped[int | None] = mapped_column(Integer, default=None)
    eos: Mapped[int | None] = mapped_column(Integer, default=None)
    eos_upcoming: Mapped[int | None] = mapped_column(Integer, default=None)
    weaknesses: Mapped[int | None] = mapped_column(Integer, default=None)


class DeviceSoftwarePosture(Base):
    """The latest endpoint software rollup for one device from one tool (3.10.0, #520 Slice 1C, migration 0057).

    A thin mirror, written only by app/connectors/services/software_posture.py during a successful sync of a tool
    whose manifest provides "software_posture": counts, at most ten risky titles for triage and links to the device's
    full software list in the tool. Never a per-title catalogue: the detail stays in the tool. ``company_id`` is the
    asset's company. ``sync_status`` is "active", or "stale" once the tool stops listing the device."""

    __tablename__ = "device_software_posture"
    __table_args__ = (
        Index(
            "uq_device_software_posture_asset_integration",
            "asset_id",
            "integration_id",
            unique=True,
            postgresql_where=text("integration_id IS NOT NULL"),
        ),
        Index(
            "uq_device_software_posture_company_asset_source_legacy",
            "company_id",
            "asset_id",
            "source_system",
            unique=True,
            postgresql_where=text("integration_id IS NULL"),
        ),
        Index("ix_device_software_posture_company_source_external", "company_id", "source_system", "external_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="CASCADE"), default=None, index=True
    )
    source_system: Mapped[str] = mapped_column(String(20))  # the connection's kind
    external_id: Mapped[str | None] = mapped_column(String(200), default=None)  # the device's id in the tool
    external_url: Mapped[str | None] = mapped_column(String(500), default=None)  # its software list in the tool
    installed_app_count: Mapped[int | None] = mapped_column(Integer, default=None)
    eos_software_count: Mapped[int | None] = mapped_column(Integer, default=None)
    unapproved_software_count: Mapped[int | None] = mapped_column(Integer, default=None)
    top_risky_software: Mapped[list | None] = mapped_column(JSONB, default=None)  # <= 10 {name, version, reason, source}
    source_links: Mapped[dict | None] = mapped_column(JSONB, default=None)  # {tool kind: https link}
    sync_status: Mapped[str] = mapped_column(String(20), default="active", server_default="active")
    last_synced_at: Mapped[datetime] = mapped_column(DateTime)


class DeviceSoftwarePostureHistory(Base):
    """The same counts, one row per device per tool per sync, as device_security_history (3.10.0, migration 0057).
    Rows older than software_posture.HISTORY_DAYS are deleted by the sync that writes new ones."""

    __tablename__ = "device_software_posture_history"
    __table_args__ = (Index("ix_device_software_posture_history_asset_at", "asset_id", "last_synced_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    integration_id: Mapped[int | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="SET NULL"), default=None, index=True
    )
    source_system: Mapped[str] = mapped_column(String(20))
    last_synced_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    installed_app_count: Mapped[int | None] = mapped_column(Integer, default=None)
    eos_software_count: Mapped[int | None] = mapped_column(Integer, default=None)
    unapproved_software_count: Mapped[int | None] = mapped_column(Integer, default=None)


# ------------------------------------------------------------------ 2.47.0 defaults (migration 0035)
# The names a connection takes when nobody named it: the first of each kind keeps the plain name, so an upgraded
# register reads as before; a second gets "<name> 2" and so on until someone renames it.
CONNECTION_NAMES = {"defender": "Defender", "intune": "Intune", "tenable": "Tenable", "snow": "Snow",
                    "vcenter": "vCenter", "configmgr": "Configuration Manager", "azure": "Azure", "aws": "AWS",
                    "jamf": "Jamf Pro", "fleetdm": "FleetDM", "crowdstrike": "CrowdStrike Falcon",
                    "okta": "Okta", "google_workspace": "Google Workspace",
                    "freshservice": "Freshservice"}


def first_company_id(connection) -> int:
    """The oldest company: where an asset, person or connection goes when nobody chose (design call 5). Migration
    0035 creates it and app/platform/services/companies.py refuses to delete the last company, so there is always one. Assets and
    people get it from the database default (the SQL function of the same name); connections from the hook below."""
    found = connection.execute(text("SELECT id FROM companies ORDER BY id LIMIT 1")).scalar()
    if found is None:
        raise RuntimeError("No company exists; migration 0035 creates the first one.")
    return found


@event.listens_for(Integration, "before_insert")
def _default_connection(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    if target.company_id is None:
        target.company_id = first_company_id(connection)
    if not (target.name or "").strip():
        base = CONNECTION_NAMES.get(target.kind, target.kind.title())
        taken = set(connection.execute(text("SELECT name_key FROM integrations")).scalars())
        name, n = base, 2
        while name.lower() in taken:
            name, n = f"{base} {n}", n + 1
        target.name = name
    target.name = target.name.strip()[:100]
    target.name_key = target.name.lower()


@event.listens_for(Integration, "before_update")
def _connection_name_key(mapper, connection, target) -> None:  # noqa: ARG001 - SQLAlchemy's signature
    target.name = (target.name or "").strip()[:100]
    target.name_key = target.name.lower()


class Collector(Base):
    """An on-site collector (2.55.0, #87 and #113; migration 0041; docs/COLLECTOR-SPEC.md).

    Owned by the organisation and one company, never by a person. The registration code and the tokens are stored as
    SHA-256 hashes; the public key is the collector's P-256 key (base64 of the uncompressed point) that browsers
    encrypt on-site passwords to. ``status`` is pending (a code was made, not used yet), active or revoked."""

    __tablename__ = "collectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", server_default="pending")
    code_sha256: Mapped[str | None] = mapped_column(String(64), unique=True, default=None)
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    public_key: Mapped[str | None] = mapped_column(String(200), default=None)
    key_id: Mapped[str | None] = mapped_column(String(16), default=None)
    token_sha256: Mapped[str | None] = mapped_column(String(64), unique=True, default=None)
    token_issued_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    old_token_sha256: Mapped[str | None] = mapped_column(String(64), unique=True, default=None)
    old_token_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    version: Mapped[str | None] = mapped_column(String(20), default=None)
    platform: Mapped[str | None] = mapped_column(String(20), default=None)
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    update_state: Mapped[str | None] = mapped_column(String(20), default=None)
    update_detail: Mapped[str | None] = mapped_column(String(200), default=None)
    window_start: Mapped[int] = mapped_column(SmallInteger, default=1, server_default=text("1"))
    window_hours: Mapped[int] = mapped_column(SmallInteger, default=4, server_default=text("4"))
    delayed_version: Mapped[str | None] = mapped_column(String(20), default=None)
    settings_version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    quiet_alerted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    behind_alerted_version: Mapped[str | None] = mapped_column(String(20), default=None)
    behind_since: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # 3.13.0 (#185, migration 0069): connection sampling on demand. The collector samples its servers' TCP connections
    # (Get-NetTCPConnection) until this time; None means off. Set by an admin, never on by default.
    connection_sampling_until: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class CollectorUpload(Base):
    """One batch ingest run from a collector, sent in pages (2.55.0, #113). Ends as one integration run."""

    __tablename__ = "collector_uploads"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_key: Mapped[str] = mapped_column(String(32), unique=True)
    collector_id: Mapped[int] = mapped_column(ForeignKey("collectors.id", ondelete="CASCADE"), index=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("integrations.id", ondelete="CASCADE"), index=True)
    state: Mapped[str] = mapped_column(String(20), default="open", server_default="open")  # open/finished/failed/expired
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_page_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    pages: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    records: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("integration_runs.id", ondelete="SET NULL"), default=None)


class CollectorUploadPage(Base):
    """One page of an open upload (2.55.0). Deleted when the upload ends."""

    __tablename__ = "collector_upload_pages"
    __table_args__ = (UniqueConstraint("upload_id", "page_no", name="uq_collector_upload_pages_page"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    upload_id: Mapped[int] = mapped_column(ForeignKey("collector_uploads.id", ondelete="CASCADE"))
    page_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # devices / software
    sha256: Mapped[str] = mapped_column(String(64))
    items: Mapped[list] = mapped_column(JSONB)


class ObservedConnection(Base):
    """Aggregated network connections seen from one server to another on one port (3.13.0, #185 Application
    dependency mapping, migration 0069): evidence a person reviews, never a dependency by itself.

    Written by the daily Defender advanced hunting job (``origin`` "defender") or collector connection sampling
    ("collector"). Both ends are register assets; a destination that matches no asset is only counted in the run's
    summary, never created. Only aggregates are kept: ports, the listening process, first and last seen, and the
    distinct days seen in the last 14 (``seen_dates``). Accepting its suggestion writes an EntityLink with origin
    ``observed:<origin>``."""

    __tablename__ = "observed_connections"
    legacy_review: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    __table_args__ = (
        UniqueConstraint("company_id", "source_asset_id", "target_asset_id", "port", "origin",
                         name="uq_observed_connections_edge"),
        CheckConstraint("source_asset_id <> target_asset_id", name="ck_observed_connections_not_self"),
        CheckConstraint("port BETWEEN 0 AND 65535", name="ck_observed_connections_port"),
        CheckConstraint("origin IN ('defender', 'collector', 'darktrace')", name="ck_observed_connections_origin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True,
                                            server_default=text("first_company_id()"))
    source_asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    target_asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    port: Mapped[int] = mapped_column(Integer)
    protocol: Mapped[str] = mapped_column(String(5), default="tcp", server_default="tcp")
    process_name: Mapped[str] = mapped_column(String(200), default="", server_default="")  # the listening process
    origin: Mapped[str] = mapped_column(String(20))
    first_seen: Mapped[date] = mapped_column(Date)
    last_seen: Mapped[date] = mapped_column(Date, index=True)
    seen_dates: Mapped[list | None] = mapped_column(JSONB, default=None)  # ISO dates seen in the last 14 days
    days_seen: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    connection_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SaasService(Base):
    __tablename__ = "saas_services"
    __table_args__ = (UniqueConstraint("company_id", "product", name="uq_saas_services"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    product: Mapped[str] = mapped_column(Text)
    service_key: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    family: Mapped[str] = mapped_column(Text)
    operator_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id", ondelete="RESTRICT"))
    tenant_id: Mapped[str | None] = mapped_column(Text)
    workspace_id: Mapped[str | None] = mapped_column(Text)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="SET NULL"))
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))


class SoftwareEvidenceLink(Base):
    __tablename__ = "software_evidence_links"
    __table_args__ = (UniqueConstraint("company_id", "lookup", name="uq_software_evidence_links"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    lookup: Mapped[str] = mapped_column(Text)
    product: Mapped[str] = mapped_column(Text)
    integration_id: Mapped[int | None] = mapped_column(ForeignKey("integrations.id", ondelete="SET NULL"))
    product_ref: Mapped[str | None] = mapped_column(Text)
    application_id: Mapped[str | None] = mapped_column(Text)
    object_id: Mapped[str | None] = mapped_column(Text)
    sso: Mapped[str | None] = mapped_column(Text)
    delivery: Mapped[str] = mapped_column(Text)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))


class SoftwareActivity(Base):
    __tablename__ = "software_activity"
    __table_args__ = (UniqueConstraint("company_id", "integration_id", "record_id", name="uq_software_activity"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    integration_id: Mapped[int | None] = mapped_column(ForeignKey("integrations.id", ondelete="SET NULL"))
    record_id: Mapped[str] = mapped_column(Text)
    delivery: Mapped[str] = mapped_column(Text)
    metadata_fields: Mapped[dict] = mapped_column(JSONB)
    imported_at: Mapped[datetime] = mapped_column(DateTime)
    audit_id: Mapped[int] = mapped_column(ForeignKey("audit_events.id", ondelete="RESTRICT"))


class SoftwareSnapshot(Base):
    __tablename__ = "software_snapshots"
    __table_args__ = (Index("ix_software_snapshots_scope", "integration_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    integration_id: Mapped[int] = mapped_column(Integer, ForeignKey("integrations.id", ondelete="CASCADE"))
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    run_id: Mapped[int | None] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(DateTime)
    complete: Mapped[bool] = mapped_column(Boolean)


class SoftwareObservation(Base):
    __tablename__ = "software_observations"
    __table_args__ = (Index("ix_software_observations_scope", "company_id", "integration_id", "device"),
                      Index("ix_software_observations_open_title", "company_id", "title", "version",
                            postgresql_where=text("closed_at IS NULL")),
                      Index("ix_software_observations_closed_title", "company_id", "title", "version",
                            postgresql_where=text("closed_at IS NOT NULL")),
                      Index("uq_software_observations_current", "integration_id", "fingerprint", unique=True,
                            postgresql_where=text("closed_at IS NULL")))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    integration_id: Mapped[int] = mapped_column(Integer, ForeignKey("integrations.id", ondelete="CASCADE"))
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    device: Mapped[str] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(Text)
    application_id: Mapped[str | None] = mapped_column(Text)
    publisher: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(Text)
    edition: Mapped[str | None] = mapped_column(Text)
    platform: Mapped[str | None] = mapped_column(Text)
    first_seen: Mapped[datetime | None] = mapped_column(DateTime)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime)
    opened_at: Mapped[datetime] = mapped_column(DateTime)
    imported_at: Mapped[datetime] = mapped_column(DateTime)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    snapshot_id: Mapped[int] = mapped_column(Integer, ForeignKey("software_snapshots.id", ondelete="CASCADE"))


class SoftwareMapping(Base):
    __tablename__ = "software_mappings"
    __table_args__ = (Index("ix_software_mappings_scope", "company_id", "kind", "lookup"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(Text)
    lookup: Mapped[str] = mapped_column(Text)
    target: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(Text)
    changed_at: Mapped[datetime] = mapped_column(DateTime)
    previous: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(JSONB)


class SoftwareDecision(Base):
    __tablename__ = "software_decisions"
    __table_args__ = (
        Index("ix_software_decisions_scope", "company_id", "product", unique=True),
        CheckConstraint("personal_data IN ('yes','no')", name="ck_software_decisions_personal_data"),
        CheckConstraint("ai_use IN ('none','feature','service')", name="ck_software_decisions_ai_use"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    product: Mapped[str] = mapped_column(Text)
    decision: Mapped[str] = mapped_column(Text)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    next_review: Mapped[date | None] = mapped_column(Date, default=None)
    personal_data: Mapped[str | None] = mapped_column(Text, default=None)
    ai_use: Mapped[str | None] = mapped_column(Text, default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    decided_by: Mapped[str | None] = mapped_column(Text, default=None)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)
    # Wave 15 (Item 1): pre-installation decision metadata & unified review details.
    title: Mapped[str | None] = mapped_column(Text, default=None)
    publisher: Mapped[str | None] = mapped_column(Text, default=None)
    conditions: Mapped[str | None] = mapped_column(Text, default=None)
    decision_date: Mapped[date | None] = mapped_column(Date, default=None)
    reviewer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), index=True, default=None
    )
    business_app_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("business_applications.id", ondelete="SET NULL"), index=True, default=None
    )
    supplier_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("suppliers.id", ondelete="SET NULL"), index=True, default=None
    )
    service_desk_ref: Mapped[str | None] = mapped_column(String(120), default=None)
    service_desk_url: Mapped[str | None] = mapped_column(String(500), default=None)
    pre_install: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class SoftwareDecisionHistory(Base):
    """Immutable decision & review history for a SoftwareDecision (Wave 15, Item 1)."""

    __tablename__ = "software_decision_history"
    __table_args__ = (
        Index("ix_software_decision_history_decision_recorded", "decision_id", "recorded_at"),
        Index("ix_software_decision_history_company_id", "company_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    decision_id: Mapped[int] = mapped_column(Integer, ForeignKey("software_decisions.id", ondelete="CASCADE"))
    stage: Mapped[str] = mapped_column(String(40), default="decision", server_default="decision")
    decision: Mapped[str] = mapped_column(String(30))
    reviewer_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), default=None)
    reviewer_name: Mapped[str] = mapped_column(String(254), default="", server_default="")
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    conditions: Mapped[str | None] = mapped_column(Text, default=None)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RelationshipFeed(Base):
    __tablename__ = "relationship_feeds"
    __table_args__ = (
        UniqueConstraint("company_id", "origin", "instance_id", name="uq_relationship_feeds"),
        CheckConstraint("origin IN ('defender','collector','darktrace')", name="ck_relationship_feeds_0"),
        CheckConstraint("state IN ('observing','enabled','paused','quarantined')", name="ck_relationship_feeds_1"),
        CheckConstraint("instance_id > 0", name="ck_relationship_feeds_2"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    origin: Mapped[str] = mapped_column(Text)
    instance_id: Mapped[int] = mapped_column(Integer)
    mapping_version: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text)
    generation: Mapped[int] = mapped_column(Integer)
    coverage: Mapped[str] = mapped_column(Text)
    last_good_at: Mapped[datetime | None] = mapped_column(DateTime)
    clean_from: Mapped[date | None] = mapped_column(Date)
    changed_at: Mapped[datetime] = mapped_column(DateTime)
    policy: Mapped[dict] = mapped_column(JSONB)


class RelationshipRun(Base):
    __tablename__ = "relationship_runs"
    __table_args__ = (
        UniqueConstraint("feed_id", "run_id", name="uq_relationship_runs"),
        CheckConstraint("window_start <= window_end", name="ck_relationship_runs_0"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    feed_id: Mapped[int] = mapped_column(Integer, ForeignKey("relationship_feeds.id", ondelete="RESTRICT"))
    run_id: Mapped[str] = mapped_column(Text)
    mapping_version: Mapped[str] = mapped_column(Text)
    generation: Mapped[int] = mapped_column(Integer)
    imported_at: Mapped[datetime] = mapped_column(DateTime)
    coverage: Mapped[str] = mapped_column(Text)
    window_start: Mapped[date] = mapped_column(Date)
    window_end: Mapped[date] = mapped_column(Date)
    fingerprint: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    pair_count: Mapped[int] = mapped_column(Integer)


class RelationshipFact(Base):
    __tablename__ = "relationship_facts"
    __table_args__ = (
        UniqueConstraint("run_pk", "day", "client_id", "server_id", "port", name="uq_relationship_facts"),
        CheckConstraint("client_id <> server_id", name="ck_relationship_facts_0"),
        CheckConstraint("port BETWEEN 1 AND 65535", name="ck_relationship_facts_1"),
        CheckConstraint("count > 0", name="ck_relationship_facts_2"),
        Index("ix_relationship_facts_0", "company_id", "client_id", "server_id"),
        Index("ix_relationship_facts_1", "company_id", "reset_id"),
    )

    evidence_id: Mapped[str] = mapped_column(Text, primary_key=True)
    run_pk: Mapped[int] = mapped_column(Integer, ForeignKey("relationship_runs.id", ondelete="RESTRICT"))
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    client_id: Mapped[int] = mapped_column(Integer)
    server_id: Mapped[int] = mapped_column(Integer)
    day: Mapped[date] = mapped_column(Date)
    port: Mapped[int] = mapped_column(Integer)
    count: Mapped[int] = mapped_column(Integer)
    client_basis: Mapped[str] = mapped_column(Text)
    server_basis: Mapped[str] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(DateTime)
    replay_key: Mapped[str] = mapped_column(Text)
    staged: Mapped[bool] = mapped_column(Boolean)
    reset_id: Mapped[str | None] = mapped_column(Text)


class RelationshipReset(Base):
    __tablename__ = "relationship_resets"
    __table_args__ = (
        UniqueConstraint("company_id", "revision", name="uq_relationship_resets"),
    )

    reset_id: Mapped[str] = mapped_column(Text, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    actor_id: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(DateTime)
    reason: Mapped[str] = mapped_column(Text)
    selection: Mapped[dict] = mapped_column(JSONB)
    revision: Mapped[str] = mapped_column(Text)
    counts: Mapped[dict] = mapped_column(JSONB)
    changes: Mapped[dict] = mapped_column(JSONB)
    undo_until: Mapped[datetime] = mapped_column(DateTime)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime)


class RelationshipIdentity(Base):
    __tablename__ = "relationship_identities"
    __table_args__ = (
        UniqueConstraint("company_id", "origin", "instance_id", "device_ref", "valid_from", name="uq_relationship_identities"),
        CheckConstraint("valid_from < valid_until", name="ck_relationship_identities_0"),
        CheckConstraint("origin IN ('defender','collector','darktrace')", name="ck_relationship_identities_1"),
        Index("ix_relationship_identities_0", "company_id", "origin", "instance_id", "asset_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, ForeignKey("companies.id", ondelete="RESTRICT"))
    origin: Mapped[str] = mapped_column(Text)
    instance_id: Mapped[int] = mapped_column(Integer)
    device_ref: Mapped[str] = mapped_column(Text)
    asset_id: Mapped[int | None] = mapped_column(Integer)
    valid_from: Mapped[datetime] = mapped_column(DateTime)
    valid_until: Mapped[datetime] = mapped_column(DateTime)
    hostname: Mapped[str | None] = mapped_column(Text)
    mac: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    basis: Mapped[str] = mapped_column(Text)
