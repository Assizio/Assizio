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
    SoftwareDecision,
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


def unapproved_titles(db: Session, company_id: int | None = None) -> frozenset[str]:
    """Titles the register refused: a denied SoftwareDecision, and no approved one for the same title."""
    q = db.query(SoftwareDecision.title, SoftwareDecision.decision).filter(
        SoftwareDecision.title.is_not(None),
        SoftwareDecision.needs_review.is_(False),
    )
    if company_id is not None:
        q = q.filter(SoftwareDecision.company_id == company_id)
    rows = q.all()
    approved = {_title(name) for name, decision in rows if decision == "approved"}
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
    if integration_id is not None:
        db.execute(delete(DeviceSoftwarePosture).where(
            DeviceSoftwarePosture.integration_id == integration_id,
            DeviceSoftwarePosture.asset_id.in_(asset_ids),
        ))
        # Retire any pre-0008 legacy NULL row for these assets so multi-instance sums never double-count.
        db.execute(delete(DeviceSoftwarePosture).where(
            DeviceSoftwarePosture.source_system == source,
            DeviceSoftwarePosture.integration_id.is_(None),
            DeviceSoftwarePosture.asset_id.in_(asset_ids),
        ))
    else:
        db.execute(delete(DeviceSoftwarePosture).where(
            DeviceSoftwarePosture.source_system == source,
            DeviceSoftwarePosture.integration_id.is_(None),
            DeviceSoftwarePosture.asset_id.in_(asset_ids),
        ))
    rows = [{
        "asset_id": asset_id,
        "integration_id": integration_id,
        "source_system": source,
        "last_synced_at": now,
        "sync_status": "active",
        **v,
    } for asset_id, v in per_asset.items()]
    db.execute(insert(DeviceSoftwarePosture), rows)
    db.execute(insert(DeviceSoftwarePostureHistory),
               [{k: row[k] for k in ("company_id", "asset_id", "integration_id", "source_system",
                                     "last_synced_at", *COUNT_FIELDS)}
                for row in rows])
    if mark_missing:
        hist_conds = [
            DeviceSoftwarePostureHistory.source_system == source,
            DeviceSoftwarePostureHistory.last_synced_at < now - timedelta(days=HISTORY_DAYS),
        ]
        if integration_id is not None:
            hist_conds.append(DeviceSoftwarePostureHistory.integration_id == integration_id)
        else:
            hist_conds.append(DeviceSoftwarePostureHistory.integration_id.is_(None))
        db.execute(delete(DeviceSoftwarePostureHistory).where(*hist_conds))
    db.flush()
    return len(rows)


def _mark_stale(db: Session, source: str, integration_id: int | None, listed_assets: set[int]) -> None:
    """This tool's rows for assets of this connection that the sync did not list keep their counts, marked stale."""
    records = db.query(SourceRecord.asset_id).filter(SourceRecord.source == source, SourceRecord.asset_id.isnot(None))
    if integration_id is not None:
        records = records.filter(SourceRecord.integration_id == integration_id)
    missing = sorted({asset_id for (asset_id,) in records.distinct().all()} - listed_assets)
    for start in range(0, len(missing), 5000):
        conds = [DeviceSoftwarePosture.asset_id.in_(missing[start:start + 5000])]
        if integration_id is not None:
            conds.append(DeviceSoftwarePosture.integration_id == integration_id)
        else:
            conds.extend([
                DeviceSoftwarePosture.source_system == source,
                DeviceSoftwarePosture.integration_id.is_(None),
            ])
        db.execute(update(DeviceSoftwarePosture).where(*conds).values(sync_status="stale"))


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
    """The latest rollup per tool for one asset, in its own company, from tools whose manifest still provides it.
    Aggregates safely across multiple connector instances of the same tool kind (Wave 11)."""
    kinds = set(providers())
    rows = (db.query(DeviceSoftwarePosture)
            .filter(DeviceSoftwarePosture.asset_id == asset.id, DeviceSoftwarePosture.company_id == asset.company_id)
            .order_by(DeviceSoftwarePosture.source_system, DeviceSoftwarePosture.id).all())
    by_source: dict[str, list[DeviceSoftwarePosture]] = {}
    for r in rows:
        if r.source_system in kinds:
            by_source.setdefault(r.source_system, []).append(r)
    out: list[Summary] = []
    for source, group in by_source.items():
        if len(group) == 1:
            r = group[0]
            out.append(Summary(
                source, label(source), r.last_synced_at,
                {name: getattr(r, name) for name in COUNT_FIELDS},
                clean_top(r.top_risky_software), _https(r.external_url), r.sync_status == "stale",
            ))
            continue
        merged_counts: dict[str, int | None] = {name: None for name in COUNT_FIELDS}
        latest_sync = group[0].last_synced_at
        active_link: str | None = None
        fallback_link: str | None = None
        any_stale = False
        per_instance_risky: list[list[dict]] = []
        for r in group:
            if r.last_synced_at > latest_sync:
                latest_sync = r.last_synced_at
            is_stale = r.sync_status == "stale"
            if is_stale:
                any_stale = True
            href = _https(r.external_url)
            if href:
                if not is_stale and active_link is None:
                    active_link = href
                elif fallback_link is None:
                    fallback_link = href
            for name in COUNT_FIELDS:
                val = getattr(r, name)
                if val is not None:
                    merged_counts[name] = min(MAX_COUNT, (merged_counts[name] or 0) + val)
            per_instance_risky.append(clean_top(r.top_risky_software))
        # Interleave and deduplicate top_risky across instances so one instance cannot starve another.
        deduped_risky: list[dict] = []
        seen_keys: set[tuple[str, str, str]] = set()
        max_len = max((len(items) for items in per_instance_risky), default=0)
        for idx in range(max_len):
            for items in per_instance_risky:
                if idx >= len(items):
                    continue
                entry = items[idx]
                key = (_title(entry.get("name")), (entry.get("version") or "").lower(), (entry.get("reason") or "").lower())
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                deduped_risky.append(entry)
                if len(deduped_risky) == MAX_TOP_RISKY:
                    break
            if len(deduped_risky) == MAX_TOP_RISKY:
                break
        out.append(Summary(
            source, label(source), latest_sync, merged_counts, deduped_risky, active_link or fallback_link, any_stale,
        ))
    return out


def device_links(db: Session, asset: Asset, summaries: list[Summary] | None = None) -> list[tuple[str, str]]:
    """Links per tool (or per connection when several connections of one tool see this asset) for software or
    security detail, from the rollup's own link or the connector's device_link hook."""
    order = link_sources()
    per_kind: dict[str, list[tuple[str, str]]] = {kind: [] for kind in order}
    seen_urls: dict[str, set[str]] = {kind: set() for kind in order}

    # First collect posture rows (preferring active over stale) along with their connection names.
    posture_rows = (
        db.query(DeviceSoftwarePosture.source_system, DeviceSoftwarePosture.external_url,
                 DeviceSoftwarePosture.sync_status, Integration.name)
        .outerjoin(Integration, Integration.id == DeviceSoftwarePosture.integration_id)
        .filter(DeviceSoftwarePosture.asset_id == asset.id, DeviceSoftwarePosture.company_id == asset.company_id)
        .order_by(DeviceSoftwarePosture.sync_status, DeviceSoftwarePosture.id)
        .all()
    )
    for kind, raw_url, _sync_status, conn_name in posture_rows:
        if kind not in per_kind:
            continue
        href = _https(raw_url)
        if href and href not in seen_urls[kind]:
            seen_urls[kind].add(href)
            per_kind[kind].append((conn_name or label(kind), href))

    for summary in summaries if summaries is not None else for_asset(db, asset):
        if summary.source in per_kind and summary.link and summary.link not in seen_urls[summary.source]:
            seen_urls[summary.source].add(summary.link)
            per_kind[summary.source].append((label(summary.source), summary.link))

    records = (db.query(SourceRecord.source, SourceRecord.external_id, Integration.settings, Integration.name)
               .join(Integration, Integration.id == SourceRecord.integration_id)
               .filter(SourceRecord.asset_id == asset.id, SourceRecord.source.in_(order),
                       Integration.company_id == asset.company_id)
               .order_by(SourceRecord.id).all())
    for kind, external_id, settings, conn_name in records:
        try:
            href = registry.get_connector_class(kind).device_link(settings or {}, external_id)
        except ValueError:
            continue
        if _https(href) and href not in seen_urls[kind]:
            seen_urls[kind].add(href)
            per_kind[kind].append((conn_name or label(kind), href))

    out: list[tuple[str, str]] = []
    for kind in order:
        items = per_kind[kind]
        if len(items) == 1:
            out.append((label(kind), items[0][1]))
        else:
            for conn_name, href in items:
                out.append((conn_name, href))
    return out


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
