"""Vulnerability and end-of-life summary (2.11.0, FINAL): store and read the per-device counts.

Rules (26 and 27 Nov 2026; smaller points are design calls in docs/DEVICE-SECURITY-SPEC.md):
- The device page shows counts only: open vulnerabilities by severity from Tenable, and installed
  software past end of support from Defender, each with the time of the sync that produced them and a
  link out to the tool for the detail.
- Keep the latest counts and a dated history, one row per device per tool per sync, for trends later.
- Counts are written only by a successful sync (reconcile calls store() inside the sync's
  transaction, after the devices). A device the sync listed but the tool reported nothing for gets
  zeros, so "no open vulnerabilities" is shown as such. A device the sync did not list keeps its
  previous counts with their own time. A failure to fetch the counts never fails the sync; the run
  notes it and nothing is written.
- History older than HISTORY_DAYS is deleted when new history is written.
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime, timedelta

from sqlalchemy import delete, insert
from sqlalchemy.orm import Session

from app.connectors.base import SecurityCounts
from app.models import DeviceSecurity, DeviceSecurityHistory, SourceRecord, utcnow

SOURCES = ("tenable", "defender")
HISTORY_DAYS = 400
COUNT_FIELDS = tuple(f.name for f in fields(SecurityCounts))
# Links out for the detail. Defender's device inventory is https://security.microsoft.com/machines
# (Microsoft Learn, "Explore devices in the device inventory"); neither vendor documents a per-device
# page address, so the links open the tool and the page says to search for the device there.
LINKS = {"tenable": "https://cloud.tenable.com", "defender": "https://security.microsoft.com/machines"}
MAX_COUNT = 10_000_000


def _zero(source: str) -> SecurityCounts:
    if source == "tenable":
        return SecurityCounts(critical=0, high=0, medium=0, low=0)
    return SecurityCounts(eos=0, eos_upcoming=0, weaknesses=0)


def _clean(counts: SecurityCounts) -> dict:
    out = {}
    for name in COUNT_FIELDS:
        value = getattr(counts, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            value = None
        out[name] = None if value is None else min(value, MAX_COUNT)
    return out


def store(db: Session, source: str, counts: dict[str, SecurityCounts], listed_ids: set[str],
          now: datetime | None = None, integration_id: int | None = None) -> int:
    """Write the counts of one sync. ``listed_ids`` are the external ids this sync listed. Flushes.

    Returns the number of devices written. Only ids with a source record linked to an asset count. With
    ``integration_id`` (2.47.0) the ids are looked up among that connection's records only, so another connection of
    the same kind with the same ids (another tenant) is never written; an asset two connections of one tool both
    list keeps the counts of the last one to sync.
    """
    if source not in SOURCES:
        raise ValueError(source)
    now = now or utcnow()
    wanted = set(listed_ids)  # counts for devices this sync did not list are not written
    if not wanted:
        return 0
    asset_of: dict[str, int] = {}
    ids = sorted(wanted)
    for start in range(0, len(ids), 5000):
        batch = ids[start:start + 5000]
        query = db.query(SourceRecord.external_id, SourceRecord.asset_id).filter(
            SourceRecord.source == source, SourceRecord.external_id.in_(batch), SourceRecord.asset_id.isnot(None))
        if integration_id is not None:
            query = query.filter(SourceRecord.integration_id == integration_id)
        for external_id, asset_id in query.all():
            if asset_id is not None:
                asset_of[external_id] = asset_id
    per_asset: dict[int, dict] = {}
    for external_id in ids:
        asset_id = asset_of.get(external_id)
        if asset_id is None:
            continue
        values = _clean(counts.get(external_id) or _zero(source))
        if asset_id in per_asset:  # two records of one tool on one asset: add them up
            merged = per_asset[asset_id]
            for name in COUNT_FIELDS:
                if values[name] is not None:
                    merged[name] = (merged[name] or 0) + values[name]
        else:
            per_asset[asset_id] = values
    if not per_asset:
        return 0
    asset_ids = list(per_asset)
    db.execute(delete(DeviceSecurity).where(DeviceSecurity.source == source, DeviceSecurity.asset_id.in_(asset_ids)))
    rows = [{"asset_id": a, "source": source, "synced_at": now, **v} for a, v in per_asset.items()]
    db.execute(insert(DeviceSecurity), rows)
    db.execute(insert(DeviceSecurityHistory), rows)
    db.execute(delete(DeviceSecurityHistory).where(DeviceSecurityHistory.synced_at < now - timedelta(days=HISTORY_DAYS)))
    db.flush()
    return len(rows)


@dataclass(frozen=True)
class Summary:
    source: str
    synced_at: datetime
    counts: dict
    link: str

    @property
    def total_open(self) -> int:
        return sum(self.counts.get(k) or 0 for k in ("critical", "high", "medium", "low"))


def for_asset(db: Session, asset_id: int) -> dict[str, Summary]:
    """The latest counts per tool for one asset, keyed by source, in one statement."""
    rows = db.query(DeviceSecurity).filter(DeviceSecurity.asset_id == asset_id).all()
    return {r.source: Summary(r.source, r.synced_at, {n: getattr(r, n) for n in COUNT_FIELDS}, LINKS[r.source])
            for r in rows if r.source in LINKS}


@dataclass(frozen=True)
class Health:
    """The asset list's health mark (2.25.0): ``tone`` is a status (bad, warn, ok), ``text`` its words."""

    tone: str
    text: str


def health_for_assets(db: Session, asset_ids) -> dict[int, Health]:
    """Per asset id that a tool reported counts for: its health mark, in one statement for any number of ids.

    Critical when Tenable counts a critical vulnerability; Attention when it counts a high one or Defender counts
    installed software past end of support; Healthy otherwise. An asset no tool reported on has no entry, so the
    list shows nothing rather than a guess. Counts of tools whose connector was removed (sources not in LINKS)
    are ignored, as on the device page.
    """
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    rows = (db.query(DeviceSecurity.asset_id, DeviceSecurity.source, DeviceSecurity.critical,
                     DeviceSecurity.high, DeviceSecurity.eos)
            .filter(DeviceSecurity.asset_id.in_(ids)).all())
    worst: dict[int, int] = {}
    for asset_id, source, critical, high, eos in rows:
        if source not in LINKS:
            continue
        level = 2 if (critical or 0) > 0 else 1 if (high or 0) > 0 or (eos or 0) > 0 else 0
        worst[asset_id] = max(level, worst.get(asset_id, 0))
    marks = {2: Health("bad", "Critical"), 1: Health("warn", "Attention"), 0: Health("ok", "Healthy")}
    return {asset_id: marks[level] for asset_id, level in worst.items()}


def history(db: Session, asset_id: int, source: str, limit: int = 60) -> list[DeviceSecurityHistory]:
    """The asset's history for one tool, newest first."""
    return (db.query(DeviceSecurityHistory)
            .filter(DeviceSecurityHistory.asset_id == asset_id, DeviceSecurityHistory.source == source)
            .order_by(DeviceSecurityHistory.synced_at.desc()).limit(limit).all())
