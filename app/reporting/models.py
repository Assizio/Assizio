"""Reporting models: coverage and email alerts, saved reports, daily facts, dashboards.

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
    String,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base
from app.models.common import utcnow

if TYPE_CHECKING:
    from app.platform.models import User
    from app.register.models import Asset, Team


class AlertSend(Base):
    """One alert email already delivered in a run that may be resumed (2.50.0, #108; migration 0037).

    Email alert and coverage gap alert runs commit after each recipient. A row here says the email for ``run_key``
    (an email alert list's scheduled day, or a coverage alert's batch of new gaps) reached ``address``, so a run that
    stopped part way and starts again skips that address. Rows older than 60 days are deleted by the next run.
    """

    __tablename__ = "alert_sends"
    __table_args__ = (UniqueConstraint("kind", "source_id", "run_key", "address", name="uq_alert_sends_once"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))  # email_alert / coverage
    source_id: Mapped[int] = mapped_column(Integer)  # the alert list's or coverage alert's id
    run_key: Mapped[str] = mapped_column(String(80))
    address: Mapped[str] = mapped_column(String(254))  # lower case
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class CoverageAlert(Base):
    """A coverage gap alert (2.34.0, migration 0025; app/reporting/services/coverage_alerts.py): its own tool pairs, assets
    chosen with the shared filters (``asset_filter``, blank for every active asset), grace period and
    recipients (typed addresses in ``recipients``, chosen people and teams in their own tables). Migration
    0025 turned the 2.8.0 organisation-wide settings into the first alert.
    """

    __tablename__ = "coverage_alerts"
    __table_args__ = (CheckConstraint("grace_days BETWEEN 0 AND 90", name="ck_coverage_alerts_grace_days"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)  # lower(trim(name))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    pairs: Mapped[list] = mapped_column(JSONB, default=list)          # "seen:missing" values
    asset_filter: Mapped[str] = mapped_column(String(1000), default="")
    grace_days: Mapped[int] = mapped_column(Integer, default=7)
    recipients: Mapped[list] = mapped_column(JSONB, default=list)
    last_run: Mapped[dict | None] = mapped_column(JSONB, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(254))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(254))

    people: Mapped[list[CoverageAlertPerson]] = relationship(back_populates="alert", cascade="all, delete-orphan",
                                                             passive_deletes=True)
    teams: Mapped[list[CoverageAlertTeam]] = relationship(back_populates="alert", cascade="all, delete-orphan",
                                                          passive_deletes=True)


class CoverageAlertPerson(Base):
    """A register person chosen to receive one coverage gap alert (2.34.0)."""

    __tablename__ = "coverage_alert_people"
    __table_args__ = (UniqueConstraint("alert_id", "user_id", name="uq_coverage_alert_people_alert_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("coverage_alerts.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    alert: Mapped[CoverageAlert] = relationship(back_populates="people")
    user: Mapped[User] = relationship()


class CoverageAlertTeam(Base):
    """A team whose active members receive one coverage gap alert (2.34.0)."""

    __tablename__ = "coverage_alert_teams"
    __table_args__ = (UniqueConstraint("alert_id", "team_id", name="uq_coverage_alert_teams_alert_team"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("coverage_alerts.id", ondelete="CASCADE"))
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), index=True)

    alert: Mapped[CoverageAlert] = relationship(back_populates="teams")
    team: Mapped[Team] = relationship()


class CoverageGap(Base):
    """A coverage gap an alert has found past its grace period (2.8.0, migration 0011; per alert from 2.34.0).

    One row per alert, asset and tool pair (seen by ``seen_kind``, not by ``missing_kind``). Written only
    by app/reporting/services/coverage_alerts.py: a row appears when the gap is past the alert's grace period, gets
    ``alerted_at`` when that alert's email listed it, and is deleted when the gap closes for that alert, so
    a gap is emailed once per alert while it stays open.
    """

    __tablename__ = "coverage_gaps"
    __table_args__ = (UniqueConstraint("alert_id", "asset_id", "seen_kind", "missing_kind",
                                       name="uq_coverage_gaps_alert_asset_pair"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("coverage_alerts.id", ondelete="CASCADE"), index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    seen_kind: Mapped[str] = mapped_column(String(20))
    missing_kind: Mapped[str] = mapped_column(String(20))
    found_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)


class CoverageAlertExclusion(Base):
    """An asset kept out of one tool on purpose, so no coverage gap alert reports it missing from that tool
    (2.8.0, migration 0011; per tool with an optional review date from 2.34.0, migration 0025), with who and why.
    """

    __tablename__ = "coverage_alert_exclusions"
    __table_args__ = (
        UniqueConstraint("asset_id", "tool", name="uq_coverage_alert_exclusions_asset_tool"),
        CheckConstraint("tool IN ('defender', 'intune', 'tenable', 'snow', 'vcenter', 'configmgr', 'azure')",
                        name="ck_coverage_alert_exclusions_tool"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"))
    tool: Mapped[str] = mapped_column(String(20))
    review_on: Mapped[date | None] = mapped_column(Date, default=None)
    reason: Mapped[str] = mapped_column(String(300), default="")
    created_by: Mapped[str] = mapped_column(String(254))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    asset: Mapped[Asset] = relationship()


class AlertList(Base):
    """An email alert list an admin built (2.17.0, migration 0019; app/reporting/services/email_alerts.py).

    ``kinds`` maps each chosen kind (email_alerts.KINDS) to its days ahead. ``asset_filter`` is a query
    string in the shared filter rules (app/register/services/asset_filters.py), blank for every active asset.
    ``recipients`` holds the typed addresses; chosen people are AlertListPerson rows. ``schedule_done_on``
    is the latest scheduled day a scheduled run has dealt with, so cron running twice sends once.
    """

    __tablename__ = "alert_lists"
    __table_args__ = (
        CheckConstraint("frequency IN ('daily', 'weekly', 'monthly')", name="ck_alert_lists_frequency"),
        CheckConstraint("weekday IS NULL OR weekday BETWEEN 0 AND 6", name="ck_alert_lists_weekday"),
        CheckConstraint("month_day IS NULL OR month_day BETWEEN 1 AND 28", name="ck_alert_lists_month_day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    name_key: Mapped[str] = mapped_column(String(100), unique=True)  # lower(trim(name))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    kinds: Mapped[dict] = mapped_column(JSONB, default=dict)
    asset_filter: Mapped[str] = mapped_column(String(1000), default="")
    frequency: Mapped[str] = mapped_column(String(10), default="weekly")
    weekday: Mapped[int | None] = mapped_column(Integer, default=None)    # 0 Monday to 6 Sunday
    month_day: Mapped[int | None] = mapped_column(Integer, default=None)  # 1 to 28
    recipients: Mapped[list] = mapped_column(JSONB, default=list)
    send_to_owners: Mapped[bool] = mapped_column(Boolean, default=False)
    schedule_done_on: Mapped[date | None] = mapped_column(Date, default=None)
    last_run: Mapped[dict | None] = mapped_column(JSONB, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_by: Mapped[str] = mapped_column(String(254))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(254))

    people: Mapped[list[AlertListPerson]] = relationship(back_populates="alert_list", cascade="all, delete-orphan",
                                                         passive_deletes=True)


class AlertListPerson(Base):
    """A register person chosen to receive one alert list (2.17.0)."""

    __tablename__ = "alert_list_people"
    __table_args__ = (UniqueConstraint("alert_list_id", "user_id", name="uq_alert_list_people_list_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    alert_list_id: Mapped[int] = mapped_column(ForeignKey("alert_lists.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    alert_list: Mapped[AlertList] = relationship(back_populates="people")
    user: Mapped[User] = relationship()


class Report(Base):
    """A saved report (2.48.0, migration 0036, issue #91; docs/REPORTS-DASHBOARDS-SPEC.md). The definition is data:
    field paths from ee/intelligence/reporting/services/report_fields.py, checked by services/report_engine.check on every save and run. A
    report with no owner is a ready-made one (``template_key``) and always shared."""

    __tablename__ = "reports"
    __table_args__ = (CheckConstraint("owner_id IS NOT NULL OR shared", name="ck_reports_ownerless_is_shared"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    record_type: Mapped[str] = mapped_column(String(20))
    definition: Mapped[dict | None] = mapped_column(JSONB, default=None)
    shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True, default=None)
    template_key: Mapped[str | None] = mapped_column(String(60), unique=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    owner: Mapped[User | None] = relationship()


class AssetDailyFact(Base):
    """One asset's figures on one day, for the trend graphs (2.48.0, migration 0036, issue #94). Written only by
    app/reporting/services/daily_facts.py; backfilled rows hold only the vulnerability and end-of-support counts."""

    __tablename__ = "asset_daily_facts"
    __table_args__ = (Index("ix_asset_daily_facts_asset_day", "asset_id", "day"),)

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    backfilled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    lifecycle_stage: Mapped[str | None] = mapped_column(String(20), default=None)
    active: Mapped[bool | None] = mapped_column(Boolean, default=None)
    missing_defender: Mapped[bool | None] = mapped_column(Boolean, default=None)
    missing_intune: Mapped[bool | None] = mapped_column(Boolean, default=None)
    critical: Mapped[int | None] = mapped_column(Integer, default=None)
    high: Mapped[int | None] = mapped_column(Integer, default=None)
    medium: Mapped[int | None] = mapped_column(Integer, default=None)
    low: Mapped[int | None] = mapped_column(Integer, default=None)
    eos: Mapped[int | None] = mapped_column(Integer, default=None)
    warranty_ending: Mapped[bool | None] = mapped_column(Boolean, default=None)
    confirmation_missed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    seen_mask: Mapped[int | None] = mapped_column(Integer, default=None)  # a bit per tool, daily_facts.TOOL_BITS


class LicenceDailyFact(Base):
    """Licences to reclaim per Microsoft 365 product per day (2.48.0, migration 0036).

    Unused since 3.6.0 (issue #418): nothing writes or reads it any more. It stays declared only so the schema matches
    the models; the table is dropped in the release after 3.6.0.
    """

    __tablename__ = "licence_daily_facts"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("licence_products.id", ondelete="CASCADE"), primary_key=True)
    to_reclaim: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class Dashboard(Base):
    """A dashboard (2.48.0, migration 0036, issue #93): the organisation's default has no owner (at most one), each
    person at most one copy. ``tiles`` is a list read through services/dashboards.clean."""

    __tablename__ = "dashboards"
    __table_args__ = (Index("uq_dashboards_default", text("(owner_id IS NULL)"), unique=True,
                            postgresql_where=text("owner_id IS NULL")),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, default=None)
    tiles: Mapped[list | None] = mapped_column(JSONB, default=None)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[str] = mapped_column(String(254), default="", server_default="")
