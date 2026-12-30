"""Endpoint software posture (3.10.0, #520 Slice 1C): store and read the per-device software rollup. A thin mirror.

The same rules as app/connectors/services/device_security.py, for software instead of vulnerabilities:
- The register keeps per device and tool only counts (installed titles, titles past end of support, titles the
  register refused), at most MAX_TOP_RISKY risky titles for triage and links to the device's full software list in the
  tool. Never a per-title catalogue, licence metering or patch work: the detail stays in the tool.
- Which tools take part comes only from each connector's manifest (app/connectors/base.py ConnectorCapabilities):
  a tool whose ``provides`` holds "software_posture" writes rollups, and the asset page links to the tools that provide
  "software_posture" or "security_posture". No vendor is named here.
- Rollups are written only by a successful sync (reconcile calls store() inside the sync's transaction). A device the
  sync listed but reported nothing for gets zeros. A device the sync did not list keeps its last rollup, marked
  ``stale``. A failure to fetch the rollups never fails the sync.
- Every row carries the asset's company (``company_id``), so two companies never share or overwrite one.
- History older than HISTORY_DAYS is deleted when new history is written.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import delete, insert, update
from sqlalchemy.orm import Session

from app import constants
from app.connectors import registry
from app.connectors.base import SoftwarePosture
from app.models import (
    Asset,
    DeviceSoftwarePosture,
    DeviceSoftwarePostureHistory,
    Integration,
    SoftwareRequest,
    SourceRecord,
    utcnow,
)

CAPABILITY = "software_posture"
LINK_CAPABILITIES = frozenset({"software_posture", "security_posture"})
MAX_TOP_RISKY = 10
HISTORY_DAYS = 400
MAX_COUNT = 10_000_000
COUNT_FIELDS = ("installed_app_count", "eos_software_count", "unapproved_software_count")
_LIMITS = {"name": 200, "version": 100, "reason": 200, "source": 20}


# ------------------------------------------------------------------ which tools take part (manifests only)
def providers(kinds=constants.CONNECTOR_KINDS) -> tuple[str, ...]:
    """The connector kinds whose manifest provides software posture, in ``kinds`` order."""
    return tuple(kind for kind in kinds if CAPABILITY in registry.capabilities(kind).provides)


def link_sources(kinds=constants.CONNECTOR_KINDS) -> tuple[str, ...]:
    """The kinds the asset page offers a link to for software or security detail, in ``kinds`` order."""
    return tuple(kind for kind in kinds if registry.capabilities(kind).provides & LINK_CAPABILITIES)


def label(kind: str) -> str:
    from app.connectors.services import sightings

    return sightings.TOOL_LABELS.get(kind) or registry.label(kind)


def _title(value: str | None) -> str:
    return " ".join((value or "").split()).lower()


def unapproved_titles(db: Session) -> frozenset[str]:
    """Titles the register refused: a denied software request, and no approved one for the same title."""
    rows = db.query(SoftwareRequest.application_name, SoftwareRequest.decision).filter(
        SoftwareRequest.decision.isnot(None)).all()
    approved = {_title(name) for name, decision in rows if decision in constants.APPROVED_DECISIONS}
    return frozenset(_title(name) for name, decision in rows if decision == "denied" and _title(name)) - approved


# ------------------------------------------------------------------ cleaning what a tool sent
def _count(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, MAX_COUNT)


def _https(value) -> str | None:
    if not isinstance(value, str) or len(value) > 500:
        return None
    parsed = urlparse(value)
    return value if parsed.scheme == "https" and parsed.hostname else None


def clean_top(items) -> list[dict]:
    """At most MAX_TOP_RISKY entries of {name, version, reason, source}, strings cut to fit; others dropped."""
    out: list[dict] = []
    for item in items if isinstance(items, (list, tuple)) else ():
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            continue
        entry = {}
        for key, limit in _LIMITS.items():
            value = item.get(key)
            entry[key] = value.strip()[:limit] if isinstance(value, str) and value.strip() else None
        out.append(entry)
        if len(out) == MAX_TOP_RISKY:
            break
    return out


def _clean(source: str, posture: SoftwarePosture | None) -> dict:
    posture = posture or SoftwarePosture(installed_app_count=0, eos_software_count=0, unapproved_software_count=0)
    values = {name: _count(getattr(posture, name)) for name in COUNT_FIELDS}
    link = _https(posture.link)
    values["top_risky_software"] = clean_top(posture.top_risky)
    values["external_url"] = link
    values["source_links"] = {source: link} if link else {}
    return values


# ------------------------------------------------------------------ store
def store(db: Session, source: str, postures: dict[str, SoftwarePosture], listed_ids: set[str],
          now: datetime | None = None, integration_id: int | None = None, *, mark_missing: bool = True) -> int:
    """Write the rollups of one sync. ``listed_ids`` are the external ids this sync listed (and not retired). Flushes.

    Returns the number of devices written. Only ids with a source record linked to an asset count; with
    ``integration_id`` only that connection's records, so another connection of the same tool is never written. Rows
    of this tool for devices of the same connection that the sync did not list are marked stale, never deleted."""
    if CAPABILITY not in registry.capabilities(source).provides:
        raise ValueError(f"{source} does not provide {CAPABILITY}")
    now = now or utcnow()
    wanted = sorted(set(listed_ids))
    found: dict[str, tuple[int, int]] = {}  # external id -> (asset id, company id)
    for start in range(0, len(wanted), 5000):
        batch = wanted[start:start + 5000]
        query = (db.query(SourceRecord.external_id, SourceRecord.asset_id, Asset.company_id)
                 .join(Asset, Asset.id == SourceRecord.asset_id)
                 .filter(SourceRecord.source == source, SourceRecord.external_id.in_(batch)))
        if integration_id is not None:
            query = query.filter(SourceRecord.integration_id == integration_id)
        for external_id, asset_id, company_id in query.all():
            found[external_id] = (asset_id, company_id)
    per_asset: dict[int, dict] = {}
    for external_id in wanted:
        if external_id not in found:
            continue
        asset_id, company_id = found[external_id]
        values = _clean(source, postures.get(external_id))
        merged = per_asset.get(asset_id)
        if merged is None:  # the first record of the tool on this asset
            per_asset[asset_id] = {"company_id": company_id, "external_id": external_id[:200], **values}
            continue
        for name in COUNT_FIELDS:  # two records of one tool on one asset: add them up
            if values[name] is not None:
                merged[name] = (merged[name] or 0) + values[name]
        merged["top_risky_software"] = clean_top(merged["top_risky_software"] + values["top_risky_software"])
    if mark_missing:
        _mark_stale(db, source, integration_id, {asset_id for asset_id, _company in found.values()})
    if not per_asset:
        db.flush()
        return 0
    asset_ids = list(per_asset)
    db.execute(delete(DeviceSoftwarePosture).where(DeviceSoftwarePosture.source_system == source,
                                                   DeviceSoftwarePosture.asset_id.in_(asset_ids)))
    rows = [{"asset_id": asset_id, "source_system": source, "last_synced_at": now, "sync_status": "active", **v}
            for asset_id, v in per_asset.items()]
    db.execute(insert(DeviceSoftwarePosture), rows)
    db.execute(insert(DeviceSoftwarePostureHistory),
               [{k: row[k] for k in ("company_id", "asset_id", "source_system", "last_synced_at", *COUNT_FIELDS)}
                for row in rows])
    if mark_missing:
        db.execute(delete(DeviceSoftwarePostureHistory).where(
            DeviceSoftwarePostureHistory.source_system == source,
            DeviceSoftwarePostureHistory.last_synced_at < now - timedelta(days=HISTORY_DAYS)))
    db.flush()
    return len(rows)


def _mark_stale(db: Session, source: str, integration_id: int | None, listed_assets: set[int]) -> None:
    """This tool's rows for assets of this connection that the sync did not list keep their counts, marked stale."""
    records = db.query(SourceRecord.asset_id).filter(SourceRecord.source == source, SourceRecord.asset_id.isnot(None))
    if integration_id is not None:
        records = records.filter(SourceRecord.integration_id == integration_id)
    missing = sorted({asset_id for (asset_id,) in records.distinct().all()} - listed_assets)
    for start in range(0, len(missing), 5000):
        db.execute(update(DeviceSoftwarePosture)
                   .where(DeviceSoftwarePosture.source_system == source,
                          DeviceSoftwarePosture.asset_id.in_(missing[start:start + 5000]))
                   .values(sync_status="stale"))


# ------------------------------------------------------------------ read
@dataclass(frozen=True)
class Summary:
    source: str
    label: str
    synced_at: datetime
    counts: dict
    top_risky: list
    link: str | None
    stale: bool


@dataclass
class Card:
    """What the asset page's Endpoint software and posture card shows."""

    summaries: list[Summary] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # (tool label, address), one per tool

    @property
    def shown(self) -> bool:
        return bool(self.summaries or self.links)

    @property
    def top_risky(self) -> list[dict]:
        merged = [item for summary in self.summaries for item in (summary.top_risky or ())]
        return merged[:MAX_TOP_RISKY]


def for_asset(db: Session, asset: Asset) -> list[Summary]:
    """The latest rollup per tool for one asset, in its own company, from tools whose manifest still provides it."""
    kinds = set(providers())
    rows = (db.query(DeviceSoftwarePosture)
            .filter(DeviceSoftwarePosture.asset_id == asset.id, DeviceSoftwarePosture.company_id == asset.company_id)
            .order_by(DeviceSoftwarePosture.source_system).all())
    return [Summary(r.source_system, label(r.source_system), r.last_synced_at,
                    {name: getattr(r, name) for name in COUNT_FIELDS}, clean_top(r.top_risky_software),
                    _https(r.external_url), r.sync_status == "stale")
            for r in rows if r.source_system in kinds]


def device_links(db: Session, asset: Asset, summaries: list[Summary] | None = None) -> list[tuple[str, str]]:
    """One link per tool that sees this asset and provides software or security detail, from the rollup's own link
    or the connector's device_link hook with its connection's settings."""
    order = link_sources()
    links: dict[str, str] = {}
    for summary in summaries if summaries is not None else for_asset(db, asset):
        if summary.link:
            links.setdefault(summary.source, summary.link)
    records = (db.query(SourceRecord.source, SourceRecord.external_id, Integration.settings)
               .join(Integration, Integration.id == SourceRecord.integration_id)
               .filter(SourceRecord.asset_id == asset.id, SourceRecord.source.in_(order),
                       Integration.company_id == asset.company_id)
               .order_by(SourceRecord.id).all())
    for kind, external_id, settings in records:
        if kind in links:
            continue
        try:
            href = registry.get_connector_class(kind).device_link(settings or {}, external_id)
        except ValueError:
            continue
        if _https(href):
            links[kind] = href
    return [(label(kind), links[kind]) for kind in order if kind in links]


def _from_security(security: dict, have: set[str]) -> list[Summary]:
    """Until a tool's first rollup arrives, its end-of-support count from device_security (2.11.0) stands in, so an
    upgraded register keeps showing what it showed before. Only for tools whose manifest provides software posture."""
    out = []
    for kind in providers():
        summary = security.get(kind)
        if kind in have or summary is None or summary.counts.get("eos") is None:
            continue
        out.append(Summary(kind, label(kind), summary.synced_at,
                           {"installed_app_count": None, "eos_software_count": summary.counts.get("eos"),
                            "unapproved_software_count": None}, [], None, not getattr(summary, "is_verified", True)))
    return out


def card(db: Session, asset: Asset, security: dict | None = None) -> Card:
    """The card's rollups and links. ``security`` is device_security.for_asset() of the same asset, when read."""
    summaries = for_asset(db, asset)
    summaries += _from_security(security or {}, {s.source for s in summaries})
    return Card(summaries=summaries, links=device_links(db, asset, summaries))
