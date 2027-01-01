"""Canonical asset matching, batched indexed lookups, and bounded striped match-key locking (Wave 12).

Shared by both connector reconciliation (``app/connectors/reconcile.py``) and CSV/spreadsheet
imports (Slice 12.2) so every ingestion path uses the exact same normalisation, functional/GIN
indexed batched queries (``MATCH_BATCH_SIZE = 500``), and deadlock-free ascending advisory key
locks (``MATCH_KEY_LOCK_CLASS``).

Lock hierarchy (never invert):
  1. Per-integration lock (``INTEGRATION_SYNC_LOCK_CLASS``, ``integration_id``) — optional for CSV
  2. Striped match-key locks (``MATCH_KEY_LOCK_CLASS``, bounded 0..LOCK_STRIPES-1, ascending order)
  3. Existing ``assets`` row locks (``ORDER BY assets.id ASC FOR UPDATE``)
  4. ``tag_counters`` row locks (sorted ascending prefix order, ONLY when new assets are created)
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, func, literal, literal_column, select, text
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.orm import Session

from app import constants
from app.connectors.base import DiscoveredDevice, normalise_mac
from app.connectors.services import sightings
from app.models import Asset, SourceRecord
from app.platform.services.lock_ids import MATCH_KEY_LOCK_CLASS

# Endpoint names are useful display fields but are not unique even within one tenant.
ENDPOINT_SOURCES = ("jamf", "fleetdm", "crowdstrike")
MATCH_BATCH_SIZE = 500
# Bounded lock-stripe space so even 50,000-device syncs never exceed PostgreSQL max_locks_per_transaction.
LOCK_STRIPES = 512
_TRIM_CHARS = " \t\r\n"


# ------------------------------------------------------------------ normalisation

def normalise_entra_id(entra_id: str | None) -> str | None:
    if not entra_id:
        return None
    cleaned = entra_id.strip().lower()
    return cleaned or None


def normalise_bios_uuid(bios_uuid: str | None) -> str | None:
    if not bios_uuid:
        return None
    cleaned = bios_uuid.strip().lower()
    if not cleaned or cleaned in constants.PLACEHOLDER_SERIALS or set(cleaned) <= {"0", "f", "-"}:
        return None
    return cleaned


def normalise_cloud_instance_id(cloud_id: str | None) -> str | None:
    if not cloud_id:
        return None
    cleaned = cloud_id.strip().lower()
    if not cleaned or cleaned in constants.PLACEHOLDER_SERIALS or set(cleaned) <= {"0", "f", "-"}:
        return None
    return cleaned


def normalise_edr_agent_id(agent_id: str | None) -> str | None:
    if not agent_id:
        return None
    cleaned = agent_id.strip().lower()
    return cleaned or None


def falcon_reference(company_id: int, agent_id: str) -> str:
    """Stable review reference for a qualified sensor key, scoped to the reviewing company."""
    raw = f"{company_id}:{agent_id.strip().lower()}".encode()
    return "falcon sensor " + hashlib.blake2b(raw, digest_size=12).hexdigest()


def normalise_serial(serial: str | None) -> str | None:
    if not serial:
        return None
    key = serial.strip().lower()
    if not key or key in constants.PLACEHOLDER_SERIALS or len(set(key)) == 1:
        return None
    return key


def normalise_short_host(hostname: str | None) -> str | None:
    if not hostname:
        return None
    short = hostname.strip().lower().split(".", 1)[0]
    return short or None


def matchable_hostname(asset: Asset) -> str | None:
    """Mirror the index projection for a loaded asset. Endpoint names are display-only."""
    owners = (asset.attributes or {}).get("field_sources") or {}
    return None if owners.get("hostname") in ENDPOINT_SOURCES else asset.hostname


def mac_lookup_variants(normalised_mac: str) -> tuple[str, ...]:
    """Expand a canonical ``aa:bb:cc:dd:ee:ff`` MAC into common stored representations so JSONB ``?|``
    hits ``ix_assets_mac_addresses_gin`` even on legacy/ORM rows stored uppercase or hyphenated."""
    lower_colon = normalised_mac.lower()
    upper_colon = lower_colon.upper()
    lower_hyphen = lower_colon.replace(":", "-")
    upper_hyphen = upper_colon.replace(":", "-")
    lower_bare = lower_colon.replace(":", "")
    upper_bare = upper_colon.replace(":", "")
    return (lower_colon, upper_colon, lower_hyphen, upper_hyphen, lower_bare, upper_bare)


# ------------------------------------------------------------------ bounded striped key locks

def _stripe_key(namespace: str, company_id: int, value: str) -> int:
    """Deterministic stripe in ``[0, LOCK_STRIPES)`` for ``pg_advisory_xact_lock(MATCH_KEY_LOCK_CLASS, k)``."""
    raw = f"{namespace}:{company_id}:{value}".encode("utf-8")
    digest = int.from_bytes(hashlib.blake2b(raw, digest_size=4).digest(), "big", signed=False)
    return digest % LOCK_STRIPES


def match_key_hashes(
    company_id: int,
    *,
    entra_ids: Iterable[str] = (),
    bios_uuids: Iterable[str] = (),
    cloud_instance_ids: Iterable[str] = (),
    edr_agent_ids: Iterable[str] = (),
    serials: Iterable[str] = (),
    macs: Iterable[str] = (),
    short_hosts: Iterable[str] = (),
    asset_tags: Iterable[str] = (),
) -> list[int]:
    """Return deduplicated, strictly ascending bounded stripe IDs for all non-empty match keys."""
    stripes: set[int] = set()
    for v in entra_ids:
        norm = normalise_entra_id(v)
        if norm:
            stripes.add(_stripe_key("entra", company_id, norm))
    for v in bios_uuids:
        norm = normalise_bios_uuid(v)
        if norm:
            stripes.add(_stripe_key("bios", company_id, norm))
    for v in cloud_instance_ids:
        norm = normalise_cloud_instance_id(v)
        if norm:
            stripes.add(_stripe_key("cloud", company_id, norm))
    for v in edr_agent_ids:
        norm = normalise_edr_agent_id(v)
        if norm:
            stripes.add(_stripe_key("edr", company_id, norm))
    for v in serials:
        norm = normalise_serial(v)
        if norm:
            stripes.add(_stripe_key("serial", company_id, norm))
    for v in macs:
        norm = normalise_mac(v)
        if norm:
            stripes.add(_stripe_key("mac", company_id, norm))
    for v in short_hosts:
        norm = normalise_short_host(v)
        if norm:
            stripes.add(_stripe_key("host", company_id, norm))
    for v in asset_tags:
        cleaned = (v or "").strip().lower()
        if cleaned:
            stripes.add(_stripe_key("tag", company_id, cleaned))
    return sorted(stripes)


def match_key_hashes_for_devices(
    company_id: int,
    devices: Iterable[DiscoveredDevice],
) -> list[int]:
    """Collect sorted bounded match-key stripe IDs for active devices."""
    entra_ids: list[str] = []
    bios_uuids: list[str] = []
    cloud_ids: list[str] = []
    edr_ids: list[str] = []
    serials: list[str] = []
    macs: list[str] = []
    hosts: list[str] = []
    for dev in devices:
        if dev.retired_in_source:
            continue
        if dev.entra_device_id:
            entra_ids.append(dev.entra_device_id)
        if dev.bios_uuid:
            bios_uuids.append(dev.bios_uuid)
        if dev.cloud_instance_id:
            cloud_ids.append(dev.cloud_instance_id)
        if dev.edr_agent_id:
            edr_ids.append(dev.edr_agent_id)
        if dev.serial_number:
            serials.append(dev.serial_number)
        if dev.mac_addresses:
            macs.extend(dev.mac_addresses)
        if dev.hostname:
            hosts.append(dev.hostname)
    return match_key_hashes(
        company_id,
        entra_ids=entra_ids,
        bios_uuids=bios_uuids,
        cloud_instance_ids=cloud_ids,
        edr_agent_ids=edr_ids,
        serials=serials,
        macs=macs,
        short_hosts=hosts,
    )


def acquire_match_key_locks(db: Session, key_hashes: Sequence[int]) -> list[int]:
    """Acquire ``pg_advisory_xact_lock(MATCH_KEY_LOCK_CLASS, k)`` in strict ascending order.

    Bounded to at most ``LOCK_STRIPES`` locks per transaction regardless of estate size, while
    guaranteeing two concurrent syncs or CSV imports overlapping on any device serialise cleanly
    with zero deadlocks.
    """
    ordered = sorted(set(int(k) for k in key_hashes))
    if not ordered:
        return []
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock(:cls, t.k) "
            "FROM unnest(CAST(:keys AS integer[])) WITH ORDINALITY AS t(k, ord) "
            "ORDER BY t.ord"
        ),
        {"cls": MATCH_KEY_LOCK_CLASS, "keys": ordered},
    )
    return ordered


# ------------------------------------------------------------------ batched indexed lookup

def _chunks(values: Sequence[Any], size: int = MATCH_BATCH_SIZE) -> Iterable[list[Any]]:
    for start in range(0, len(values), size):
        yield list(values[start:start + size])


class BatchedAssetIndex:
    """In-memory candidate index populated strictly via indexed batched DB queries (<= 500 keys/query).

    Replaces full-register ``SELECT ... FROM assets`` preloading while preserving the exact same
    ``.entra``, ``.serial``, ``.mac``, ``.host``, and ``.add_asset()`` interface for callers.
    """

    _COLS = (
        Asset.id,
        Asset.category,
        Asset.entra_device_id,
        Asset.serial_number,
        Asset.mac_addresses,
        case((Asset.attributes["field_sources"]["hostname"].astext.in_(ENDPOINT_SOURCES), None),
             else_=Asset.hostname),
        Asset.asset_tag,
    )

    def __init__(self, company_id: int | None = None):
        self.company_id = company_id
        self.entra: dict[str, set[int]] = defaultdict(set)
        self.bios: dict[str, set[int]] = defaultdict(set)
        self.cloud: dict[str, set[int]] = defaultdict(set)
        self.edr: dict[str, set[int]] = defaultdict(set)
        self.serial: dict[str, set[int]] = defaultdict(set)
        self.mac: dict[str, set[int]] = defaultdict(set)
        self.host: dict[str, set[int]] = defaultdict(set)
        self.tag: dict[str, set[int]] = defaultdict(set)
        self.asset_bios: dict[int, set[str]] = defaultdict(set)
        self.asset_cloud: dict[int, set[str]] = defaultdict(set)
        self.asset_edr: dict[int, set[str]] = defaultdict(set)
        self.source_keys_loaded: set[int] = set()
        self.query_count: int = 0

    def _base_conds(self) -> list[Any]:
        base_conds: list[Any] = [Asset.merged_into_asset_id.is_(None)]
        if self.company_id is not None:
            base_conds.append(Asset.company_id == self.company_id)
        return base_conds

    def tag_stmt(self, chunk: Sequence[str]):
        return select(*self._COLS).where(
            *self._base_conds(),
            func.lower(func.btrim(Asset.asset_tag, literal_column("' \t\r\n'"))).in_(chunk),
        )

    def entra_stmt(self, chunk: Sequence[str]):
        return select(*self._COLS).where(
            *self._base_conds(),
            Asset.entra_device_id.is_not(None),
            func.lower(func.btrim(Asset.entra_device_id, literal_column("' \t\r\n'"))).in_(chunk),
        )

    def serial_stmt(self, chunk: Sequence[str]):
        return select(*self._COLS).where(
            *self._base_conds(),
            Asset.serial_number.is_not(None),
            func.lower(func.btrim(Asset.serial_number, literal_column("' \t\r\n'"))).in_(chunk),
        )

    def mac_stmt(self, chunk: Sequence[str]):
        return select(*self._COLS).where(
            *self._base_conds(),
            Asset.mac_addresses.is_not(None),
            Asset.mac_addresses.op("?|")(literal(list(chunk), ARRAY(TEXT))),
        )

    def host_stmt(self, chunk: Sequence[str]):
        return select(*self._COLS).where(
            *self._base_conds(),
            Asset.hostname.is_not(None),
            func.lower(
                func.split_part(
                    func.btrim(Asset.hostname, literal_column("' \t\r\n'")),
                    literal_column("'.'"),
                    literal_column("1"),
                )
            ).in_(chunk),
        )

    def _source_records(self):
        """A moved asset retains source history. Only matching current-company links (or unbound
        legacy records) supply hardware keys or contradict other devices' identifiers.
        """
        return (
            select(
                SourceRecord.asset_id,
                SourceRecord.bios_uuid,
                SourceRecord.cloud_instance_id,
                SourceRecord.edr_agent_id,
            )
            .join(Asset, Asset.id == SourceRecord.asset_id)
            .where(
                *self._base_conds(),
                SourceRecord.asset_id.is_not(None),
                sightings.same_company(Asset.company_id),
                (SourceRecord.bios_uuid.is_not(None)
                 | SourceRecord.cloud_instance_id.is_not(None)
                 | SourceRecord.edr_agent_id.is_not(None)),
            )
        )

    def _source_key_stmt(self, column, chunk: Sequence[str]):
        return self._source_records().where(
            column.is_not(None),
            func.lower(func.btrim(column, literal_column("' \t\r\n'"))).in_(chunk),
        )

    def load_source_keys(self, db: Session, ids: Iterable[int], batch_size: int = MATCH_BATCH_SIZE) -> None:
        """Include every conflicting identifier for matched assets, even on an exact native link."""
        for chunk in _chunks(sorted(set(ids) - self.source_keys_loaded), batch_size):
            self.query_count += 1
            for aid, bios, cloud, edr in db.execute(
                self._source_records().where(SourceRecord.asset_id.in_(chunk))
            ):
                self.add_source_keys(aid, bios, cloud, edr)
            self.source_keys_loaded.update(chunk)

    def add_source_keys(
        self,
        asset_id: int,
        bios_uuid: str | None = None,
        cloud_instance_id: str | None = None,
        edr_agent_id: str | None = None,
    ) -> None:
        b = normalise_bios_uuid(bios_uuid)
        if b:
            self.bios[b].add(asset_id)
            self.asset_bios[asset_id].add(b)
        c = normalise_cloud_instance_id(cloud_instance_id)
        if c:
            self.cloud[c].add(asset_id)
            self.asset_cloud[asset_id].add(c)
        e = normalise_edr_agent_id(edr_agent_id)
        if e:
            self.edr[e].add(asset_id)
            self.asset_edr[asset_id].add(e)

    def _add(
        self,
        asset_id: int,
        category: str,
        entra: str | None,
        serial: str | None,
        macs: Iterable[str] | None,
        hostname: str | None,
        asset_tag: str | None = None,
    ) -> None:
        if asset_tag:
            self.tag[asset_tag.strip().lower()].add(asset_id)
        e_key = normalise_entra_id(entra)
        if e_key:
            self.entra[e_key].add(asset_id)
        if category not in constants.DEVICE_CATEGORIES:
            return
        s_key = normalise_serial(serial)
        if s_key:
            self.serial[s_key].add(asset_id)
        for mac in macs or ():
            norm = normalise_mac(mac)
            if norm:
                self.mac[norm].add(asset_id)
        h_key = normalise_short_host(hostname)
        if h_key:
            self.host[h_key].add(asset_id)

    def add_asset(self, asset: Asset) -> None:
        self._add(
            asset.id,
            asset.category,
            asset.entra_device_id,
            asset.serial_number,
            asset.mac_addresses,
            matchable_hostname(asset),
            asset.asset_tag,
        )

    def load_keys(
        self,
        db: Session,
        *,
        entra_ids: Iterable[str] = (),
        bios_uuids: Iterable[str] = (),
        cloud_instance_ids: Iterable[str] = (),
        edr_agent_ids: Iterable[str] = (),
        serials: Iterable[str] = (),
        macs: Iterable[str] = (),
        short_hosts: Iterable[str] = (),
        asset_tags: Iterable[str] = (),
        batch_size: int = MATCH_BATCH_SIZE,
    ) -> BatchedAssetIndex:
        """Fetch matching unmerged assets in bounded indexed batches of ``batch_size`` identifiers."""
        def _ingest(stmt) -> None:
            self.query_count += 1
            for row in db.execute(stmt).all():
                self._add(row[0], row[1], row[2], row[3], row[4], row[5], row[6])

        def _ingest_source(stmt) -> None:
            self.query_count += 1
            for aid, b, c, e in db.execute(stmt).all():
                if aid is not None:
                    self.add_source_keys(aid, b, c, e)

        clean_tags = sorted({t.strip().lower() for t in asset_tags if t and t.strip()})
        for chunk in _chunks(clean_tags, batch_size):
            _ingest(self.tag_stmt(chunk))

        clean_entra = sorted({k for v in entra_ids if (k := normalise_entra_id(v))})
        for chunk in _chunks(clean_entra, batch_size):
            _ingest(self.entra_stmt(chunk))

        clean_bios = sorted({k for v in bios_uuids if (k := normalise_bios_uuid(v))})
        for chunk in _chunks(clean_bios, batch_size):
            _ingest_source(self._source_key_stmt(SourceRecord.bios_uuid, chunk))

        clean_cloud = sorted({k for v in cloud_instance_ids if (k := normalise_cloud_instance_id(v))})
        for chunk in _chunks(clean_cloud, batch_size):
            _ingest_source(self._source_key_stmt(SourceRecord.cloud_instance_id, chunk))

        clean_edr = sorted({k for v in edr_agent_ids if (k := normalise_edr_agent_id(v))})
        for chunk in _chunks(clean_edr, batch_size):
            _ingest_source(self._source_key_stmt(SourceRecord.edr_agent_id, chunk))

        clean_serials = sorted({k for v in serials if (k := normalise_serial(v))})
        for chunk in _chunks(clean_serials, batch_size):
            _ingest(self.serial_stmt(chunk))

        clean_macs = sorted({m for v in macs if (m := normalise_mac(v))})
        if clean_macs:
            expanded: list[str] = []
            for m in clean_macs:
                expanded.extend(mac_lookup_variants(m))
            for chunk in _chunks(expanded, batch_size):
                _ingest(self.mac_stmt(chunk))

        clean_hosts = sorted({k for v in short_hosts if (k := normalise_short_host(v))})
        for chunk in _chunks(clean_hosts, batch_size):
            _ingest(self.host_stmt(chunk))

        # Populate source-record hardware/cloud keys for any candidate asset matched on serial/mac/host
        # so conflict checks (e.g. duplicate serial with distinct BIOS UUID) see stored keys without N+1 queries.
        if clean_bios or clean_cloud or clean_edr:
            cand_ids = sorted(
                set().union(
                    *self.bios.values(),
                    *self.cloud.values(),
                    *self.edr.values(),
                    *self.serial.values(),
                    *self.mac.values(),
                    *self.host.values(),
                )
                if (self.bios or self.cloud or self.edr or self.serial or self.mac or self.host)
                else set()
            )
            self.load_source_keys(db, cand_ids, batch_size)

        return self

    @classmethod
    def for_devices(
        cls,
        db: Session,
        devices: Iterable[DiscoveredDevice],
        company_id: int | None = None,
        *,
        batch_size: int = MATCH_BATCH_SIZE,
    ) -> BatchedAssetIndex:
        entra_ids: list[str] = []
        bios_uuids: list[str] = []
        cloud_ids: list[str] = []
        edr_ids: list[str] = []
        serials: list[str] = []
        macs: list[str] = []
        hosts: list[str] = []
        for dev in devices:
            if dev.entra_device_id:
                entra_ids.append(dev.entra_device_id)
            if dev.bios_uuid:
                bios_uuids.append(dev.bios_uuid)
            if dev.cloud_instance_id:
                cloud_ids.append(dev.cloud_instance_id)
            if dev.edr_agent_id:
                edr_ids.append(dev.edr_agent_id)
            if dev.serial_number:
                serials.append(dev.serial_number)
            if dev.mac_addresses:
                macs.extend(dev.mac_addresses)
            if dev.hostname:
                hosts.append(dev.hostname)
        idx = cls(company_id=company_id)
        return idx.load_keys(
            db,
            entra_ids=entra_ids,
            bios_uuids=bios_uuids,
            cloud_instance_ids=cloud_ids,
            edr_agent_ids=edr_ids,
            serials=serials,
            macs=macs,
            short_hosts=hosts,
            batch_size=batch_size,
        )

    @classmethod
    def full_register(cls, db: Session, company_id: int | None = None) -> BatchedAssetIndex:
        """Explicit full-register fallback kept only for direct legacy callers with no device batch."""
        idx = cls(company_id=company_id)
        stmt = select(*cls._COLS).where(Asset.merged_into_asset_id.is_(None))
        if company_id is not None:
            stmt = stmt.where(Asset.company_id == company_id)
        idx.query_count += 1
        for row in db.execute(stmt).all():
            idx._add(row[0], row[1], row[2], row[3], row[4], row[5], row[6])
            idx.source_keys_loaded.add(row[0])
        for aid, b, c, e in db.execute(idx._source_records()):
            idx.add_source_keys(aid, b, c, e)
        return idx


# ------------------------------------------------------------------ canonical CSV row matching

@dataclass(frozen=True)
class CsvMatchResult:
    """Deterministic match decision for one CSV import row using the shared ``BatchedAssetIndex``.

    ``mode`` is one of:
    - ``"update"``: unambiguous single Asset matched (``asset_id`` is set)
    - ``"create"``: no existing Asset matched (safe to create)
    - ``"ambiguous"``: >1 existing Assets matched on serial or hostname (routes to reconciliation queue)
    - ``"conflict"``: single hostname match contradicted by a different valid serial number (routes to queue)
    - ``"error"``: explicit ``asset_tag`` supplied that does not exist in the company
    """

    mode: str
    asset_id: int | None = None
    candidate_ids: tuple[int, ...] = ()
    reason: str = "none"
    match_key: str = ""
    match_value: str = ""
    error: str | None = None


def is_device_category(category: str | None) -> bool:
    """True when a category (or omitted category on an update row) belongs to device categories."""
    cat = (category or "").strip().lower()
    return (not cat) or (cat in constants.DEVICE_CATEGORIES)


def match_csv_row(
    index: BatchedAssetIndex,
    *,
    asset_tag: str | None = None,
    serial_number: str | None = None,
    hostname: str | None = None,
    category: str | None = None,
    asset_serials: dict[int, str | None] | None = None,
) -> CsvMatchResult:
    """Match a CSV import row via canonical order: ``asset_tag`` -> ``serial_number`` -> ``hostname``.

    Never creates a duplicate when a tagless spreadsheet row matches an existing asset on serial
    number or short hostname (for device categories). Ambiguous matches (>1 candidate) and
    hostname-vs-serial conflicts are flagged cleanly for the reconciliation queue instead of
    silently creating duplicates or merging the wrong asset.
    """
    tag = (asset_tag or "").strip()
    if tag:
        cands = sorted(index.tag.get(tag.lower(), ()))
        if len(cands) == 1:
            return CsvMatchResult("update", asset_id=cands[0], candidate_ids=(cands[0],),
                                  reason="asset_tag", match_key="asset_tag", match_value=tag)
        if len(cands) > 1:
            return CsvMatchResult("ambiguous", candidate_ids=tuple(cands), reason="ambiguous_tag",
                                  match_key="asset_tag", match_value=tag)
        return CsvMatchResult("error", reason="unknown_tag", match_key="asset_tag", match_value=tag,
                              error=f"Unknown asset tag '{tag}'.")

    # Tagless row: match device categories on serial_number first, then short hostname.
    cat = (category or "").strip().lower()
    if cat and cat not in constants.DEVICE_CATEGORIES:
        return CsvMatchResult("create", reason="none")

    serial_key = normalise_serial(serial_number)
    if serial_key:
        cands = sorted(index.serial.get(serial_key, ()))
        if len(cands) == 1:
            return CsvMatchResult("update", asset_id=cands[0], candidate_ids=(cands[0],),
                                  reason="serial", match_key="serial_number", match_value=serial_key)
        if len(cands) > 1:
            return CsvMatchResult("ambiguous", candidate_ids=tuple(cands), reason="ambiguous_serial",
                                  match_key="serial_number", match_value=serial_key)

    host_key = normalise_short_host(hostname)
    if host_key:
        cands = sorted(index.host.get(host_key, ()))
        if len(cands) == 1:
            aid = cands[0]
            if serial_key and asset_serials is not None:
                existing_serial = normalise_serial(asset_serials.get(aid))
                if existing_serial and existing_serial != serial_key:
                    return CsvMatchResult("conflict", candidate_ids=(aid,), reason="conflict",
                                          match_key="hostname", match_value=host_key)
            return CsvMatchResult("update", asset_id=aid, candidate_ids=(aid,),
                                  reason="hostname", match_key="hostname", match_value=host_key)
        if len(cands) > 1:
            return CsvMatchResult("ambiguous", candidate_ids=tuple(cands), reason="ambiguous_hostname",
                                  match_key="hostname", match_value=host_key)

    return CsvMatchResult("create", reason="none")
