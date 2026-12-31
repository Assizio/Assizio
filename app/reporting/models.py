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


class AlertSend(Base):
    """One alert email already delivered in a run that may be resumed (2.50.0, #108; migration 0037).

    Email alert and coverage policy notification runs commit after each recipient. A row here says
    the email for ``run_key`` (an email alert list's scheduled day, or a coverage policy's batch of
    new Review Now items) reached ``address``, so a run that stopped part way and starts again skips
    that address. Rows older than 60 days are deleted by the next run.
    """

    __tablename__ = "alert_sends"
    __table_args__ = (UniqueConstraint("kind", "source_id", "run_key", "address", name="uq_alert_sends_once"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))  # email_alert / coverage_policy
    source_id: Mapped[int] = mapped_column(Integer)  # the alert list's or coverage policy's id
    run_key: Mapped[str] = mapped_column(String(80))
    address: Mapped[str] = mapped_column(String(254))  # lower case
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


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
