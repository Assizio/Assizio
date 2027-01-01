"""Which tools see each asset (2.7.0, FINAL).

Rules (27 Nov 2026; the period is set per tool):
- An asset is "seen" by a tool when it has a source record from that connector which is not marked
  retired in the source (SourceRecord.retired_in_source) and which a successful sync listed within
  the tool's own period: the connector setting "Counts as seen for (days)" (seen_within_days,
  default 30, 1 to 365; connectors/base.py).
- The date that decides it is the time of the last sync that listed the asset (synced_at), the same
  date app/connectors/services/source_presence.py measures absence from. The tool's own last-activity date
  (SourceRecord.last_seen: Defender's lastSeen, Configuration Manager's last activity, Tenable's last
  scan) is shown beside it but never decides "seen". Pages say which date they show.
- Only successful syncs write synced_at (reconcile commits a run atomically), so a failed sync never
  makes an asset look seen or unseen.
- "Seen by" filters: every tool in `seen` must see the asset and no tool in `not_seen` may, so
  ?seen_by=vcenter&not_seen_by=tenable lists what vCenter sees and Tenable does not. A tool may be
  named in either list whether or not it is switched on; a tool that is not set up sees nothing.
- Lists and exports ignore an unknown tool name, as they ignore other unknown filter values; the API
  answers 400 naming the parameter (parse(strict=True)).
- From 2.15.0 the list, the export and the API filter through app/register/services/asset_filters.py, which calls
  parse_tools() and apply_tools() here; nothing else calls them. seen_clause() and the read functions stay.
- 2.39.0 (docs/FILTER-BUILDER-SPEC.md, design call 9): seen_by_any names tools of which any one must see the
  asset ("Seen by is" in the filter builder, where several values in one filter match any of them). seen_by and
  not_seen_by keep their meaning: every tool under seen_by, and none under not_seen_by.

Every query here uses bound parameters and a fixed shape: for_assets() is two statements however many
assets it is given.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select
from sqlalchemy.orm import Query, Session

from app import constants
from app.connectors.base import seen_within_days
from app.models import Asset, Integration, SourceRecord, utcnow

SEEN_PARAM = "seen_by"
NOT_SEEN_PARAM = "not_seen_by"
EXPECTED_PARAM = "expected_only"
SEEN_ANY_PARAM = "seen_by_any"  # 2.39.0
# Short names for page headings and filter labels (app/reporting/routes/reports.py keeps the same set).
TOOL_LABELS = {
    "defender": "Defender", "intune": "Intune", "tenable": "Tenable", "snow": "Snow", "vcenter": "vCenter",
    "configmgr": "Configuration Manager", "azure": "Azure", "aws": "AWS",
    "jamf": "Jamf Pro", "fleetdm": "FleetDM", "crowdstrike": "CrowdStrike Falcon",
}

STATE_SEEN = "seen"            # listed by a sync within the tool's period
STATE_NOT_RECENT = "not_recent"  # listed before, but not within the period
STATE_RETIRED = "retired"      # the tool lists it only as retired, terminated or inactive
STATE_NEVER = "never"          # the tool is set up but has no record of this asset
STATE_LABELS = {
    STATE_SEEN: "Seen",
    STATE_NOT_RECENT: "Not seen recently",
    STATE_RETIRED: "Reported as retired by the tool",
    STATE_NEVER: "Never seen",
}


# ------------------------------------------------------------------ periods
def periods(db: Session, company_id: int | None = None) -> dict[str, int]:
    """Each connector kind's \"seen\" period in days (the default for a tool that is not set up)."""
    query = db.query(Integration.kind, Integration.settings)
    if company_id is not None:
        query = query.filter(Integration.company_id == company_id)
    # The comparison is per kind. Prefer an enabled connection and resolve ties in a stable order.
    stored = {kind: settings for kind, settings in query.order_by(Integration.enabled, Integration.id)}
    return {kind: seen_within_days(stored.get(kind)) for kind in constants.CONNECTOR_KINDS}


def cutoff(period_days: int, now: datetime | None = None) -> datetime:
    """The oldest last-listed time that still counts as seen for a period."""
    return (now or utcnow()) - timedelta(days=period_days)


# ------------------------------------------------------------------ filters
@dataclass(frozen=True)
class ToolFilter:
    """The tools an asset must be seen by, and the tools it must not be seen by."""

    seen: tuple[str, ...] = ()
    not_seen: tuple[str, ...] = ()
    seen_any: tuple[str, ...] = ()  # 2.39.0: any one of these sees the asset
    # Request context only. Never save a person's company or a fixed clock in a shared filter.
    company_id: int | None = None
    compared_at: datetime | None = None
    empty_scope: bool = False
    expected_only: bool = False

    def __bool__(self) -> bool:
        return bool(self.seen or self.not_seen or self.seen_any)

    def query_pairs(self) -> list[tuple[str, str]]:
        """The filter as repeated query-string pairs, for pager and export links (seen_by_any after the 2.38.0 pairs)."""
        pairs = ([(SEEN_PARAM, k) for k in self.seen] + [(NOT_SEEN_PARAM, k) for k in self.not_seen]
                 + [(SEEN_ANY_PARAM, k) for k in self.seen_any])
        if self.expected_only:
            pairs.append((EXPECTED_PARAM, "1"))
        return pairs

    def describe(self) -> str:
        """Plain words for the page, such as \"Seen by vCenter; not seen by Tenable\"."""
        parts = []
        if self.seen:
            parts.append("Seen by " + " and ".join(TOOL_LABELS[k] for k in self.seen))
        if self.seen_any:
            parts.append(("seen by " if parts else "Seen by ") + " or ".join(TOOL_LABELS[k] for k in self.seen_any))
        if self.not_seen:
            parts.append("not seen by " + " or ".join(TOOL_LABELS[k] for k in self.not_seen))
        text = "; ".join(parts)
        return text[:1].upper() + text[1:]


def _values(params: object, name: str) -> list[str]:
    """Every value of a query parameter, from Starlette QueryParams or a plain mapping."""
    getlist = getattr(params, "getlist", None)
    if callable(getlist):
        raw = getlist(name)
    else:
        value = (params or {}).get(name) if isinstance(params, Mapping) else None
        raw = value if isinstance(value, (list, tuple)) else ([] if value in (None, "") else [value])
    return [str(v).strip() for v in raw if str(v).strip()]


def parse_tools(params: object, strict: bool = False) -> ToolFilter:
    """The seen_by / not_seen_by filter from a request's parameters.

    Unknown tool names are dropped, or raise ValueError naming the parameter when ``strict`` (API).
    Duplicates go, and the order follows constants.CONNECTOR_KINDS.
    """
    chosen: dict[str, set[str]] = {}
    for name in (SEEN_PARAM, NOT_SEEN_PARAM):
        picked: set[str] = set()
        for value in _values(params, name):
            if value in constants.CONNECTOR_KINDS:
                picked.add(value)
            elif strict:
                raise ValueError(f"Unknown {name}: {value[:40]}")
        chosen[name] = picked
    if strict and chosen[SEEN_PARAM] & chosen[NOT_SEEN_PARAM]:
        both = sorted(chosen[SEEN_PARAM] & chosen[NOT_SEEN_PARAM])[0]
        raise ValueError(f"{SEEN_PARAM} and {NOT_SEEN_PARAM} both name {both}")
    # 2.39.0: checked after the 2.38.0 parameters, so a query with a bad old parameter keeps its old message.
    picked_any: set[str] = set()
    for value in _values(params, SEEN_ANY_PARAM):
        if value in constants.CONNECTOR_KINDS:
            picked_any.add(value)
        elif strict:
            raise ValueError(f"Unknown {SEEN_ANY_PARAM}: {value[:40]}")
    expected = _values(params, EXPECTED_PARAM)
    if strict and expected and (expected != ["1"] or not chosen[NOT_SEEN_PARAM]):
        raise ValueError("expected_only=1 requires a Not seen by tool.")
    order = constants.CONNECTOR_KINDS
    return ToolFilter(seen=tuple(k for k in order if k in chosen[SEEN_PARAM]),
                      not_seen=tuple(k for k in order if k in chosen[NOT_SEEN_PARAM]),
                      seen_any=tuple(k for k in order if k in picked_any),
                      expected_only=expected == ["1"] and bool(chosen[NOT_SEEN_PARAM]))


# 3.11.0 (#521 Slice 2B): records a tool keeps for things that are not machines (Azure subscriptions, resource groups
# and cloud resources, app/connectors/azure.py), told apart by their external id. They are never a machine sighting,
# so a Key Vault never shows as a coverage gap for an endpoint tool.
NON_DEVICE_PREFIXES = {"azure": ("sub:", "rg:", "res:")}


def same_company(company_id):
    """A retained record can lack a connection. A linked connection must match the asset's company and kind."""
    linked = select(Integration.id).where(
        Integration.id == SourceRecord.integration_id, Integration.kind == SourceRecord.source,
        Integration.company_id == company_id,
    ).correlate(SourceRecord, Asset)
    return or_(SourceRecord.integration_id.is_(None), exists(linked))


def device_record():
    """Exclude non-device objects from a connector's device evidence."""
    return and_(*(or_(SourceRecord.source != kind, ~SourceRecord.external_id.startswith(prefix, autoescape=True))
                  for kind, prefixes in NON_DEVICE_PREFIXES.items() for prefix in prefixes))


def seen_clause(kind: str, since: datetime) -> ColumnElement[bool]:
    """True for assets with a record from ``kind``, not retired there, listed at or after ``since``."""
    return exists(
        select(SourceRecord.id).where(
            SourceRecord.asset_id == Asset.id,
            SourceRecord.source == kind,
            same_company(Asset.company_id),
            SourceRecord.retired_in_source.is_(False),
            SourceRecord.synced_at >= since,
            *(~SourceRecord.external_id.startswith(prefix, autoescape=True)
              for prefix in NON_DEVICE_PREFIXES.get(kind, ())),
        )
    )


def apply_tools(query: Query, flt: ToolFilter, db: Session, now: datetime | None = None) -> Query:
    """``query`` (over Asset) narrowed by the filter, each tool measured against its own period."""
    if not flt:
        return query
    if flt.empty_scope:
        return query.filter(False)
    now = flt.compared_at or now or utcnow()
    if flt.company_id is not None:
        query = query.filter(Asset.company_id == flt.company_id)
    days = periods(db, flt.company_id)
    for kind in flt.seen:
        query = query.filter(seen_clause(kind, cutoff(days[kind], now)))
    for kind in flt.not_seen:
        query = query.filter(~seen_clause(kind, cutoff(days[kind], now)))
        if flt.expected_only:
            from app.platform import extensions
            from app.reporting.services.applicability import outside_scope

            exclude_fn = extensions.load().capability("coverage.expected_only_exclude_clause")
            exclude_cl = exclude_fn(db, kind, now) if callable(exclude_fn) else None
            query = query.filter(~(exclude_cl if exclude_cl is not None else outside_scope(db, kind)))
    if flt.seen_any:
        query = query.filter(or_(*(seen_clause(kind, cutoff(days[kind], now)) for kind in flt.seen_any)))
    return query


# ------------------------------------------------------------------ reading
@dataclass(frozen=True)
class Sighting:
    """What one tool's records say about one asset."""

    kind: str
    label: str
    state: str
    listed_at: datetime | None     # newest synced_at of its records that are not retired
    activity_at: datetime | None   # newest last-activity date the tool reported
    period_days: int
    records: int

    @property
    def seen(self) -> bool:
        return self.state == STATE_SEEN

    @property
    def state_label(self) -> str:
        return STATE_LABELS[self.state]


def _state(listed_at: datetime | None, records: int, period_days: int, now: datetime) -> str:
    if records == 0:
        return STATE_NEVER
    if listed_at is None:
        return STATE_RETIRED
    return STATE_SEEN if listed_at >= cutoff(period_days, now) else STATE_NOT_RECENT


def for_assets(db: Session, asset_ids: Iterable[int], now: datetime | None = None, *,
               company_id: int | None = None) -> dict[int, dict[str, Sighting]]:
    """Per asset id, per tool with at least one record: its Sighting. Two statements for any number of ids."""
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    now = now or utcnow()
    days = periods(db, company_id)
    live = SourceRecord.retired_in_source.is_(False)
    rows = (
        db.query(
            SourceRecord.asset_id,
            SourceRecord.source,
            func.max(case((live, SourceRecord.synced_at), else_=None)),
            func.max(SourceRecord.last_seen),
            func.count(SourceRecord.id),
        )
        .join(Asset, Asset.id == SourceRecord.asset_id)
        .filter(SourceRecord.asset_id.in_(ids), SourceRecord.source.in_(constants.CONNECTOR_KINDS),
                same_company(Asset.company_id), device_record(),
                Asset.company_id == company_id if company_id is not None else True)
        .group_by(SourceRecord.asset_id, SourceRecord.source)
        .all()
    )
    result: dict[int, dict[str, Sighting]] = {}
    for asset_id, kind, listed_at, activity_at, count in rows:
        if asset_id is None:
            continue
        result.setdefault(asset_id, {})[kind] = Sighting(
            kind=kind, label=TOOL_LABELS[kind], state=_state(listed_at, count, days[kind], now),
            listed_at=listed_at, activity_at=activity_at, period_days=days[kind], records=count,
        )
    return result


def seen_kinds(sightings: Mapping[str, Sighting]) -> list[str]:
    """The tools that see the asset, in constants.CONNECTOR_KINDS order."""
    return [k for k in constants.CONNECTOR_KINDS if k in sightings and sightings[k].seen]


def active_kinds_for_assets(db: Session, asset_ids: Iterable[int], now: datetime | None = None) -> dict[int, list[str]]:
    """Per asset id: connector kinds (in constants.CONNECTOR_KINDS order) that have a single live, same-company
    device record with both a recent sync (synced_at) AND recent device activity (last_seen) within that tool's
    window (#127). Used by automatic owner confirmations so a stolen or offline device that a tool merely keeps
    listing is not confirmed."""
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    now = now or utcnow()
    by_company: dict[int, list[int]] = {}
    for asset_id, company_id in db.query(Asset.id, Asset.company_id).filter(Asset.id.in_(ids)).all():
        by_company.setdefault(company_id, []).append(asset_id)
    found: dict[int, set[str]] = {}
    for company_id, comp_ids in by_company.items():
        days = periods(db, company_id)
        kind_clauses = [
            and_(
                SourceRecord.source == kind,
                SourceRecord.synced_at >= cutoff(days[kind], now),
                SourceRecord.last_seen.is_not(None),
                SourceRecord.last_seen >= cutoff(days[kind], now),
            )
            for kind in constants.CONNECTOR_KINDS
        ]
        rows = (
            db.query(SourceRecord.asset_id, SourceRecord.source)
            .distinct()
            .join(Asset, Asset.id == SourceRecord.asset_id)
            .filter(
                SourceRecord.asset_id.in_(comp_ids),
                Asset.company_id == company_id,
                SourceRecord.retired_in_source.is_(False),
                same_company(Asset.company_id),
                device_record(),
                or_(*kind_clauses),
            )
            .all()
        )
        for asset_id, kind in rows:
            if asset_id is not None:
                found.setdefault(asset_id, set()).add(kind)
    return {
        asset_id: [k for k in constants.CONNECTOR_KINDS if k in kinds]
        for asset_id, kinds in found.items()
    }


@dataclass(frozen=True)
class ToolRow:
    """One line of the asset page's \"Seen by\" table."""

    sighting: Sighting
    configured: bool   # an integration row exists for the tool
    enabled: bool      # and it is switched on
    # DDR-025: False when the tool does not apply to this kind of device (Intune on a server or virtual machine,
    # Defender on a record that is not a device): reporting/services/applicability, the coverage reports' own rule.
    expected: bool = True

    @property
    def counts(self) -> bool:
        """Whether the row is one of the tools this asset should be seen by."""
        return self.enabled and self.expected


def asset_rows(db: Session, asset_id: int, now: datetime | None = None, *,
               company_id: int | None = None) -> list[ToolRow]:
    """The asset page's table: every tool that is set up or has a record of the asset."""
    now = now or utcnow()
    found = for_assets(db, [asset_id], now, company_id=company_id).get(asset_id, {})
    query = db.query(Integration)
    if company_id is not None:
        query = query.filter(Integration.company_id == company_id)
    integrations = {i.kind: i for i in query.order_by(Integration.enabled, Integration.id)}
    off = not_a_device(db, db.query(Asset.category).filter(Asset.id == asset_id).scalar())
    rows: list[ToolRow] = []
    for kind in constants.CONNECTOR_KINDS:
        integration = integrations.get(kind)
        if kind not in found and integration is None:
            continue
        sighting = found.get(kind) or Sighting(
            kind=kind, label=TOOL_LABELS[kind], state=STATE_NEVER, listed_at=None, activity_at=None,
            period_days=seen_within_days(integration.settings if integration else None), records=0,
        )
        rows.append(ToolRow(sighting=sighting, configured=integration is not None,
                            enabled=bool(integration is not None and integration.enabled),
                            expected=not off and not _outside_scope(db, asset_id, kind)))
    return rows


def not_a_device(db: Session, category: str | None) -> bool:
    """Positive evidence that no device tool applies: a built-in category that is not a device, such as a SaaS
    service, a certificate or a record (#628 recheck). Every tool in constants.CONNECTOR_KINDS reports devices.
    Custom categories stay in scope, as in the coverage reports (reporting/services/applicability)."""
    if not category or category in constants.DEVICE_CATEGORIES:
        return False
    from app.register.services import categories

    entry = categories.registry(db).entries.get(category)
    return bool(entry is not None and entry.built_in)


def _outside_scope(db: Session, asset_id: int, kind: str) -> bool:
    """Positive evidence that ``kind`` does not apply to the asset, by the coverage reports' rule."""
    from app.reporting.services.applicability import RULES, outside_scope

    if kind not in RULES:
        return False
    return db.query(Asset.id).filter(Asset.id == asset_id, outside_scope(db, kind)).first() is not None


def filter_choices() -> list[tuple[str, str]]:
    """(kind, label) for the filter controls, in constants.CONNECTOR_KINDS order."""
    return [(kind, TOOL_LABELS[kind]) for kind in constants.CONNECTOR_KINDS]


# ------------------------------------------------------------------ first-sync connector gating (#697)
COMPLETED_RUN_STATUSES = ("ok", "partial")


def synced_connector_first_dates_by_company(
    db: Session,
    company_id: int | None = None,
) -> dict[tuple[int, str], datetime]:
    """Return {(company_id, kind): earliest_completed_sync_at} for enabled connectors that have completed at least
    one successful or partial sync (#697).

    Reads both ``Integration.first_synced_at`` (persisted across run pruning) and completed ``IntegrationRun`` rows
    so connectors enabled but never successfully synced are excluded from coverage gap judging.
    """
    from app.models import IntegrationRun

    run_first = (
        select(
            IntegrationRun.integration_id.label("integration_id"),
            func.min(func.coalesce(IntegrationRun.finished_at, IntegrationRun.started_at)).label("run_first_at"),
        )
        .where(IntegrationRun.status.in_(COMPLETED_RUN_STATUSES))
        .group_by(IntegrationRun.integration_id)
        .subquery()
    )
    query = (
        select(
            Integration.company_id,
            Integration.kind,
            Integration.first_synced_at,
            run_first.c.run_first_at,
            case((Integration.last_status.in_(COMPLETED_RUN_STATUSES), Integration.last_run_at), else_=None),
        )
        .outerjoin(run_first, run_first.c.integration_id == Integration.id)
        .where(
            Integration.enabled.is_(True),
            or_(
                Integration.first_synced_at.isnot(None),
                run_first.c.run_first_at.isnot(None),
                and_(Integration.last_status.in_(COMPLETED_RUN_STATUSES), Integration.last_run_at.isnot(None)),
            ),
        )
    )
    if company_id is not None:
        query = query.where(Integration.company_id == company_id)

    earliest: dict[tuple[int, str], datetime] = {}
    for cid, kind, stored_at, run_at, last_ok_at in db.execute(query).all():
        candidates = [ts for ts in (stored_at, run_at, last_ok_at) if ts is not None]
        if not candidates:
            continue
        first_at = min(candidates)
        key = (int(cid), str(kind))
        prev = earliest.get(key)
        if prev is None or first_at < prev:
            earliest[key] = first_at
    return earliest


def synced_connector_first_dates(db: Session, company_id: int | None = None) -> dict[str, datetime]:
    """Return {kind: earliest_completed_sync_at} for enabled connectors that have completed at least one sync (#697)."""
    by_company = synced_connector_first_dates_by_company(db, company_id=company_id)
    out: dict[str, datetime] = {}
    for (_cid, kind), ts in by_company.items():
        prev = out.get(kind)
        if prev is None or ts < prev:
            out[kind] = ts
    return out


def synced_enabled_tools(db: Session, company_id: int | None = None) -> list[str]:
    """Enabled connector kinds that have completed at least one sync, in ``constants.CONNECTOR_KINDS`` order (#697)."""
    ready = synced_connector_first_dates(db, company_id=company_id)
    return [kind for kind in constants.CONNECTOR_KINDS if kind in ready]
