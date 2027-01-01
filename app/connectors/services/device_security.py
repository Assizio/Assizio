"""Vulnerability and end-of-life summary with three-valued evidence states (#115, #166).

Rules:
- The device page shows counts only: open vulnerabilities by severity from Tenable, and installed
  software past end of support from Defender, each with the sync time, last verified measurement
  date, evidence state, and a link out to the tool for detail.
- Three-valued evidence states (``STATES``):
  - ``measured``: device appeared in a complete export with >=1 reported finding.
  - ``measured_zero``: device appeared explicitly in a complete export with 0 findings.
  - ``missing_row``: device was listed in the connector inventory but absent from the sparse
    security/vulnerability export (e.g. Tenable's 30-day export). Prior valid dated counts are
    preserved rather than overwritten with fake zeros; never treated as Healthy.
  - ``incomplete_import``: security export failed, timed out, or was partial/incomplete. Prior
    valid dated counts are preserved; auto-closure of open findings is blocked.
  - ``stale_observation``: latest verified measurement is older than ``STALE_OBSERVATION_DAYS``
    (30 days); never treated as Healthy and blocks auto-closure.
- Writes use batched PostgreSQL ``ON CONFLICT DO UPDATE`` upserts (``UPSERT_BATCH_SIZE``) instead
  of deleting and re-inserting the whole estate (#166), using scalar reads to avoid ORM
  identity-map staleness within a single transaction.
- History older than ``HISTORY_DAYS`` is deleted when new history is written.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, fields
from datetime import datetime, timedelta

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.connectors.base import SecurityCounts
from app.models import DeviceSecurity, DeviceSecurityHistory, SourceRecord, utcnow

SOURCES = ("tenable", "defender")
HISTORY_DAYS = 400
STALE_OBSERVATION_DAYS = 30
UPSERT_BATCH_SIZE = 1000
COUNT_FIELDS = tuple(f.name for f in fields(SecurityCounts))
# Links out for the detail. Defender's device inventory is https://security.microsoft.com/machines
# (Microsoft Learn, "Explore devices in the device inventory"); neither vendor documents a per-device
# page address, so the links open the tool and the page says to search for the device there.
LINKS = {"tenable": "https://cloud.tenable.com", "defender": "https://security.microsoft.com/machines"}
MAX_COUNT = 10_000_000

# Explicit three-valued evidence states (#115)
STATE_MEASURED = "measured"
STATE_MEASURED_ZERO = "measured_zero"
STATE_MISSING_ROW = "missing_row"
STATE_INCOMPLETE_IMPORT = "incomplete_import"
STATE_STALE_OBSERVATION = "stale_observation"
STATES = (
    STATE_MEASURED,
    STATE_MEASURED_ZERO,
    STATE_MISSING_ROW,
    STATE_INCOMPLETE_IMPORT,
    STATE_STALE_OBSERVATION,
)
UNVERIFIED_STATES = frozenset({STATE_MISSING_ROW, STATE_INCOMPLETE_IMPORT, STATE_STALE_OBSERVATION})
UNVERIFIED_RANK = {
    STATE_INCOMPLETE_IMPORT: 3,
    STATE_MISSING_ROW: 2,
    STATE_STALE_OBSERVATION: 1,
}
STATE_LABELS = {
    STATE_MEASURED: "Measured",
    STATE_MEASURED_ZERO: "Measured zero",
    STATE_MISSING_ROW: "Not in recent export",
    STATE_INCOMPLETE_IMPORT: "Incomplete import",
    STATE_STALE_OBSERVATION: "Stale observation",
}
STATE_TONES = {
    STATE_MEASURED: "ok",
    STATE_MEASURED_ZERO: "ok",
    STATE_MISSING_ROW: "warn",
    STATE_INCOMPLETE_IMPORT: "warn",
    STATE_STALE_OBSERVATION: "muted",
}


def _empty_counts() -> dict[str, int | None]:
    return {name: None for name in COUNT_FIELDS}


def _clean(counts: SecurityCounts) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for name in COUNT_FIELDS:
        value = getattr(counts, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            value = None
        out[name] = None if value is None else min(value, MAX_COUNT)
    return out


def _max_opt(a: int | None, b: int | None) -> int | None:
    if a is not None and b is not None:
        return a if a >= b else b
    return a if a is not None else b


def _has_any_count(values: dict[str, int | None]) -> bool:
    return any(v is not None for v in values.values())


def _is_all_zero(source: str, values: dict[str, int | None]) -> bool:
    present = [v for v in values.values() if v is not None]
    if not present or not all(v == 0 for v in present):
        return False
    # Defender per-machine fallback leaves eos=None while weaknesses=0 (#536): do not claim EOS is measured_zero.
    if source == "defender" and values.get("eos") is None:
        return False
    return True


def effective_state(
    stored_state: str | None,
    synced_at: datetime | None,
    last_measured_at: datetime | None,
    now: datetime | None = None,
) -> str:
    """Resolve the live evidence state, promoting aged measurements past ``STALE_OBSERVATION_DAYS`` to
    ``stale_observation`` without mutating stored rows (#115)."""
    state = stored_state if stored_state in STATES else STATE_MEASURED
    if state in UNVERIFIED_STATES:
        return state
    ref = last_measured_at or synced_at
    if ref is not None and ((now or utcnow()) - ref) > timedelta(days=STALE_OBSERVATION_DAYS):
        return STATE_STALE_OBSERVATION
    return state


def _load_existing_scalars(
    db: Session,
    source: str,
    asset_ids: list[int],
    integration_id: int | None = None,
) -> dict[int, tuple[datetime, datetime | None, str, dict[str, int | None]]]:
    """Load existing ``device_security`` rows for one connection (or legacy NULL-integration rows) as plain scalars."""
    cols = [
        DeviceSecurity.asset_id,
        DeviceSecurity.synced_at,
        DeviceSecurity.last_measured_at,
        DeviceSecurity.evidence_state,
        *(getattr(DeviceSecurity, n) for n in COUNT_FIELDS),
    ]
    out: dict[int, tuple[datetime, datetime | None, str, dict[str, int | None]]] = {}
    for start in range(0, len(asset_ids), 5000):
        batch = asset_ids[start:start + 5000]
        conds = [DeviceSecurity.source == source, DeviceSecurity.asset_id.in_(batch)]
        if integration_id is not None:
            conds.append(DeviceSecurity.integration_id == integration_id)
        else:
            conds.append(DeviceSecurity.integration_id.is_(None))
        for row in db.execute(select(*cols).where(*conds)).all():
            aid = int(row[0])
            synced_at = row[1]
            last_measured = row[2]
            prev_state = str(row[3] or STATE_MEASURED)
            counts = {name: row[4 + i] for i, name in enumerate(COUNT_FIELDS)}
            out[aid] = (synced_at, last_measured, prev_state, counts)
    return out


def store(
    db: Session,
    source: str,
    counts: dict[str, SecurityCounts],
    listed_ids: set[str],
    now: datetime | None = None,
    integration_id: int | None = None,
    *,
    complete: bool = True,
) -> int:
    """Upsert per-device security counts in batches with explicit three-valued evidence states (#115, #166).

    - Listed devices present in ``counts`` with at least one valid count in a complete sync are stored
      with ``measured`` or ``measured_zero`` and ``last_measured_at = now``.
    - Listed devices ABSENT from ``counts`` (or with all-NULL counts, or with any co-linked record
      absent from ``counts``) are NEVER overwritten with fake zeros: existing dated counts and
      ``last_measured_at`` are preserved with ``evidence_state = missing_row`` (or ``incomplete_import``
      when ``complete=False``); never-measured devices keep NULL counts.
    - When ``complete=False``, prior valid counts and ``last_measured_at`` are always preserved so a
      partial/truncated sync cannot zero out or falsely refresh an asset's measurements.
    - With ``integration_id`` (2.47.0), external ids are looked up only among that connection's
      records so another tenant's matching ids are never written.
    Flushes; returns the number of assets written.
    """
    if source not in SOURCES:
        raise ValueError(source)
    now = now or utcnow()
    wanted = set(listed_ids)  # counts for devices this sync did not list are not written
    if not wanted:
        return 0

    # 1. Resolve external_id -> asset_id in batches, scoped by integration_id when given
    asset_of: dict[str, int] = {}
    ids = sorted(wanted)
    for start in range(0, len(ids), 5000):
        batch = ids[start:start + 5000]
        query = db.query(SourceRecord.external_id, SourceRecord.asset_id).filter(
            SourceRecord.source == source,
            SourceRecord.external_id.in_(batch),
            SourceRecord.asset_id.isnot(None),
        )
        if integration_id is not None:
            query = query.filter(SourceRecord.integration_id == integration_id)
        for external_id, asset_id in query.all():
            if asset_id is not None:
                asset_of[external_id] = int(asset_id)

    # 2. Group external_ids per asset, tracking both measured values and any absent/empty records
    per_asset_measured: dict[int, dict[str, int | None]] = {}
    assets_with_missing: set[int] = set()
    listed_assets: set[int] = set()
    for external_id in ids:
        asset_id = asset_of.get(external_id)
        if asset_id is None:
            continue
        listed_assets.add(asset_id)
        raw_counts = counts.get(external_id)
        if raw_counts is None:
            assets_with_missing.add(asset_id)
            continue
        values = _clean(raw_counts)
        if not _has_any_count(values):
            assets_with_missing.add(asset_id)
            continue
        if asset_id in per_asset_measured:  # two records of one tool on one asset: add them up
            merged = per_asset_measured[asset_id]
            for name in COUNT_FIELDS:
                val = values[name]
                if val is not None:
                    merged[name] = (merged[name] or 0) + val
        else:
            per_asset_measured[asset_id] = values

    if not listed_assets:
        return 0

    # 3. Load existing DeviceSecurity scalar rows for any asset that might need preservation
    if not complete:
        need_existing = sorted(listed_assets)
    else:
        need_existing = sorted((listed_assets - set(per_asset_measured)) | assets_with_missing)
    existing_by_asset = _load_existing_scalars(db, source, need_existing, integration_id=integration_id) if need_existing else {}

    # 4. Build upsert rows in deterministic asset_id order
    rows: list[dict] = []
    for asset_id in sorted(listed_assets):
        measured = per_asset_measured.get(asset_id)
        has_missing = asset_id in assets_with_missing
        prev = existing_by_asset.get(asset_id)

        if not complete:
            # Partial / failed sync: preserve prior valid counts & last_measured_at whenever they exist.
            if prev is not None:
                prev_synced, prev_measured, prev_state, prev_counts = prev
                last_measured = prev_measured or (
                    prev_synced if prev_state not in UNVERIFIED_STATES and _has_any_count(prev_counts) else None
                )
                stored_counts = prev_counts
            elif measured is not None:
                stored_counts = measured
                last_measured = None
            else:
                stored_counts = _empty_counts()
                last_measured = None
            rows.append({
                "asset_id": asset_id,
                "integration_id": integration_id,
                "source": source,
                "synced_at": now,
                "evidence_state": STATE_INCOMPLETE_IMPORT,
                "last_measured_at": last_measured,
                **stored_counts,
            })
        elif measured is not None and not has_missing:
            # Complete sync and every listed record of this asset reported valid counts
            state = STATE_MEASURED_ZERO if _is_all_zero(source, measured) else STATE_MEASURED
            rows.append({
                "asset_id": asset_id,
                "integration_id": integration_id,
                "source": source,
                "synced_at": now,
                "evidence_state": state,
                "last_measured_at": now,
                **measured,
            })
        else:
            # At least one listed record of this asset was absent from the sparse export -> missing_row.
            # Preserve prior valid counts/timestamp (or take max with any partial record counts so
            # a co-linked zero record can never erase prior findings on an absent record).
            if prev is not None:
                prev_synced, prev_measured, prev_state, prev_counts = prev
                if measured is not None:
                    preserved = {name: _max_opt(prev_counts[name], measured[name]) for name in COUNT_FIELDS}
                else:
                    preserved = prev_counts
                last_measured = prev_measured or (
                    prev_synced if prev_state not in UNVERIFIED_STATES and _has_any_count(prev_counts) else None
                )
            elif measured is not None:
                preserved = measured
                last_measured = now
            else:
                preserved = _empty_counts()
                last_measured = None
            rows.append({
                "asset_id": asset_id,
                "integration_id": integration_id,
                "source": source,
                "synced_at": now,
                "evidence_state": STATE_MISSING_ROW,
                "last_measured_at": last_measured,
                **preserved,
            })

    # 5. Batched PostgreSQL ON CONFLICT DO UPDATE upserts + batched history writes (#166, Wave 11 multi-connector)
    for start in range(0, len(rows), UPSERT_BATCH_SIZE):
        batch_rows = rows[start:start + UPSERT_BATCH_SIZE]
        stmt = pg_insert(DeviceSecurity).values(batch_rows)
        update_cols = {
            "source": stmt.excluded.source,
            "synced_at": stmt.excluded.synced_at,
            "evidence_state": stmt.excluded.evidence_state,
            "last_measured_at": stmt.excluded.last_measured_at,
            **{name: getattr(stmt.excluded, name) for name in COUNT_FIELDS},
        }
        if integration_id is not None:
            stmt = stmt.on_conflict_do_update(
                index_elements=["asset_id", "integration_id"],
                index_where=DeviceSecurity.integration_id.is_not(None),
                set_=update_cols,
            )
        else:
            stmt = stmt.on_conflict_do_update(
                index_elements=["asset_id", "source"],
                index_where=DeviceSecurity.integration_id.is_(None),
                set_=update_cols,
            )
        db.execute(stmt)
        db.execute(insert(DeviceSecurityHistory), batch_rows)
        if integration_id is not None:
            # Retire any pre-0008 legacy NULL row for these assets so multi-instance sums never double-count.
            batch_asset_ids = [r["asset_id"] for r in batch_rows]
            db.execute(
                delete(DeviceSecurity).where(
                    DeviceSecurity.asset_id.in_(batch_asset_ids),
                    DeviceSecurity.source == source,
                    DeviceSecurity.integration_id.is_(None),
                )
            )

    db.execute(delete(DeviceSecurityHistory).where(DeviceSecurityHistory.synced_at < now - timedelta(days=HISTORY_DAYS)))
    db.flush()
    return len(rows)


def mark_incomplete(
    db: Session,
    source: str,
    listed_ids: set[str],
    now: datetime | None = None,
    integration_id: int | None = None,
) -> int:
    """Record ``incomplete_import`` for listed devices when a security export failed or was partial (#115).

    Preserves all prior valid dated counts without overwriting them with zeros.
    """
    return store(db, source, {}, listed_ids, now=now, integration_id=integration_id, complete=False)


@dataclass(frozen=True)
class Summary:
    source: str
    synced_at: datetime
    counts: dict[str, int | None]
    link: str
    evidence_state: str = STATE_MEASURED
    last_measured_at: datetime | None = None

    @property
    def total_open(self) -> int:
        return sum(self.counts.get(k) or 0 for k in ("critical", "high", "medium", "low"))

    @property
    def is_verified(self) -> bool:
        return self.evidence_state not in UNVERIFIED_STATES

    @property
    def has_counts(self) -> bool:
        return any(v is not None for v in self.counts.values())

    @property
    def state_label(self) -> str:
        return STATE_LABELS.get(self.evidence_state, "Unknown")

    @property
    def state_tone(self) -> str:
        return STATE_TONES.get(self.evidence_state, "muted")


def for_asset(db: Session, asset_id: int, now: datetime | None = None) -> dict[str, Summary]:
    """The latest counts and effective evidence state per tool for one asset, keyed by source, in one statement.
    Aggregates safely across multiple connector instances of the same source kind (Wave 11)."""
    now = now or utcnow()
    cols = [
        DeviceSecurity.source,
        DeviceSecurity.synced_at,
        DeviceSecurity.evidence_state,
        DeviceSecurity.last_measured_at,
        *(getattr(DeviceSecurity, n) for n in COUNT_FIELDS),
    ]
    rows = db.execute(select(*cols).where(DeviceSecurity.asset_id == int(asset_id))).all()
    grouped: dict[str, list[tuple[datetime, str, datetime | None, dict[str, int | None]]]] = defaultdict(list)
    for row in rows:
        source = str(row[0])
        if source not in LINKS:
            continue
        synced_at, stored_state, last_measured = row[1], row[2], row[3]
        counts = {name: row[4 + i] for i, name in enumerate(COUNT_FIELDS)}
        state = effective_state(stored_state, synced_at, last_measured, now=now)
        grouped[source].append((synced_at, state, last_measured, counts))

    out: dict[str, Summary] = {}
    for source, items in grouped.items():
        if len(items) == 1:
            synced_at, state, last_measured, counts = items[0]
            out[source] = Summary(
                source=source,
                synced_at=synced_at,
                counts=counts,
                link=LINKS[source],
                evidence_state=state,
                last_measured_at=last_measured,
            )
            continue
        merged_counts: dict[str, int | None] = {name: None for name in COUNT_FIELDS}
        latest_sync = items[0][0]
        latest_measured: datetime | None = None
        oldest_unverified_measured: datetime | None = None
        worst_unverified: str | None = None
        all_measured_zero = True
        for synced_at, state, last_measured, counts in items:
            if synced_at > latest_sync:
                latest_sync = synced_at
            if last_measured is not None and (latest_measured is None or last_measured > latest_measured):
                latest_measured = last_measured
            if state != STATE_MEASURED_ZERO:
                all_measured_zero = False
            if state in UNVERIFIED_STATES:
                if worst_unverified is None or UNVERIFIED_RANK[state] > UNVERIFIED_RANK[worst_unverified]:
                    worst_unverified = state
                if last_measured is not None and (
                    oldest_unverified_measured is None or last_measured < oldest_unverified_measured
                ):
                    oldest_unverified_measured = last_measured
            for name in COUNT_FIELDS:
                val = counts[name]
                if val is not None:
                    merged_counts[name] = min(MAX_COUNT, (merged_counts[name] or 0) + val)
        if worst_unverified is not None:
            combined_state = worst_unverified
            combined_measured = oldest_unverified_measured
        elif all_measured_zero:
            combined_state = STATE_MEASURED_ZERO
            combined_measured = latest_measured
        else:
            combined_state = STATE_MEASURED
            combined_measured = latest_measured
        out[source] = Summary(
            source=source,
            synced_at=latest_sync,
            counts=merged_counts,
            link=LINKS[source],
            evidence_state=combined_state,
            last_measured_at=combined_measured,
        )
    return out


@dataclass(frozen=True)
class Health:
    """The asset list's health mark (2.25.0, updated for #115): ``tone`` is bad/warn/ok/muted, ``text`` its words."""

    tone: str
    text: str


def health_for_assets(db: Session, asset_ids: Iterable[int], now: datetime | None = None) -> dict[int, Health]:
    """Per asset id, one statement for counts plus one for Falcon when present (#115).

    Tracks verified and unverified severity per source so a freshly verified Critical from one tool is
    never mislabelled as Unverified because another tool is stale, while unverified sources never show
    as Healthy.
    """
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    from app.models import Asset, Integration

    now = now or utcnow()
    # Moving an asset or connection must not reveal another company's sensor status.
    scoped = select(Integration.id).join(Asset, Asset.company_id == Integration.company_id).where(
        Integration.id == DeviceSecurity.integration_id, Integration.kind == DeviceSecurity.source,
        Asset.id == DeviceSecurity.asset_id, Integration.enabled.is_(True),
    ).correlate(DeviceSecurity).exists()
    rows = db.execute(
        select(
            DeviceSecurity.asset_id,
            DeviceSecurity.source,
            DeviceSecurity.integration_id,
            DeviceSecurity.critical,
            DeviceSecurity.high,
            DeviceSecurity.eos,
            DeviceSecurity.evidence_state,
            DeviceSecurity.synced_at,
            DeviceSecurity.last_measured_at,
        ).where(DeviceSecurity.asset_id.in_(ids), (DeviceSecurity.source != "crowdstrike") | scoped)
    ).all()
    seen_assets: set[int] = set()
    verified_sev: dict[int, int] = {}
    unverified_sev: dict[int, int] = {}
    unverified_state: dict[int, str] = {}
    sensors: dict[int, set[int]] = defaultdict(set)
    for asset_id, source, iid, critical, high, eos, stored_state, synced_at, last_measured_at in rows:
        if source == "crowdstrike" and iid is not None:
            sensors[asset_id].add(iid)
            continue
        if source not in LINKS:
            continue
        aid = int(asset_id)
        seen_assets.add(aid)
        level = 2 if (critical or 0) > 0 else 1 if (high or 0) > 0 or (eos or 0) > 0 else 0
        state = effective_state(stored_state, synced_at, last_measured_at, now=now)
        if state in UNVERIFIED_STATES:
            unverified_sev[aid] = max(level, unverified_sev.get(aid, 0))
            prev = unverified_state.get(aid)
            if prev is None or UNVERIFIED_RANK[state] > UNVERIFIED_RANK[prev]:
                unverified_state[aid] = state
        else:
            verified_sev[aid] = max(level, verified_sev.get(aid, 0))

    out: dict[int, Health] = {}
    for aid in seen_assets:
        v_sev = verified_sev.get(aid, 0)
        u_sev = unverified_sev.get(aid, 0)
        bad_state = unverified_state.get(aid)
        if v_sev == 2:
            out[aid] = Health("bad", "Critical")
        elif u_sev == 2:
            out[aid] = Health("bad", "Unverified · Critical")
        elif v_sev == 1:
            out[aid] = Health("warn", "Attention")
        elif u_sev == 1:
            out[aid] = Health("warn", "Unverified · Attention")
        elif bad_state == STATE_INCOMPLETE_IMPORT:
            out[aid] = Health("warn", "Incomplete import")
        elif bad_state == STATE_MISSING_ROW:
            out[aid] = Health("warn", "Not in recent export")
        elif bad_state == STATE_STALE_OBSERVATION:
            out[aid] = Health("muted", "Stale evidence")
        else:
            out[aid] = Health("ok", "Healthy")
    if sensors:
        from app.platform import extensions

        sensor_health = extensions.load().capability("connectors.falcon_health")
        if callable(sensor_health):
            for aid, problem in sensor_health(db, sensors, now).items():
                if aid not in out or problem.tone == "warn" and out[aid].tone in ("ok", "muted"):
                    out[aid] = problem
    return out


def unverified_by_asset(
    db: Session,
    asset_ids: Iterable[int],
    *,
    now: datetime | None = None,
) -> dict[int, dict[str, str]]:
    """Batch-load ``{asset_id: {source: unverified_state}}`` for all unverified ``DeviceSecurity`` rows
    among ``asset_ids`` in one statement (#115). Used by ``suggestion_inbox`` to avoid N+1 queries."""
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    now = now or utcnow()
    rows = db.execute(
        select(
            DeviceSecurity.asset_id,
            DeviceSecurity.source,
            DeviceSecurity.evidence_state,
            DeviceSecurity.synced_at,
            DeviceSecurity.last_measured_at,
        ).where(DeviceSecurity.asset_id.in_(ids))
    ).all()
    out: dict[int, dict[str, str]] = defaultdict(dict)
    for asset_id, source, stored_state, synced_at, last_measured_at in rows:
        if source not in LINKS:
            continue
        state = effective_state(stored_state, synced_at, last_measured_at, now=now)
        if state in UNVERIFIED_STATES:
            aid = int(asset_id)
            src = str(source)
            prev = out[aid].get(src)
            if prev is None or UNVERIFIED_RANK[state] > UNVERIFIED_RANK[prev]:
                out[aid][src] = state
    return dict(out)


def has_unverified_evidence(
    db: Session,
    asset_id: int,
    *,
    sources: Iterable[str] | None = None,
    now: datetime | None = None,
) -> str | None:
    """Return the worst unverified evidence state for ``asset_id`` (or None when all relevant rows are verified fresh)."""
    by_source = unverified_by_asset(db, [asset_id], now=now).get(int(asset_id), {})
    chosen = {s for s in sources if s in SOURCES} if sources is not None else None
    worst: str | None = None
    for src, state in by_source.items():
        if chosen is not None and src not in chosen:
            continue
        if worst is None or UNVERIFIED_RANK[state] > UNVERIFIED_RANK[worst]:
            worst = state
    return worst


def history(
    db: Session,
    asset_id: int,
    source: str,
    limit: int = 60,
    integration_id: int | None = None,
) -> list[DeviceSecurityHistory]:
    """The asset's history for one tool (optionally scoped to one connector instance), newest first."""
    query = db.query(DeviceSecurityHistory).filter(
        DeviceSecurityHistory.asset_id == asset_id,
        DeviceSecurityHistory.source == source,
    )
    if integration_id is not None:
        query = query.filter(DeviceSecurityHistory.integration_id == integration_id)
    return query.order_by(DeviceSecurityHistory.synced_at.desc()).limit(limit).all()


def store_sensor_states(
    db: Session,
    *,
    company_id: int,
    integration_id: int,
    observed_at: datetime,
    states: dict[int, tuple[str, datetime | None]],
    partial: bool,
) -> None:
    """Record verified sensor observations in the existing security ledger without inventing any counts.

    Sensor facts are kept by the Intelligence connector. This ledger records only the
    evidence state and the date of the last complete contact. A protective control
    can be measured and reported as failing. A measurement never means 'healthy'.
    """
    from sqlalchemy import func, update

    from app.connectors.base import ConnectorError
    from app.models import Asset, Integration

    source = "crowdstrike"
    invalid = "The sensor observations no longer match this connection."
    if not states or not db.scalar(select(Integration.id).where(
        Integration.id == integration_id, Integration.company_id == company_id,
        Integration.kind == source, Integration.enabled.is_(True),
    )):
        raise ConnectorError(invalid)
    ids = sorted(states)
    table = DeviceSecurity.__table__.c
    for start in range(0, len(ids), UPSERT_BATCH_SIZE):
        batch = ids[start:start + UPSERT_BATCH_SIZE]
        if db.scalar(select(func.count(Asset.id)).where(Asset.company_id == company_id, Asset.id.in_(batch))) != len(batch):
            raise ConnectorError(invalid)
        rows = []
        for aid in batch:
            state, measured = states[aid]
            if (state not in (STATE_MEASURED, STATE_STALE_OBSERVATION, STATE_INCOMPLETE_IMPORT)
                    or partial and state != STATE_INCOMPLETE_IMPORT
                    or (state == STATE_INCOMPLETE_IMPORT) != (measured is None)
                    or measured and measured > observed_at):
                raise ConnectorError(invalid)
            rows.append(dict(asset_id=aid, source=source, integration_id=integration_id, synced_at=observed_at,
                             evidence_state=state, last_measured_at=measured))
        stmt = pg_insert(DeviceSecurity).values(rows)
        changed = db.execute(stmt.on_conflict_do_update(
            index_elements=["asset_id", "integration_id"],
            index_where=DeviceSecurity.integration_id.is_not(None),
            set_={"synced_at": observed_at, "evidence_state": stmt.excluded.evidence_state,
                  "last_measured_at": func.coalesce(stmt.excluded.last_measured_at, table.last_measured_at),
                  **_empty_counts()},
            where=(table.source == source) & (table.synced_at < observed_at),
        ).returning(table.asset_id, table.last_measured_at)).all()
        if len(changed) != len(batch):
            raise ConnectorError(invalid)
        measured_at = {aid: stamp for aid, stamp in changed}
        db.execute(insert(DeviceSecurityHistory), [
            {**row, "last_measured_at": measured_at[row["asset_id"]]} for row in rows
        ])
    if not partial:
        # The connection listed other hosts successfully but no longer lists these.
        # Leave their dated observations intact and withhold any claim of good health.
        db.execute(update(DeviceSecurity).where(
            DeviceSecurity.source == source, DeviceSecurity.integration_id == integration_id,
            DeviceSecurity.asset_id.in_(select(Asset.id).where(Asset.company_id == company_id)),
            DeviceSecurity.synced_at < observed_at,
        ).values(evidence_state=STATE_MISSING_ROW).execution_options(synchronize_session=False))
    db.execute(delete(DeviceSecurityHistory).where(
        DeviceSecurityHistory.source == source, DeviceSecurityHistory.integration_id == integration_id,
        DeviceSecurityHistory.synced_at < observed_at - timedelta(days=HISTORY_DAYS),
    ))
