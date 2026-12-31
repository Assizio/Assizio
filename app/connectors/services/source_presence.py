"""Machines a connector has stopped seeing (2.4.0 for vCenter, 2.5.0 also Configuration Manager).

Every sync that read the device listing in full refreshes the source record of each machine the connector reported
(reconcile._upsert_record sets last_seen and synced_at). A record the latest such sync did
not refresh is therefore a machine that source no longer reports. This module lists the active
assets in that state for longer than a grace period, for someone to review. It changes nothing:
retiring the asset, or the machine coming back, takes it off the list.

Rules (FINAL):
- Only a run that read the device listing in full counts (listing_read): status "ok", or "partial" because
  software was left out (after 3.19.1: one client without a hardware scan date must not stop this for ever). A
  partial run of any other sort, such as a file import, lists no devices and never counts. With no such run there
  is nothing to compare, so nothing is listed. A failed sync never makes machines look missing. "Successful sync"
  below means such a run.
- An asset is listed when it has a record from that source, none of its records from that source
  was refreshed by the latest successful run, the last sync that reported it (the newest synced_at
  of its records from that source) is older than the grace period, and its lifecycle stage is
  active (not in constants.INACTIVE_STAGES).
- The grace period runs from when the source last listed the machine, never from the source's own
  last-activity date (2.5.0 review fix): Configuration Manager reports when a client was last active,
  so a client idle for 60 days that is deleted today would otherwise be listed at once as 60 days
  missing. For vCenter both dates are the sync time, so its behaviour is unchanged.
- MissingMachine.last_seen is therefore the time of the last sync that reported the machine.
- Connectors that feed this list refuse a sync that returns nothing at all (an account that lost
  its role), so one bad run cannot put the whole estate on this list.

Retiring machines that stay missing (2.21.0, FINAL; docs/CONNECTOR-ABSENCE-SPEC.md):
- Off unless the admin sets the connector's retire_missing to yes. Runs after a sync that read every device of
  that connector (reconcile.execute_sync), in a transaction of its own, under the reconcile lock.
- A candidate is on the list above and has been for retire_after_days more: the last sync that
  reported it is older than grace + retire_after_days.
- Only assets in use are retired. In stock, in repair, planned or ordered assets are left listed:
  a machine on a shelf is not expected to report.
- Never an asset with an open check-out, and never one another tool has listed within the grace
  period with activity in that period (synced_at and last_seen both inside it).
- If more candidates than max(RETIRE_FLOOR, RETIRE_SHARE of the assets this source holds) are due in
  one run, nothing is retired and the run says why, so a scope change at the source cannot retire
  an estate in one night.
- Retiring sets the lifecycle stage to retired and writes an audit entry per asset (actor
  connector:<kind>). Nothing is deleted. A retired machine the source reports again is only noted by
  the sync, as for any retired asset.
- Scope (#337): a sync that succeeds can still have seen less than before (Azure returns only the subscriptions the
  app registration can read, vCenter only the datacentres its account can list). The connector reports what it saw
  (Connector.scope_seen); reconcile keeps it (record_scope) and the retire step leaves alone a machine whose
  subscription or datacentre was not seen in the latest sync. With host import off, vCenter's ESXi hosts are not
  refreshed, so they are never retired either. Such machines stay on the "No longer in" list for a person to retire.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session

from app import constants
from app.connectors.base import retire_after_days, retire_missing
from app.models import AppSetting, Asset, AssetCheckout, Integration, IntegrationRun, SourceRecord, utcnow
from app.platform.services import audit
from app.register.services.assets import asset_snapshot


@dataclass(frozen=True)
class MissingMachine:
    asset: Asset
    last_seen: datetime          # when a sync of that source last reported it
    days_missing: int            # whole days since then


# The note a sync writes first on a run whose devices were all read and whose software was not (reconcile.run_sync).
# Named here so that only that sort of partial run counts: a file import also ends "partial" and lists no devices.
SOFTWARE_INCOMPLETE = "Software inventory incomplete."


def listing_read_clause():
    """SQL: the run read the source's device listing in full."""
    return or_(IntegrationRun.status == "ok",
               and_(IntegrationRun.status == "partial",
                    IntegrationRun.error.startswith(SOFTWARE_INCOMPLETE, autoescape=True)))


def listing_read(run: IntegrationRun) -> bool:
    """listing_read_clause() for a run already loaded."""
    return run.status == "ok" or (run.status == "partial" and (run.error or "").startswith(SOFTWARE_INCOMPLETE))


def last_successful_sync(db: Session, kind: str, integration_id: int | None = None) -> datetime | None:
    """When the latest sync of this connector (2.47.0: of this connection, when given) that read the device listing in
    full started, or None."""
    query = (db.query(func.max(IntegrationRun.started_at))
             .join(Integration, Integration.id == IntegrationRun.integration_id)
             .filter(Integration.kind == kind, listing_read_clause()))
    if integration_id is not None:
        query = query.filter(Integration.id == integration_id)
    return query.scalar()


def missing_from_source(db: Session, kind: str, grace_days: int, now: datetime | None = None,
                        integration_id: int | None = None) -> list[MissingMachine]:
    """Active assets the connector `kind` has not reported for more than `grace_days`, oldest first. With
    ``integration_id`` (2.47.0) only that connection's records and runs count, so one connection's successful sync
    never finds another connection's machines missing."""
    now = now or utcnow()
    query, _ = missing_query(db, kind, grace_days, now, integration_id)
    return [MissingMachine(asset=asset, last_seen=last, days_missing=max(0, (now - last).days))
            for asset, last in query.all()]


def missing_query(db: Session, kind: str, grace_days: int, now: datetime, integration_id: int | None):
    """The shared absence condition before an authorised reader narrows, counts or pages it."""
    # No observation can predate this boundary when no successful run exists.
    run_start = last_successful_sync(db, kind, integration_id) or datetime.min
    records = db.query(SourceRecord.asset_id, func.max(SourceRecord.synced_at).label("synced")).filter(
        SourceRecord.source == kind, SourceRecord.asset_id.isnot(None))
    if integration_id is not None:
        records = records.filter(SourceRecord.integration_id == integration_id)
    newest = records.group_by(SourceRecord.asset_id).subquery()
    cutoff = now - timedelta(days=max(1, int(grace_days)))
    rows = (
        db.query(Asset, newest.c.synced)
        .join(newest, newest.c.asset_id == Asset.id)
        .filter(newest.c.synced < run_start, newest.c.synced < cutoff,
                Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))
        .order_by(newest.c.synced.asc(), Asset.asset_tag.asc(), Asset.id)
    )
    return rows, newest.c.synced


def missing_since(db: Session, asset: Asset, kind: str, now: datetime | None = None) -> datetime | None:
    """missing_from_source() for one asset (2.12.0): when ``kind`` last listed it, if the asset would
    be on that list now, else None. The same rules, in a few statements whatever the estate's size.

    3.19.1 (#852): with several connections of the kind, the one that reported the asset last decides, by its own
    records, successful syncs and review period, so another connection's sync never makes this asset look missing. A
    record whose connection has gone belongs to none of them, as on the review page. The only connection of its kind
    also answers for records from before 2.47.0, which name no connection."""
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        return None
    from app.connectors.services import connections

    rows = connections.of_kind(db, kind)
    if not rows:
        return None
    seen: dict[int | None, datetime] = {
        ident: when for ident, when in db.query(SourceRecord.integration_id, func.max(SourceRecord.synced_at))
        .filter(SourceRecord.source == kind, SourceRecord.asset_id == asset.id)
        .group_by(SourceRecord.integration_id)}
    integration, scope = rows[0], None
    if len(rows) > 1:
        reporting = [row for row in rows if row.id in seen]
        if not reporting:
            return None
        integration = max(reporting, key=lambda row: (seen[row.id], row.id))
        scope = integration.id
        seen = {scope: seen[scope]}
    run_start = last_successful_sync(db, kind, scope)
    if run_start is None or not seen:
        return None
    synced = max(seen.values())
    cutoff = (now or utcnow()) - timedelta(days=max(1, grace_days_for(kind, integration.settings)))
    return None if synced >= run_start or synced >= cutoff else synced


def last_seen_by(db: Session, asset_id: int, kind: str) -> datetime | None:
    """When `kind` last reported this asset (newest of its records), or None."""
    return (
        db.query(func.max(func.coalesce(SourceRecord.last_seen, SourceRecord.synced_at)))
        .filter(SourceRecord.asset_id == asset_id, SourceRecord.source == kind)
        .scalar()
    )


# ---------------------------------------------------------------- retiring machines that stay missing
RETIRE_FLOOR = 10      # at most this many in one run, or
RETIRE_SHARE = 0.10    # this share of the assets the source holds, whichever is larger
RETIRE_STAGES = ("in_use",)
SOURCE_LABELS = {"vcenter": "vCenter", "configmgr": "Configuration Manager", "azure": "Azure"}


def grace_days_for(kind: str, settings: dict | None) -> int:
    """The connector's review period (its missing_after_days reader)."""
    from app.connectors.base import retire_after_days
    from app.platform import extensions

    reader = extensions.load().capability("connectors.missing_after_days")
    if callable(reader):
        return reader(kind, settings or {})
    return retire_after_days(settings or {})


@dataclass(frozen=True)
class RetireOutcome:
    retired: tuple[str, ...] = ()     # asset tags retired, oldest first
    held: str | None = None           # why nothing was retired although some were due
    out_of_scope: int = 0             # due machines left alone: their part of the source was not seen (#337)


def _scope_key(integration_id: int) -> str:
    return f"connector_scope.{integration_id}"


def record_scope(db: Session, integration_id: int, scope: dict | None) -> None:
    """Keep what the latest sync of this connection could see (Connector.scope_seen); None forgets it. Machine state,
    not a setting a person edits, so it is stored without an audit entry. Flushes; the caller commits."""
    key = _scope_key(integration_id)
    row = db.get(AppSetting, key)
    if scope is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(AppSetting(key=key, value=scope, updated_by="connector"))
    else:
        row.value, row.updated_at = scope, utcnow()
    db.flush()


def stored_scope(db: Session, integration_id: int) -> dict | None:
    row = db.get(AppSetting, _scope_key(integration_id))
    return row.value if row is not None and isinstance(row.value, dict) else None


def _scope_reason(kind: str, scope: dict | None, extra: dict) -> str | None:
    """Why a machine's record is out of the part of the source the latest sync saw, else None."""
    if scope is None:
        return None
    if kind == "azure" and "subscriptions" in scope:
        seen = scope["subscriptions"]
        if seen is None:
            return "Azure subscriptions could not be listed"
        sub = str(extra.get("subscription_id") or "").lower()
        if sub and sub not in seen:
            return "its subscription was not readable"
    if kind == "vcenter" and "datacenters" in scope:
        seen = scope["datacenters"]
        if seen is None:
            return "vCenter datacentres could not be listed"
        dc = extra.get("datacenter")
        if dc and dc not in seen:
            return "its datacentre was not listed"
    return None


def held_back(db: Session, integration: Integration, rows: list[MissingMachine]) -> dict[int, str]:
    """Asset id -> why, for listed machines the retire step must leave alone (#337): their subscription or datacentre
    was not seen in the latest sync, or they are vCenter ESXi hosts while host import is off. A machine with no
    recorded subscription or datacentre (a record written before scope was kept) is judged by the rest of the rules only."""
    kind, settings = integration.kind, integration.settings or {}
    scope = stored_scope(db, integration.id)
    skip_hosts = kind == "vcenter" and (settings.get("import_hosts") or "yes") == "no"
    skip_cloud = kind == "azure" and (settings.get("cloud_resources") or "no") == "no"
    ids = [row.asset.id for row in rows]
    if not ids or (scope is None and not skip_hosts and not skip_cloud):
        return {}
    held: dict[int, str] = {}
    records = (db.query(SourceRecord.asset_id, SourceRecord.payload)
               .filter(SourceRecord.asset_id.in_(ids), SourceRecord.source == kind,
                       SourceRecord.integration_id == integration.id))
    for asset_id, payload in records:
        raw_extra = payload.get("extra") if isinstance(payload, dict) else None
        extra = raw_extra if isinstance(raw_extra, dict) else {}
        if skip_hosts and extra.get("form") == "esxi_host":
            held[asset_id] = "ESXi hosts are not imported"
            continue
        if skip_cloud and extra.get("kind") in ("subscription", "resource_group", "resource"):
            held[asset_id] = "Azure cloud resources are not imported"
            continue
        reason = _scope_reason(kind, scope, extra)
        if reason:
            held.setdefault(asset_id, reason)
    return held


@dataclass(frozen=True)
class RetirePlan:
    due_on: datetime | None       # when the time rule is met (None when the asset is kept)
    kept: str | None              # why it is never retired while this holds, else None


def retire_plan(db: Session, kind: str, rows: list[MissingMachine], grace_days: int, after_days: int,
                now: datetime | None = None, integration_id: int | None = None) -> dict[int, RetirePlan]:
    """For each listed machine: when it is due, or why it is kept (for the list page and the step)."""
    now = now or utcnow()
    ids = [row.asset.id for row in rows]
    if not ids:
        return {}
    checked_out = {asset_id for (asset_id,) in db.query(AssetCheckout.asset_id)
                   .filter(AssetCheckout.asset_id.in_(ids), AssetCheckout.returned_at.is_(None))}
    recent = now - timedelta(days=max(1, int(grace_days)))
    # 2.47.0: with a connection, another connection of the same tool seeing it recently also keeps it.
    elsewhere = (SourceRecord.source != kind) if integration_id is None else \
        SourceRecord.integration_id.is_distinct_from(integration_id)
    seen_elsewhere = {asset_id for (asset_id,) in db.query(SourceRecord.asset_id)
                      .filter(SourceRecord.asset_id.in_(ids), elsewhere,
                              SourceRecord.synced_at >= recent,
                              func.coalesce(SourceRecord.last_seen, SourceRecord.synced_at) >= recent)
                      .distinct()}
    delay = timedelta(days=max(1, int(grace_days)) + max(1, int(after_days)))
    plan: dict[int, RetirePlan] = {}
    for row in rows:
        asset_id = row.asset.id
        if row.asset.lifecycle_stage not in RETIRE_STAGES:
            plan[asset_id] = RetirePlan(None, "Not in use")
        elif asset_id in checked_out:
            plan[asset_id] = RetirePlan(None, "Checked out")
        elif asset_id in seen_elsewhere:
            plan[asset_id] = RetirePlan(None, "Another tool still sees it")
        else:
            plan[asset_id] = RetirePlan(row.last_seen + delay, None)
    return plan


def due_for_retirement(db: Session, kind: str, grace_days: int, after_days: int,
                       now: datetime | None = None, integration_id: int | None = None) -> list[MissingMachine]:
    """Listed machines due to be retired by the rules above, oldest first (changes nothing)."""
    now = now or utcnow()
    rows = missing_from_source(db, kind, grace_days, now=now, integration_id=integration_id)
    plan = retire_plan(db, kind, rows, grace_days, after_days, now=now, integration_id=integration_id)
    return [row for row in rows if (due := plan[row.asset.id].due_on) is not None and due < now]


def retire_limit(db: Session, kind: str, integration_id: int | None = None) -> int:
    """The most assets one run may retire for this source: a tenth of what it holds now, at least ten.

    Only assets still in an active stage count. Records of retired, disposed or lost assets stay linked
    for the history, and counting them would let the limit grow past a tenth of the live estate.
    """
    query = (db.query(func.count(func.distinct(SourceRecord.asset_id)))
             .join(Asset, Asset.id == SourceRecord.asset_id)
             .filter(SourceRecord.source == kind, Asset.lifecycle_stage.notin_(constants.INACTIVE_STAGES)))
    if integration_id is not None:
        query = query.filter(SourceRecord.integration_id == integration_id)
    held = query.scalar() or 0
    return max(RETIRE_FLOOR, int(held * RETIRE_SHARE))


def retire_missing_machines(db: Session, integration: Integration, now: datetime | None = None) -> RetireOutcome:
    """Apply the connector's retire rule. Commits its own transaction; returns what it did."""
    kind = integration.kind
    settings = integration.settings or {}
    if kind not in SOURCE_LABELS or not retire_missing(settings):
        return RetireOutcome()
    from app.register.services import lifecycle

    lifecycle.set_actor(db, f"connector:{kind}")  # #201: the stage history says which connector retired it
    from app.connectors.reconcile import INTEGRATION_SYNC_LOCK_CLASS

    db.execute(
        text("SELECT pg_advisory_xact_lock(:c, :k)"),
        {"c": INTEGRATION_SYNC_LOCK_CLASS, "k": int(integration.id)},
    )
    now = now or utcnow()
    grace, after = grace_days_for(kind, settings), retire_after_days(settings)
    due = due_for_retirement(db, kind, grace, after, now=now, integration_id=integration.id)
    left = held_back(db, integration, due)
    if left:
        due = [row for row in due if row.asset.id not in left]
    if not due:
        db.commit()
        return RetireOutcome(out_of_scope=len(left))
    # Lock due Asset rows in strict ascending id order before retiring so concurrent syncs never deadlock.
    due_ids = sorted({row.asset.id for row in due})
    locked_assets = {
        a.id: a
        for a in db.query(Asset).filter(Asset.id.in_(due_ids)).order_by(Asset.id.asc()).with_for_update().populate_existing().all()
    }
    due = [row for row in due if (a := locked_assets.get(row.asset.id)) is not None and a.lifecycle_stage not in ("retired", "disposed", "lost")]
    if not due:
        db.commit()
        return RetireOutcome(out_of_scope=len(left))
    label = SOURCE_LABELS[kind]
    limit = retire_limit(db, kind, integration.id)
    if len(due) > limit:
        held = (f"Retiring held: {len(due)} machines are due, more than the {limit} one run may retire. "
                f"Check the {label} account still sees the whole estate, then retire them from No longer in {label}.")
        audit.record(db, f"connector:{kind}", "retire_held", "integration", integration.id, held[:500])
        db.commit()
        return RetireOutcome(held=held, out_of_scope=len(left))
    actor = f"connector:{kind}"
    for row in due:
        asset = row.asset
        old = asset_snapshot(asset)
        asset.lifecycle_stage = "retired"
        audit.record(db, actor, "retire", "asset", asset.id,
                     f"Retired {asset.asset_tag} ({asset.name}): not reported by {label} for {row.days_missing} days"[:500],
                     changes=audit.diff(old, asset_snapshot(asset)))
    db.commit()
    return RetireOutcome(retired=tuple(row.asset.asset_tag for row in due), out_of_scope=len(left))
