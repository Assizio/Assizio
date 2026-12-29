"""Connection-level import history alongside dates from visible device records.

Source records are committed atomically. A later attempt can change the label
without changing any of the dates that establish the age of the evidence.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app import constants
from app.connectors.base import seen_within_days
from app.connectors.display import IMPORT_LABELS as LABELS
from app.connectors.services import sightings
from app.connectors.services.software_catalogue import Scope
from app.models import (Asset, Collector, CollectorUpload, CollectorUploadPage, Integration, IntegrationRun,
                        SourceRecord, User, utcnow)
from app.platform.services import access
from app.register.services.search_scope import LEVEL_REGISTER, scope_for


@dataclass(frozen=True)
class Summary:
    integration_id: int
    kind: str
    name: str
    enabled: bool
    state: str
    success_at: datetime | None
    attempted_at: datetime | None
    listed_at: datetime | None
    activity_at: datetime | None
    period_days: int
    cutoff: datetime

    @property
    def label(self) -> str:
        return LABELS[self.state]

    @property
    def tool(self) -> str:
        return sightings.TOOL_LABELS[self.kind]


def import_state(status: str | None, success_at: datetime | None, cutoff: datetime, *,
                 has_history: bool = False) -> str:
    """Use a feed's own last success and cut-off. A date exactly on the boundary qualifies."""
    if status in ("error", "failed"):
        return "failed"
    if status in ("partial", "running"):
        return status
    if status == "ok" and success_at is not None:
        return "delayed" if success_at < cutoff else "current"
    return "never" if status is None and success_at is None and not has_history else "unknown"


def _attempt_status(status: str, note: str | None) -> str:
    # The existing run log records incomplete feeds as errors and missing
    # secondary data as notes on a committed device sync. Other notes (e.g.
    # a device reappearing) are informational. Never display the diagnostics.
    note = note or ""
    if status == "error" and (note.startswith("Software inventory incomplete.")
                              or (note.startswith("The collector sent ") and " pages; the run was not applied." in note)):
        return "partial"
    if status == "ok" and any(fragment in note for fragment in (
        "counts not updated:", "posture not updated:", "links not updated:",
        "device(s) left out:", "Software truncated to ", "was not seen in this sync",
    )):
        return "partial"
    return status


def for_user(db: Session, user: User, *, kinds: Iterable[str] | None = None, asset_id: int | None = None,
             now: datetime | None = None) -> list[Summary]:
    viewer = scope_for(user)
    if viewer.level != LEVEL_REGISTER or not viewer.allows("asset"):
        return []
    scope = Scope(user.company_id, read=True, unrestricted=viewer.tag_limit is None,
                  tags=viewer.tag_limit or frozenset())
    return for_scope(db, scope, kinds=kinds, asset_id=asset_id, now=now)


def for_scope(db: Session, scope: Scope, *, kinds: Iterable[str] | None = None, asset_id: int | None = None,
              now: datetime | None = None) -> list[Summary]:
    """One row per configured source. Reconciliation never widens this read.

    A caller must authorise the company, role and tag grant. Restrict the
    evidence before taking either maximum, including on a limited session.
    """
    if (not isinstance(scope, Scope) or not scope.allowed() or type(scope.company) is not int or scope.company <= 0
            or type(scope.reconcile) is not bool or type(scope.review) is not bool
            or any(type(tag) is not int or tag <= 0 for tag in scope.tags)
            or ((scope.reconcile or scope.review) and (not scope.unrestricted or scope.identity == "service"))):
        return []
    now = now or utcnow()
    tools = set(constants.CONNECTOR_KINDS)
    if kinds is not None:
        tools.intersection_update(kinds)
    if not tools:
        return []

    records = (select(SourceRecord.integration_id, SourceRecord.source,
                      func.max(SourceRecord.synced_at).label("listed_at"),
                      func.max(SourceRecord.last_seen).label("activity_at"))
               .join(Asset, Asset.id == SourceRecord.asset_id)
               .where(Asset.company_id == scope.company, SourceRecord.source.in_(tools),
                      SourceRecord.integration_id.is_not(None)))
    installed = access.current(db)
    if installed is not None:
        if not scope.unrestricted and not installed.issubset(scope.tags):
            records = records.where(access.asset_clause(scope.tags))
    elif not scope.unrestricted:
        records = records.where(access.asset_clause(scope.tags))
    if asset_id is not None:
        records = records.where(Asset.id == asset_id)
    visible = records.group_by(SourceRecord.integration_id, SourceRecord.source).subquery()
    require_link = asset_id is not None or not scope.unrestricted or installed is not None or scope.identity == "service"
    connections = db.execute(
        select(Integration.id, Integration.kind, Integration.name, Integration.enabled, Integration.settings,
               Integration.last_status, Integration.last_run_at, visible.c.listed_at, visible.c.activity_at)
        .join(visible, and_(visible.c.integration_id == Integration.id, visible.c.source == Integration.kind),
              isouter=not require_link)
        .where(Integration.company_id == scope.company, Integration.kind.in_(tools))
        .order_by(Integration.kind, Integration.name_key, Integration.id)
    ).all()
    if not connections:
        return []

    ids = [row.id for row in connections]
    run = IntegrationRun
    history = (select(run.integration_id, run.status, run.started_at, run.error,
                      func.max(run.finished_at).filter(run.status == "ok").over(
                          partition_by=run.integration_id).label("success_at"),
                      func.row_number().over(partition_by=run.integration_id,
                                             order_by=(run.started_at.desc(), run.id.desc())).label("position"))
               .where(run.integration_id.in_(ids)).subquery())
    latest = {row.integration_id: row for row in db.execute(select(history).where(history.c.position == 1))}

    # Collector pages are staged before a run exists. Connection sampling
    # also uses the upload table and is never a device import.
    pending = dict(db.execute(
        select(CollectorUpload.integration_id, func.max(CollectorUpload.started_at))
        .join(Collector, Collector.id == CollectorUpload.collector_id)
        .join(Integration, Integration.id == CollectorUpload.integration_id)
        .where(Collector.company_id == scope.company, Integration.collector_id == Collector.id,
               CollectorUpload.integration_id.in_(ids), CollectorUpload.state.in_(("open", "finishing")),
               select(CollectorUploadPage.id).where(
                   CollectorUploadPage.upload_id == CollectorUpload.id,
                   CollectorUploadPage.kind.in_(("devices", "software"))).exists())
        .group_by(CollectorUpload.integration_id)
    ).all())
    rows = []
    for connection in connections:
        last = latest.get(connection.id)
        if last is None:
            status = connection.last_status
            attempted = connection.last_run_at
            success = attempted if status == "ok" else None
        else:
            status = _attempt_status(last.status, last.error)
            attempted = last.started_at
            success = last.success_at
        upload = pending.get(connection.id)
        if upload is not None and (attempted is None or upload > attempted):
            status, attempted = "partial", upload
        period = seen_within_days(connection.settings)
        cutoff = sightings.cutoff(period, now)
        state = import_state(status, success, cutoff, has_history=bool(connection.listed_at or attempted))
        rows.append(Summary(connection.id, connection.kind, connection.name, connection.enabled, state,
                            success, attempted, connection.listed_at, connection.activity_at, period, cutoff))
    return rows
