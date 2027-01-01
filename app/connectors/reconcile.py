"""Reconcile connector output onto the asset register.

Rules (see docs/CONNECTORS.md "Reconciliation"):

Matching, first decisive step wins. At every step, more than one candidate asset
means "ambiguous": the device becomes a new discovered asset with a note, and two
existing assets are never merged automatically.
  1. an existing SourceRecord(connection, external_id) linked to an asset (2.47.0: keyed by connection)
  2. Entra device id (case-insensitive)
  3. serial number (trimmed, case-insensitive, never a placeholder), device categories only
  4. any shared MAC address, device categories only
  5. short hostname (text before the first dot, lower-case), device categories only
MAC and host name are weak keys: a single candidate found only by them is rejected as a
"conflict" (new discovered asset with a note) when it holds a different serial number or
Entra device id, or is already linked to another device from the same source. Docking
stations share MACs and imaging reuses host names, so a weak key alone never merges two
devices that something stronger says are different.
A serial number match is rejected the same way when the asset and the device both carry an Entra
device id and the two differ (#114, 3.12.0): cloned virtual machines keep their template's serial.
Nothing else stops a serial match, so a device re-enrolled in Intune or Defender (a new id in that
tool, the same serial) still finds its asset. The asset list's "Shares a serial number" filter
lists the assets left sharing one, for a person to review.

Field ownership on a matched asset (a person's work is never overwritten):
  * refreshed from the source: os_name, os_version, ip_addresses, but only when the
    source reports a value and its priority is at least that of the source that set
    the field last (recorded in attributes["field_sources"]), so two connectors do
    not flip a value back and forth. A person's edit records the owner "manual", which
    outranks every connector (services/assets.apply_asset_form), so syncs leave it alone
    until the person clears the field; mac_addresses are unioned; last_seen keeps the newest
  * filled only when blank: serial_number, hostname, entra_device_id, manufacturer,
    model, assigned_user_id (matched on User.email)
  * never touched: owner, custodian, classification, ratings, lifecycle, dates,
    location, supplier, category, tags, notes, discovered, source

Companies (2.47.0, docs/TENANTS-ROLES-SPEC.md design calls 3 to 5): a sync matches only assets of its
connection's company, creates assets in that company, and keys its source records, links, counts and retire rule
on its own connection, so a second connection of the same kind (another tenant, another vCenter) never touches the
first one's records. Two connections of one company still meet on one asset (Intune and Defender of one tenant).

Each run is atomic: run_sync() changes the session only, and execute_sync() commits
everything or rolls everything back. run_sync() fetches everything from the connector
before its first write, so the database write lock (taken by the first new asset tag) is
held for seconds of reconciliation, not for the minutes a vendor API can take.
String values are cut to their column width before they are stored.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime

from sqlalchemy import Engine, func, text, tuple_, update
from sqlalchemy.orm import Session

from app import constants
from app.connectors.base import Connector, ConnectorError, DiscoveredDevice, normalise_mac
from app.models import (Asset, AssetCheckout, Integration, IntegrationRun, ReconciliationQueueItem,
                        SourceRecord, User, utcnow)
from app.platform.services import audit, webhook_events
from app.connectors import registry
from app.connectors.services import (
    asset_matching, device_security, sightings, snapshots, software_gate, software_posture, source_presence,
)
from app.collaboration.services import notify_sources, service_desk  # #268
from app.register.services.assets import MAX_LIST_ITEMS, asset_snapshot, next_asset_tag

log = logging.getLogger("assizio.reconcile")

# Higher wins for refreshed fields. Intune and Defender read the device itself. Configuration Manager
# (2.5.0) also reads it through its client, but reports the operating system as a less readable string
# ("Microsoft Windows NT Server 10.0"), so it ranks below Defender and above Snow. Azure (2.6.0) knows a
# virtual machine only from outside (the image's operating system type, "Windows" or "Linux"), so it
# ranks below vCenter and above Tenable's network guess.
# Managed Mac inventory and Fleet's direct hardware measurements follow Intune.
SOURCE_PRIORITY = {constants.MANUAL_SOURCE: 1000, "intune": 40, "jamf": 38, "fleetdm": 35,
                   "defender": 30, "crowdstrike": 28, "configmgr": 25, "snow": 20,
                   "vcenter": 15, "azure": 12, "aws": 11, "tenable": 10}
REFRESH_FIELDS = constants.CONNECTOR_REFRESH_FIELDS
FILL_FIELDS = ("serial_number", "hostname", "entra_device_id", "manufacturer", "model")
# Telemetry that changes on most syncs; left out of per-asset audit diffs to keep the log useful.
NOISY_AUDIT_FIELDS = {"last_seen", "ip_addresses", "attributes"}
# Whether a sync marked running is still alive (2.14.0, docs/HOUSEKEEPING-SPEC.md): each sync holds a
# session-level advisory lock (class RUN_LOCK_CLASS, key the run id) on a connection of its own while it
# runs. PostgreSQL drops the lock when that connection ends, also when the process is killed or the
# container restarts, so a running row whose lock nobody holds belongs to a dead process. This replaces
# the 2-hour rule (STALE_RUN_SECONDS), which ended long syncs and let dead ones block for two hours.
from app.platform.services.lock_ids import (  # noqa: E402,F401  (registry, #411)
    INTEGRATION_SYNC_LOCK_CLASS,
    MATCH_KEY_LOCK_CLASS,
    RUN_LOCK_CLASS,
)
ABANDONED = "Abandoned: the process running it stopped before it finished (for example a restart)."


@dataclass
class SyncResult:
    partial: bool = False
    fetched: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0            # retired in the source and not in the register
    ambiguous: int = 0          # created as new because more than one asset matched
    conflicts: int = 0          # created as new: weak-key match contradicted by serial / Entra id / source
    reappeared: int = 0         # matched an asset that is retired / disposed / lost
    software_titles: int = 0
    software_retired: int = 0   # 3.13.0 (#539): flat software rows retired for a tool that reports a posture rollup
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ helpers
def _short(hostname: str | None) -> str | None:
    return asset_matching.normalise_short_host(hostname)


def _serial_key(serial: str | None) -> str | None:
    return asset_matching.normalise_serial(serial)


def _fit(name: str, value):
    """Cut a string to the width of the Asset column it is stored in (connectors are not validated)."""
    if isinstance(value, str):
        length = getattr(Asset.__table__.c[name].type, "length", None)
        if length:
            return value[:length]
    return value


def _json_safe(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


class _Index(asset_matching.BatchedAssetIndex):
    """Candidate asset index backed by batched indexed DB queries (Wave 12, Item 20).

    When ``devices`` is passed, only candidate assets matching the batch's identifiers are queried
    (<= 500 keys per statement via functional/GIN indexes). Omitting ``devices`` falls back to
    ``full_register`` for direct legacy test callers only."""

    def __init__(
        self,
        db: Session,
        company_id: int | None = None,
        devices: Iterable[DiscoveredDevice] | None = None,
    ):
        super().__init__(company_id=company_id)
        if devices is not None:
            loaded = asset_matching.BatchedAssetIndex.for_devices(db, devices, company_id)
        else:
            loaded = asset_matching.BatchedAssetIndex.full_register(db, company_id)
        self.entra = loaded.entra
        self.bios = loaded.bios
        self.cloud = loaded.cloud
        self.edr = loaded.edr
        self.serial = loaded.serial
        self.mac = loaded.mac
        self.host = loaded.host
        self.tag = loaded.tag
        self.asset_bios = loaded.asset_bios
        self.asset_cloud = loaded.asset_cloud
        self.asset_edr = loaded.asset_edr
        self.source_keys_loaded = loaded.source_keys_loaded
        self.query_count = loaded.query_count


class _TagAllocator:
    """Asset tags for one sync run, through services.assets.next_asset_tag (locks and counts).

    ``prelock_categories`` acquires ``tag_counters`` row locks in strict alphabetical prefix order
    before any allocation so two concurrent syncs or CSV imports allocating across mixed categories
    (e.g. hardware + virtual) can never deadlock on ``tag_counters``.
    """

    def __init__(self, db: Session):
        self.db = db
        self.scanned: set[str] = set()
        self.reserved: dict[str, list[str]] = {}

    def prelock_categories(self, categories: Iterable[str]) -> list[str]:
        """Lock ``tag_counters`` rows in sorted ascending prefix order for every known category."""
        from sqlalchemy.exc import IntegrityError
        from app.models import TagCounter
        from app.register.services.categories import registry as category_registry

        reg = category_registry(self.db)
        prefixes = sorted({reg.prefix(cat) for cat in categories if reg.is_known(cat)})
        for prefix in prefixes:
            touched = self.db.execute(
                update(TagCounter).where(TagCounter.prefix == prefix).values(last=TagCounter.last)
            ).rowcount
            if not touched:
                try:
                    with self.db.begin_nested():
                        self.db.add(TagCounter(prefix=prefix, last=0))
                except IntegrityError:
                    self.db.execute(
                        update(TagCounter).where(TagCounter.prefix == prefix).values(last=TagCounter.last)
                    )
        return prefixes

    def reserve(self, category: str, count: int) -> None:
        """After the sorted lock pass, reserve one contiguous range for unique new keys."""
        from app.models import TagCounter

        first = next_asset_tag(self.db, category, rescan=True)
        prefix, number = first.rsplit("-", 1)
        self.db.execute(update(TagCounter).where(TagCounter.prefix == prefix).values(last=TagCounter.last + count - 1))
        self.reserved[category] = [f"{prefix}-{i:06d}" for i in range(int(number) + count - 1, int(number) - 1, -1)]
        self.scanned.add(category)

    def allocate(self, category: str) -> str:
        if self.reserved.get(category):
            return self.reserved[category].pop()
        tag = next_asset_tag(self.db, category, rescan=category not in self.scanned)
        self.scanned.add(category)
        return tag


# ----------------------------------------------------------------- matching
def _record_query(db: Session, dev: DiscoveredDevice, integration: Integration | None):
    """The device's own source record: by connection (2.47.0); without one (older callers), by kind, oldest first."""
    query = db.query(SourceRecord).filter(SourceRecord.external_id == dev.external_id)
    if integration is not None:
        return query.filter(SourceRecord.integration_id == integration.id)
    return query.filter(SourceRecord.source == dev.source).order_by(SourceRecord.id.asc())


@dataclass
class _SnapshotRecords:
    exact: dict[str, SourceRecord] = field(default_factory=dict)
    assets: dict[int, Asset] = field(default_factory=dict)
    linked: dict[int, set[str]] = field(default_factory=dict)


def _snapshot_records(db: Session, integration_id: int, external_ids: set[str],
                      index: asset_matching.BatchedAssetIndex) -> _SnapshotRecords:
    """The sync lock protects the connection throughout both matching passes.

    Keep a strong reference to the loaded assets until they have been locked and
    refreshed. The second pass still rechecks ownership before any device write.
    """
    from sqlalchemy.orm import joinedload

    records = _SnapshotRecords()
    keys = sorted(external_ids)
    for start in range(0, len(keys), asset_matching.MATCH_BATCH_SIZE):
        chunk = keys[start:start + asset_matching.MATCH_BATCH_SIZE]
        rows = (db.query(SourceRecord).options(joinedload(SourceRecord.asset))
                .filter(SourceRecord.integration_id == integration_id, SourceRecord.external_id.in_(chunk))
                .populate_existing())
        records.exact.update((row.external_id, row) for row in rows)
    # A first import can match records seen by other feeds. Preload strong
    # candidates and existing links from this connection, including those
    # whose external IDs did not appear in the incoming batch.
    candidates = {aid for name in ("cloud", "bios", "edr", "serial", "entra")
                  for ids in getattr(index, name, {}).values() if len(ids) == 1 for aid in ids}
    # An endpoint may report a BIOS UUID for the first time after matching
    # on native ID. Preload other connectors' evidence for those exact links.
    index.load_source_keys(db, (r.asset_id for r in records.exact.values()
                                if r.asset_id is not None and r.source in asset_matching.ENDPOINT_SOURCES))
    keys_by_id = sorted(candidates)
    for start in range(0, len(keys_by_id), asset_matching.MATCH_BATCH_SIZE):
        batch = keys_by_id[start:start + asset_matching.MATCH_BATCH_SIZE]
        records.assets.update((a.id, a) for a in db.query(Asset).filter(Asset.id.in_(batch)).populate_existing())
        links = (db.query(SourceRecord.asset_id, SourceRecord.external_id).join(Asset, Asset.id == SourceRecord.asset_id)
                 .filter(SourceRecord.integration_id == integration_id, SourceRecord.asset_id.in_(batch),
                         sightings.same_company(Asset.company_id)))
        for aid, key in links:
            records.linked.setdefault(aid, set()).add(key)
    return records


def match_asset(db: Session, dev: DiscoveredDevice, index: asset_matching.BatchedAssetIndex | None = None,
                integration: Integration | None = None, *, enforce_scope: bool | None = None,
                records: _SnapshotRecords | None = None) -> tuple[Asset | None, str]:
    """(asset, reason). reason in source_record / entra_device_id / bios_uuid / cloud_instance_id /
    edr_agent_id / serial / mac / hostname / none / ambiguous / "conflict:<tag>:<key>:<why>"
    (a weak or serial match contradicted by a stronger identifier).
    With ``integration`` the record is the connection's own and candidates are its company's assets."""
    if enforce_scope is None:
        enforce_scope = bool(registry.snapshot_attr(dev.source))
    if enforce_scope and (integration is None or not integration.company_id or integration.kind != dev.source):
        raise ConnectorError("A matching company connection is required to reconcile this source.")
    record = (records.exact.get(dev.external_id) if records is not None
              else _record_query(db, dev, integration).first())
    if enforce_scope and record is not None:
        cloud = asset_matching.normalise_cloud_instance_id(record.cloud_instance_id)
        if dev.source == "crowdstrike" and (
            asset_matching.normalise_edr_agent_id(record.edr_agent_id) != asset_matching.normalise_edr_agent_id(dev.edr_agent_id)
        ):
            raise ConnectorError("The linked sensor has a different agent ID.")
        if record.source != dev.source or (cloud and cloud != asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id)):
            raise ConnectorError("The source record conflicts with the reported device identity.")
    if record is not None and record.asset_id is not None:
        asset = db.get(Asset, record.asset_id)
        # Snapshot projections and device records must stay together in the connection's company.
        # Existing device-only feeds retain their moved-asset behaviour (design call 5).
        if enforce_scope and (asset is None or asset.company_id != integration.company_id):
            raise ConnectorError("A source record is linked outside this connection's company.")
        if asset is not None:
            if enforce_scope and dev.source in asset_matching.ENDPOINT_SOURCES:
                old_serial, new_serial = _serial_key(asset.serial_number), _serial_key(dev.serial_number)
                old_uuid = asset_matching.normalise_bios_uuid(record.bios_uuid)
                new_uuid = asset_matching.normalise_bios_uuid(dev.bios_uuid)
                if index is None and (new_uuid or (new_serial and not old_serial)):
                    index = asset_matching.BatchedAssetIndex.for_devices(db, [dev], asset.company_id)
                if ((old_serial and new_serial and old_serial != new_serial)
                        or (old_uuid and new_uuid and old_uuid != new_uuid)
                        or _bios_differs(db, asset, dev, index)
                        # An exact record may already be isolated from a conflicting asset.
                        # Never let it adopt a *new* key owned by another device.
                        or (not old_uuid and new_uuid and index and index.bios.get(new_uuid, set()) - {asset.id})
                        or (new_serial and not old_serial and index and index.serial.get(new_serial, set()) - {asset.id})):
                    raise ConnectorError("The linked endpoint has conflicting hardware identifiers.")
            return asset, "source_record"

    index = index or asset_matching.BatchedAssetIndex.for_devices(
        db, [dev], integration.company_id if integration is not None else None
    )

    steps: list[tuple[str, set[int]]] = []
    if dev.entra_device_id:
        steps.append(("entra_device_id", index.entra.get(dev.entra_device_id.strip().lower(), set())))
    b_key = asset_matching.normalise_bios_uuid(dev.bios_uuid)
    if b_key and hasattr(index, "bios"):
        steps.append(("bios_uuid", index.bios.get(b_key, set())))
    c_key = asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id)
    if c_key and hasattr(index, "cloud"):
        steps.append(("cloud_instance_id", index.cloud.get(c_key, set())))
    edr_key = asset_matching.normalise_edr_agent_id(dev.edr_agent_id)
    if edr_key and hasattr(index, "edr"):
        steps.append(("edr_agent_id", index.edr.get(edr_key, set())))
    key = _serial_key(dev.serial_number)
    if key:
        steps.append(("serial", index.serial.get(key, set())))
    macs = {m for m in (normalise_mac(x) for x in dev.mac_addresses or []) if m}
    if macs:
        steps.append(("mac", set().union(*(index.mac.get(m, set()) for m in macs))))
    short = _short(dev.hostname)
    if short:
        steps.append(("hostname", index.host.get(short, set())))

    for reason, candidates in steps:
        if enforce_scope and reason in WEAK_KEYS:
            # Private hostnames and MACs can repeat across accounts and network domains.
            continue
        if len(candidates) == 1:
            asset = db.get(Asset, next(iter(candidates)))
            if enforce_scope and asset is not None and asset.company_id != integration.company_id:
                raise ConnectorError("A matching device is outside this connection's company.")
            if asset is None:  # deleted while this sync ran: the index is stale, so the device matches nothing
                return None, "none"
            if enforce_scope and dev.source in asset_matching.ENDPOINT_SOURCES:
                # One hardware key cannot override a conflicting second key, or
                # make two records from this connection share a posture rollup.
                serial = _serial_key(asset.serial_number)
                if edr_key and dev.source == "crowdstrike":
                    agents = _asset_source_keys(db, asset.id, index, "asset_edr", SourceRecord.edr_agent_id)
                    if any(other.startswith("crowdstrike:") and other != edr_key for other in agents):
                        return None, f"conflict:{asset.asset_tag}:{reason}:different Falcon agent"
                if reason in ("bios_uuid", "edr_agent_id") and key and (
                    serial and key != serial or index.serial.get(key, set()) - {asset.id}
                ):
                    return None, f"conflict:{asset.asset_tag}:{reason}:different serial number"
                if reason == "serial":
                    linked = (bool(records.linked.get(asset.id, set()) - {dev.external_id}) if records is not None
                              else _same_integration_other_record(db, asset, dev, integration))
                    if linked:
                        return None, f"conflict:{asset.asset_tag}:serial:already linked to another {dev.source} device"
            if reason in WEAK_KEYS:
                clash = _conflict(db, asset, dev, integration, index=index)
                if clash:
                    return None, f"conflict:{asset.asset_tag}:{reason}:{clash}"
            elif reason == "serial":
                if _entra_differs(asset, dev):
                    return None, f"conflict:{asset.asset_tag}:serial:different Entra device id"
                if _bios_differs(db, asset, dev, index):
                    return None, f"conflict:{asset.asset_tag}:serial:different BIOS UUID"
                if _cloud_differs(db, asset, dev, index):
                    return None, f"conflict:{asset.asset_tag}:serial:different cloud instance id"
            elif reason in ("bios_uuid", "cloud_instance_id", "edr_agent_id"):
                if _entra_differs(asset, dev):
                    return None, f"conflict:{asset.asset_tag}:{reason}:different Entra device id"
                if reason != "bios_uuid" and _bios_differs(db, asset, dev, index):
                    return None, f"conflict:{asset.asset_tag}:{reason}:different BIOS UUID"
                if reason != "cloud_instance_id" and _cloud_differs(db, asset, dev, index):
                    return None, f"conflict:{asset.asset_tag}:{reason}:different cloud instance id"
                other = (bool(records.linked.get(asset.id, set()) - {dev.external_id}) if records is not None
                         else _same_integration_other_record(db, asset, dev, integration))
                if other:
                    return None, f"conflict:{asset.asset_tag}:{reason}:already linked to another {dev.source} device"
            return asset, reason
        if len(candidates) > 1:
            return None, "ambiguous"
    return None, "none"


WEAK_KEYS = ("mac", "hostname")


def _parse_conflict_reason(reason: str) -> tuple[str, str, str]:
    """Parse ``conflict:<asset_tag>:<key>:<why>`` safely even when ``asset_tag`` contains colons."""
    body = reason[len("conflict:"):]
    other_tag, key, why = body.rsplit(":", 2)
    return other_tag, key, why


def _same_integration_other_record(
    db: Session, asset: Asset, dev: DiscoveredDevice, integration: Integration | None = None
) -> bool:
    other = db.query(SourceRecord.id).join(Asset, Asset.id == SourceRecord.asset_id).filter(
        sightings.same_company(Asset.company_id),
        SourceRecord.asset_id == asset.id,
        SourceRecord.external_id != dev.external_id,
    )
    other_row = (other.filter(SourceRecord.integration_id == integration.id) if integration is not None
                 else other.filter(SourceRecord.source == dev.source)).first()
    return other_row is not None


def _entra_differs(asset: Asset, dev: DiscoveredDevice) -> bool:
    """Both carry an Entra device id and they are not the same (case and spaces aside)."""
    return bool(asset.entra_device_id and dev.entra_device_id
                and asset.entra_device_id.strip().lower() != dev.entra_device_id.strip().lower())


def _asset_source_keys(db: Session, asset_id: int, index: asset_matching.BatchedAssetIndex | None,
                       attr: str, col) -> set[str]:
    if index is not None and hasattr(index, attr):
        loaded_ids = getattr(index, "source_keys_loaded", None)
        if loaded_ids is not None and asset_id in loaded_ids:
            return set(getattr(index, attr).get(asset_id, ()))
        cached = getattr(index, attr).get(asset_id)
        if cached:
            return set(cached)
    rows = (db.query(col).join(Asset, Asset.id == SourceRecord.asset_id)
            .filter(SourceRecord.asset_id == asset_id, col.is_not(None), sightings.same_company(Asset.company_id))
            .all())
    return {v.strip().lower() for (v,) in rows if isinstance(v, str) and v.strip()}


def _bios_differs(db: Session, asset: Asset, dev: DiscoveredDevice,
                  index: asset_matching.BatchedAssetIndex | None = None) -> bool:
    incoming = asset_matching.normalise_bios_uuid(dev.bios_uuid)
    if not incoming:
        return False
    stored = _asset_source_keys(db, asset.id, index, "asset_bios", SourceRecord.bios_uuid)
    return bool(stored and incoming not in stored)


def _cloud_differs(db: Session, asset: Asset, dev: DiscoveredDevice,
                   index: asset_matching.BatchedAssetIndex | None = None) -> bool:
    incoming = asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id)
    if not incoming:
        return False
    stored = _asset_source_keys(db, asset.id, index, "asset_cloud", SourceRecord.cloud_instance_id)
    return bool(stored and incoming not in stored)


def _conflict(db: Session, asset: Asset, dev: DiscoveredDevice, integration: Integration | None = None,
              index: asset_matching.BatchedAssetIndex | None = None) -> str | None:
    """Why ``asset`` cannot be ``dev`` despite a weak-key match, or None if nothing contradicts it."""
    mine, theirs = _serial_key(asset.serial_number), _serial_key(dev.serial_number)
    if mine and theirs and mine != theirs:
        return "different serial number"
    if _entra_differs(asset, dev):
        return "different Entra device id"
    if _bios_differs(db, asset, dev, index):
        return "different BIOS UUID"
    if _cloud_differs(db, asset, dev, index):
        return "different cloud instance id"
    if _same_integration_other_record(db, asset, dev, integration):
        return f"already linked to another {dev.source} device"
    return None


# -------------------------------------------------------------- field rules
def _user_id_for_email(db: Session, email: str | None) -> int | None:
    """The active user with this email, or None. A deactivated person is never assigned a device
    (2.12.0 review fix; the same rule as CSV import and triage)."""
    if not email:
        return None
    user = (db.query(User).filter(func.lower(User.email) == email.strip().lower(), User.is_active.is_(True))
            .first())
    return user.id if user else None


def _clean_ips(values) -> list[str]:
    """Connector IP addresses as stored: trimmed, de-duplicated in order, capped like manual entries."""
    return list(dict.fromkeys(
        ip.strip() for ip in values or [] if isinstance(ip, str) and ip.strip()
    ))[:MAX_LIST_ITEMS]


def _resolve_field_priority(db: Session, company_id: int | None) -> dict[str, dict[str, int]]:
    """Optional Intelligence per-field priority table: ``{field: {source: rank}}``.

    Empty dict in Core (falls back to default ``SOURCE_PRIORITY``). ``constants.MANUAL_SOURCE``
    is always enforced unconditionally above every connector regardless of configuration.
    """
    if company_id is None:
        return {}
    from app.platform import extensions

    fn = extensions.load().capability("reconcile.field_priority")
    if not callable(fn):
        return {}
    result = fn(db, company_id)
    return dict(result) if isinstance(result, dict) else {}


def _field_rank(field_name: str, source: str, field_priorities: dict[str, dict[str, int]] | None) -> int:
    if source == constants.MANUAL_SOURCE:
        return SOURCE_PRIORITY[constants.MANUAL_SOURCE]
    if field_priorities and field_name in field_priorities:
        return field_priorities[field_name].get(source, 0)
    return SOURCE_PRIORITY.get(source, 0)


def _asset_fields(dev: DiscoveredDevice) -> DiscoveredDevice:
    # Private DNS and MACs can repeat across VPCs. Keep them in the source
    # record only, so later imports cannot use them as global match keys.
    return replace(dev, hostname=None, mac_addresses=[]) if dev.source == "aws" else dev


def _apply_device(
    db: Session,
    asset: Asset,
    dev: DiscoveredDevice,
    assign: bool = True,
    *,
    field_priorities: dict[str, dict[str, int]] | None = None,
) -> None:
    """Apply the field-ownership rules for one matched device.

    ``assign`` False leaves the assigned user alone: check-outs and returns decide it for a device
    that has ever been checked out (2.12.0 review fix), so a sync cannot hand a returned laptop
    back to the person who returned it.
    """
    dev = _asset_fields(dev)
    attributes = dict(asset.attributes or {})
    owners = dict(attributes.get("field_sources") or {})
    released = set(attributes.get("released_overrides") or ())

    for name in REFRESH_FIELDS:
        incoming = getattr(dev, name)
        if not incoming:
            continue
        if name == "ip_addresses":
            # Same treatment as manual entries (services.assets MAX_LIST_ITEMS):
            # de-duplicate preserving order, cap the count.
            incoming = _clean_ips(incoming)
            if not incoming:
                continue
        current_owner = owners.get(name)
        if current_owner == constants.MANUAL_SOURCE:
            continue
        current_val = getattr(asset, name)
        is_blank = current_val in (None, "", [])
        # Protect pre-existing untracked human values on manual assets unless explicitly released.
        if current_owner is None and not is_blank and name not in released and asset.source == constants.MANUAL_SOURCE:
            continue
        incoming_rank = _field_rank(name, dev.source, field_priorities)
        current_rank = _field_rank(name, current_owner, field_priorities) if current_owner else -1
        if current_owner is None or name in released or incoming_rank >= current_rank or is_blank:
            setattr(asset, name, list(incoming) if isinstance(incoming, list) else _fit(name, incoming))
            owners[name] = dev.source
            released.discard(name)

    if dev.mac_addresses:
        merged = list(asset.mac_addresses or [])
        known = {norm for norm in (normalise_mac(m) for m in merged) if norm}  # built once, kept current
        for mac in dev.mac_addresses:
            norm = normalise_mac(mac)
            if len(merged) >= MAX_LIST_ITEMS:
                break  # the same cap as the asset form, so the next edit still saves
            if norm and norm not in known:
                merged.append(norm)
                known.add(norm)
        if merged != list(asset.mac_addresses or []):
            asset.mac_addresses = merged

    for name in FILL_FIELDS:
        incoming = getattr(dev, name)
        if name == "serial_number" and not _serial_key(incoming):
            continue
        if not incoming:
            continue
        current_val = getattr(asset, name)
        current_owner = owners.get(name)
        if current_owner == constants.MANUAL_SOURCE:
            continue
        # EC2 instance type changes during a resize. Only AWS-owned values
        # follow those changes without an explicit field priority.
        resize = name == "model" and current_owner == dev.source == "aws"
        remeasured = (dev.source in asset_matching.ENDPOINT_SOURCES and current_owner == dev.source
                      and name in ("hostname", "model", "manufacturer"))
        if not current_val or name in released or resize or remeasured:
            setattr(asset, name, _fit(name, incoming))
            if name in constants.CONNECTOR_MANAGED_FIELDS:
                owners[name] = dev.source
                released.discard(name)
        elif field_priorities and name in field_priorities and current_owner is not None:
            # Per-field priority override only updates connector-owned values (never untracked manual data).
            incoming_rank = _field_rank(name, dev.source, field_priorities)
            current_rank = _field_rank(name, current_owner, field_priorities)
            if incoming_rank > current_rank or (incoming_rank == current_rank and current_owner == dev.source):
                setattr(asset, name, _fit(name, incoming))
                owners[name] = dev.source
                released.discard(name)

    if assign:
        current_owner = owners.get("assigned_user_id")
        if current_owner != constants.MANUAL_SOURCE:
            if asset.assigned_user_id is None or "assigned_user_id" in released:
                user_id = _user_id_for_email(db, dev.assigned_user_email)
                if user_id is not None:
                    asset.assigned_user_id = user_id
                    owners["assigned_user_id"] = dev.source
                    released.discard("assigned_user_id")
            elif field_priorities and "assigned_user_id" in field_priorities and current_owner is not None:
                user_id = _user_id_for_email(db, dev.assigned_user_email)
                if user_id is not None:
                    incoming_rank = _field_rank("assigned_user_id", dev.source, field_priorities)
                    current_rank = _field_rank("assigned_user_id", current_owner, field_priorities)
                    if incoming_rank > current_rank or (incoming_rank == current_rank and current_owner == dev.source):
                        asset.assigned_user_id = user_id
                        owners["assigned_user_id"] = dev.source
                        released.discard("assigned_user_id")

    if dev.last_seen and (asset.last_seen is None or dev.last_seen > asset.last_seen):
        asset.last_seen = dev.last_seen

    changed_attrs = False
    if owners != (attributes.get("field_sources") or {}):
        if owners:
            attributes["field_sources"] = owners
        else:
            attributes.pop("field_sources", None)
        changed_attrs = True
    if sorted(released) != sorted(set(attributes.get("released_overrides") or ())):
        if released:
            attributes["released_overrides"] = sorted(released)
        else:
            attributes.pop("released_overrides", None)
        changed_attrs = True
    if changed_attrs:
        asset.attributes = attributes or None  # new dict so SQLAlchemy sees the JSON change


def _subtype_for(dev: DiscoveredDevice) -> str | None:
    extra = dev.extra or {}
    if extra.get("form") == CLOUD_RESOURCE_FORM:  # 3.11.0 (Slice 2B): an Azure subscription, group or resource
        return "Subscription" if extra.get("kind") == "subscription" else "IaaS / PaaS"
    if extra.get("form") == "vm":  # vCenter (2.4.0)
        return "Virtual machine"
    if extra.get("is_server"):
        return "Server"
    if extra.get("form") == "mobile":
        return "Mobile device"
    if extra.get("is_portable"):
        return "Laptop"
    return None


CLOUD_RESOURCE_FORM = "cloud_resource"  # 3.11.0 (Slice 2B): app/connectors/azure.py cloud resources


def _new_asset(db: Session, dev: DiscoveredDevice, tags: _TagAllocator, note: str | None,
               company_id: int | None = None) -> Asset:
    dev = _asset_fields(dev)
    extra = dev.extra or {}
    cloud = extra.get("form") == CLOUD_RESOURCE_FORM
    category = "cloud_service" if cloud else ("virtual" if dev.is_virtual else "hardware")
    if cloud:  # "Key Vault: kv-payroll", named by the resource, never by its long id
        name = f"{extra.get('type_label') or 'Azure'}: {extra.get('resource_name') or dev.external_id}"
    elif dev.source == "aws":
        name = f"EC2 {extra['instance_id']}"
    elif dev.source == "crowdstrike":
        name = dev.hostname or dev.serial_number or "Falcon device"
    elif dev.source in asset_matching.ENDPOINT_SOURCES:
        # The internal external ID includes the tenant hostname. Keep it out of Staff views.
        name = dev.hostname or dev.serial_number or f"Computer {dev.external_id.rsplit(':', 1)[-1]}"
    else:
        name = dev.hostname or dev.serial_number or dev.external_id
    serial_val = _fit("serial_number", dev.serial_number) if _serial_key(dev.serial_number) else None
    ips_val = _clean_ips(dev.ip_addresses) or None
    assigned_id = _user_id_for_email(db, dev.assigned_user_email)
    initial_field_sources = {
        fname: dev.source
        for fname, fval in (
            ("os_name", _fit("os_name", dev.os_name)),
            ("os_version", _fit("os_version", dev.os_version)),
            ("ip_addresses", ips_val),
            ("serial_number", serial_val),
            ("hostname", _fit("hostname", dev.hostname)),
            ("manufacturer", _fit("manufacturer", dev.manufacturer)),
            ("model", _fit("model", dev.model)),
            ("assigned_user_id", assigned_id),
        )
        if fval not in (None, "", [])
    }
    asset = Asset(
        company_id=company_id,  # 2.47.0 design call 5: the connection's company (None: the first company)
        asset_tag=tags.allocate(category),
        name=name[:300],
        category=category,
        subtype=_subtype_for(dev),
        lifecycle_stage="in_use",
        discovered=True,
        source=dev.source,
        serial_number=serial_val,
        hostname=_fit("hostname", dev.hostname),
        entra_device_id=_fit("entra_device_id", dev.entra_device_id),
        mac_addresses=list(dict.fromkeys(m for m in (normalise_mac(x) for x in dev.mac_addresses or []) if m))[:MAX_LIST_ITEMS] or None,
        ip_addresses=ips_val,
        manufacturer=_fit("manufacturer", dev.manufacturer),
        model=_fit("model", dev.model),
        os_name=_fit("os_name", dev.os_name),
        os_version=_fit("os_version", dev.os_version),
        last_seen=dev.last_seen,
        assigned_user_id=assigned_id,
        attributes={"field_sources": initial_field_sources},
        notes=note,
    )
    db.add(asset)
    db.flush()
    return asset


# #537: the key that linked a source record to its asset, by the reason match_asset gives. A device matched through its
# own record keeps what the record already says (it was linked by an earlier run); a new asset is linked by the
# device's own id.
MATCHED_ON = {
    "entra_device_id": "entra_id",
    "bios_uuid": "bios_uuid",
    "cloud_instance_id": "cloud_instance_id",
    "edr_agent_id": "edr_agent_id",
    "serial": "serial",
    "mac": "mac",
    "hostname": "hostname",
}


def _connector_reconciliation_item(
    db: Session,
    *,
    company_id: int,
    integration: Integration,
    kind: str,
    dev: DiscoveredDevice,
    created_asset: Asset,
    reason: str,
    index: asset_matching.BatchedAssetIndex,
) -> ReconciliationQueueItem:
    """Capture candidates immediately, before subsequent devices change the index."""
    cand_ids: list[int] = [created_asset.id]
    q_reason = "ambiguous"
    match_key = ""
    match_value = ""

    _CANON_KEYS = {
        "serial": "serial_number",
        "mac": "mac_addresses",
        "hostname": "hostname",
        "entra_device_id": "entra_device_id",
        "bios_uuid": "bios_uuid",
        "cloud_instance_id": "cloud_instance_id",
        "edr_agent_id": "edr_agent_id",
    }

    if reason.startswith("conflict:"):
        other_tag, key, _why = _parse_conflict_reason(reason)
        q_reason = "conflict"
        match_key = _CANON_KEYS.get(key, key)[:60]
        raw_val = (
            _serial_key(dev.serial_number)
            if key == "serial"
            else _short(dev.hostname)
            if key == "hostname"
            else (sorted({m for m in (normalise_mac(x) for x in dev.mac_addresses or []) if m}) or [""])[0]
            if key == "mac"
            else asset_matching.normalise_bios_uuid(dev.bios_uuid)
            if key == "bios_uuid"
            else asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id)
            if key == "cloud_instance_id"
            else asset_matching.normalise_edr_agent_id(dev.edr_agent_id)
            if key == "edr_agent_id"
            else dev.external_id
        )
        match_value = (raw_val or dev.external_id).strip().lower()
        if kind == "crowdstrike" and key in ("serial", "edr_agent_id"):
            # The matching pass found exactly one company-scoped candidate by this
            # key. The sole addition since then is the asset just created.
            bucket = index.serial if key == "serial" else index.edr
            cand_ids.extend(bucket.get(match_value, set()) - {created_asset.id})
        else:
            other = db.query(Asset.id).filter(Asset.company_id == company_id, Asset.asset_tag == other_tag).first()
            if other is not None:
                cand_ids.append(other[0])
    else:
        # Exact same key precedence as match_asset(): entra -> bios -> cloud -> edr -> serial -> mac -> hostname
        for k_name, lookup_val, bucket in (
            ("entra_device_id", asset_matching.normalise_entra_id(dev.entra_device_id), index.entra),
            ("bios_uuid", asset_matching.normalise_bios_uuid(dev.bios_uuid), getattr(index, "bios", {})),
            ("cloud_instance_id", asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id), getattr(index, "cloud", {})),
            ("edr_agent_id", asset_matching.normalise_edr_agent_id(dev.edr_agent_id), getattr(index, "edr", {})),
            ("serial_number", _serial_key(dev.serial_number), index.serial),
        ):
            if lookup_val:
                hits = sorted(aid for aid in bucket.get(lookup_val, set()) if aid != created_asset.id)
                if len(hits) > 1:
                    match_key = k_name
                    match_value = lookup_val.lower()
                    cand_ids.extend(hits[:10])
                    break
        if not match_key and dev.mac_addresses:
            macs = {m for m in (normalise_mac(x) for x in dev.mac_addresses) if m}
            hits = sorted({aid for m in macs for aid in index.mac.get(m, set()) if aid != created_asset.id})
            if len(hits) > 1:
                match_key = "mac_addresses"
                match_value = sorted(macs)[0].lower()
                cand_ids.extend(hits[:10])
        if not match_key:
            short = _short(dev.hostname)
            if short:
                hits = sorted(aid for aid in index.host.get(short, set()) if aid != created_asset.id)
                if len(hits) > 1:
                    match_key = "hostname"
                    match_value = short.lower()
                    cand_ids.extend(hits[:10])

    match_value = (match_value or dev.external_id.strip().lower())[:300]
    # The review queue, including its deduplication key, is visible to register editors.
    # A second feed may also carry the same qualified Falcon ID.
    agent = asset_matching.normalise_edr_agent_id(dev.edr_agent_id) or ""
    falcon = kind == "crowdstrike"
    private_agent = falcon or agent.startswith("crowdstrike:")
    if (private_agent and match_key == "edr_agent_id") or (falcon and match_value == dev.external_id.lower()):
        match_value = asset_matching.falcon_reference(company_id, agent or f"crowdstrike:{dev.external_id}")
    fallback = created_asset.asset_tag if falcon else dev.external_id or created_asset.asset_tag
    return ReconciliationQueueItem(
        company_id=company_id,
        source_kind=kind[:30],
        integration_id=integration.id,
        status="open",
        reason=q_reason[:40],
        incoming_label=(dev.hostname or dev.serial_number or fallback)[:300],
        incoming_payload={
            "source": kind,
            **({} if falcon else {"external_id": dev.external_id}),
            "hostname": dev.hostname,
            "serial_number": dev.serial_number,
            "entra_device_id": dev.entra_device_id,
            "bios_uuid": dev.bios_uuid,
            "cloud_instance_id": dev.cloud_instance_id,
            **({} if private_agent else {"edr_agent_id": dev.edr_agent_id}),
            "detail": reason,
        },
        candidate_asset_ids=sorted(set(cand_ids)),
        match_key=match_key[:60],
        match_value=match_value,
    )


def _enqueue_connector_reconciliation(db: Session, items: list[ReconciliationQueueItem]) -> list[dict]:
    """Deduplicate one bounded batch under the sync lock. Return only newly opened disputes."""
    sample = items[0]
    keys = {(item.match_key, item.match_value) for item in items}
    existing = db.query(ReconciliationQueueItem).filter(
        ReconciliationQueueItem.company_id == sample.company_id,
        ReconciliationQueueItem.source_kind == sample.source_kind,
        ReconciliationQueueItem.integration_id == sample.integration_id,
        ReconciliationQueueItem.status == "open",
        tuple_(ReconciliationQueueItem.match_key, ReconciliationQueueItem.match_value).in_(keys),
    )
    opened = {(row.match_key, row.match_value): row for row in existing}
    created = []
    for item in items:
        key = item.match_key, item.match_value
        prior = opened.get(key)
        if prior is not None:
            prior.candidate_asset_ids = sorted(set(prior.candidate_asset_ids or ()) | set(item.candidate_asset_ids))
            continue
        opened[key] = item
        created.append(item)
    db.add_all(created)
    db.flush()
    return [
        {"queue_item_id": item.id, "source_kind": item.source_kind, "reason": item.reason,
         "candidate_asset_ids": list(item.candidate_asset_ids)}
        for item in created
    ]


def _upsert_record(db: Session, dev: DiscoveredDevice, asset_id: int | None,
                   integration: Integration | None = None, matched_on: str | None = None,
                   *, records: _SnapshotRecords | None = None) -> None:
    """Create or refresh the device's source record, and flush it.

    The flush matters (2.12.0 review fix): sessions run with autoflush off, so an unflushed record
    is invisible to the SQL queries later in the same run. The weak-key conflict check could miss
    that this run already linked another device to the asset, and device_security.store() did not
    find the record of a device matched to an asset that needed no change (nothing else flushed),
    so its counts were dropped on the tool's first sync.
    """
    record = (records.exact.get(dev.external_id) if records is not None
              else _record_query(db, dev, integration).first())
    if record is None:
        # first_listed_at (2.8.0): the coverage gap alerts' grace period runs from here.
        record = SourceRecord(source=dev.source, external_id=dev.external_id, first_listed_at=utcnow(),
                              integration_id=integration.id if integration is not None else None)
        db.add(record)
    if records is not None:
        records.exact[dev.external_id] = record
        if record.asset_id is not None:
            records.linked.setdefault(record.asset_id, set()).discard(dev.external_id)
        if asset_id is not None:
            records.linked.setdefault(asset_id, set()).add(dev.external_id)
    record.asset_id = asset_id
    if matched_on and asset_id is not None:
        record.matched_on = matched_on
    b_val = asset_matching.normalise_bios_uuid(dev.bios_uuid)
    c_val = asset_matching.normalise_cloud_instance_id(dev.cloud_instance_id)
    e_val = asset_matching.normalise_edr_agent_id(dev.edr_agent_id)
    endpoint = dev.source in asset_matching.ENDPOINT_SOURCES
    if b_val or not endpoint:
        record.bios_uuid = b_val[:100] if b_val else None
    record.cloud_instance_id = c_val[:200] if c_val else None
    record.edr_agent_id = e_val[:200] if e_val else None
    checkpoint = (record.payload or {}).get("inventory_scan")
    payload = _json_safe(asdict(dev))
    if dev.source == "crowdstrike":
        # Keep the tenant-qualified IDs in matching columns, out of the queryable evidence.
        payload.pop("external_id", None)
        payload.pop("edr_agent_id", None)
    if checkpoint:
        payload["inventory_scan"] = checkpoint
    record.payload = _bound_payload(payload)
    # A missing endpoint check-in must not turn a stale device into a fresh one.
    if dev.last_seen is not None or not endpoint:
        record.last_seen = dev.last_seen
    record.synced_at = utcnow()
    record.retired_in_source = bool(dev.retired_in_source)  # 2.7.0: never counts as "seen" (app/connectors/services/sightings.py)
    db.flush()


# Kept exported for legacy callers/tests (link_rules, test_advisory_lock_ids); run_sync() uses
# INTEGRATION_SYNC_LOCK_CLASS + bounded MATCH_KEY_LOCK_CLASS + ascending Asset.id FOR UPDATE (Wave 12).
from app.platform.services.lock_ids import RECONCILE_LOCK_ID  # noqa: E402,F401  (registry, #411)
MAX_EXTERNAL_ID = 200  # SourceRecord.external_id
MAX_PAYLOAD_BYTES = 32_768  # cap SourceRecord.payload JSON size so oversized vendor extras never bloat JSONB


def _bound_payload(payload: dict) -> dict:
    """Strictly bound serialized ``SourceRecord.payload`` to ``MAX_PAYLOAD_BYTES``."""
    import json

    def _size(obj: dict) -> int:
        return len(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    if _size(payload) <= MAX_PAYLOAD_BYTES:
        return payload

    def _trim_val(v):
        if isinstance(v, str) and len(v) > 256:
            return v[:256]
        if isinstance(v, list):
            return [_trim_val(item) for item in v[:50]]
        if isinstance(v, dict):
            return {k: _trim_val(val) for k, val in list(v.items())[:100]}
        return v

    out = dict(payload)
    for list_key in ("ip_addresses", "mac_addresses"):
        if isinstance(out.get(list_key), list) and len(out[list_key]) > MAX_LIST_ITEMS:
            out[list_key] = out[list_key][:MAX_LIST_ITEMS]
    if isinstance(out.get("extra"), dict):
        trimmed = {k: _trim_val(v) for k, v in out["extra"].items()}
        out["extra"] = trimmed
        if _size(out) > MAX_PAYLOAD_BYTES:
            # Iteratively drop the largest extra keys until within budget
            sized_keys = sorted(
                trimmed.keys(),
                key=lambda k: len(json.dumps(trimmed[k], separators=(",", ":"), ensure_ascii=False).encode("utf-8")),
                reverse=True,
            )
            for k in sized_keys:
                trimmed.pop(k, None)
                if _size(out) <= MAX_PAYLOAD_BYTES:
                    break
    return out


# --------------------------------------------------------------------- sync
def run_sync(db: Session, integration: Integration, connector: Connector, actor: str, run_id: int | None = None) -> SyncResult:
    """Fetch from the connector and apply to the session. Does not commit."""
    kind = integration.kind
    from app.register.services import lifecycle
    from app.connectors.services import software_inventory

    lifecycle.set_actor(db, f"connector:{kind}")  # #201: the stage history says which connector; a sync is not held to the map
    result = SyncResult()
    seen_ids: set[str] = set()
    # Only private temporary staging writes may precede the reconciliation lock.
    pending = snapshots.begin(integration, connector, run_id)
    devices = list(connector.fetch_devices())
    snapshot = pending.capture(connector) if pending is not None else None
    # What the account could see in this run (#337): asked here, with the other network calls, never under the lock.
    scope_seen = getattr(connector, "scope_seen", None)
    scope = scope_seen() if callable(scope_seen) and kind in source_presence.SOURCE_LABELS else None
    # 3.10.0 (#520 Slice 1C): a tool whose manifest provides software posture builds per-device rollups while its
    # software streams; it is told first which titles the register refused, so it can count them.
    posture_on = software_posture.CAPABILITY in registry.capabilities(kind).provides
    if posture_on:
        try:
            connector.unapproved_titles = software_posture.unapproved_titles(db, company_id=integration.company_id)
        except AttributeError:  # a connector-like object that keeps no attributes
            pass
    inventory_on = (software_inventory.CAPABILITY in registry.capabilities(kind).provides
                    or getattr(connector, "inventory_feed", False))
    use_inventory = inventory_on or not posture_on
    if connector.provides_software:
        if use_inventory:
            if hasattr(connector, "inventory_checkpoints"):
                from app.platform import extensions

                checkpoints = extensions.load().capability("connectors.snow_checkpoints")
                if callable(checkpoints):
                    connector.inventory_checkpoints = checkpoints(db, integration)
            software_rows = connector.fetch_software()
            if kind in asset_matching.ENDPOINT_SOURCES:
                software_rows = snapshot.checked_software(software_rows)
            software_inventory.stage(db, software_rows, kind)
            if getattr(connector, "inventory_complete", False) is not True:
                raise ConnectorError("Software inventory incomplete. Previous observations retained.")
        elif posture_on:
            software_gate.drain(connector.fetch_software())
    # Vulnerability and end-of-life counts (2.11.0) are fetched here too, before any write. A failure
    # leaves the previous counts and becomes a run note; it never fails the device sync.
    security, security_error = None, None
    fetch_counts = getattr(connector, "fetch_security_counts", None)  # review fix: not every connector-like object has it
    if kind in device_security.SOURCES and callable(fetch_counts):
        try:
            security = fetch_counts()
        except ConnectorError as exc:
            security_error = _scrub(str(exc), getattr(connector, "secrets", {}))
    posture, posture_error = None, None
    fetch_posture = getattr(connector, "fetch_software_posture", None)
    if posture_on and callable(fetch_posture):
        try:
            posture = fetch_posture()
        except ConnectorError as exc:
            posture_error = _scrub(str(exc), getattr(connector, "secrets", {}))
    # Wave 12 (Item 20): lock per-integration (so independent connectors write concurrently) followed
    # by bounded striped match-key locks in ascending order (so two connectors or CSV + Intune
    # discovering the exact same brand-new machine serialise cleanly without exhausting PostgreSQL's
    # shared lock table or deadlocking).
    db.execute(
        text("SELECT pg_advisory_xact_lock(:c, :k)"),
        {"c": INTEGRATION_SYNC_LOCK_CLASS, "k": int(integration.id)},
    )
    if pending is not None:
        snapshots.apply_locked(db, pending, snapshot, devices, actor)
        result.partial = snapshot.partial
        result.notes.extend(_scrub(note, connector.secrets) for note in snapshot.notes)
        if pending.attr == "directory_snapshot":
            def count(stream: str) -> str:
                status = snapshot.status(stream)
                return str(len(getattr(snapshot, stream))) if status in ("collected", "empty") else status.replace("_", " ")

            result.notes.insert(0, f"Accounts: {count('accounts')}. Groups: {count('groups')}. "
                                f"Applications or workloads: {count('workloads')}.")
            return result
    if integration.kind in source_presence.SOURCE_LABELS and not result.partial:
        source_presence.record_scope(db, integration.id, scope)  # for the retire step (#337); None clears an older one
    company_id = integration.company_id
    lock_company_id = company_id if company_id is not None else 1
    asset_matching.acquire_match_key_locks(
        db,
        asset_matching.match_key_hashes_for_devices(lock_company_id, devices),
    )
    if kind == "snow":
        from app.platform import extensions

        adopt = extensions.load().capability("connectors.snow_adopt_report_keys")
        if callable(adopt):
            adopt(db, integration, devices)
    try:
        index = _Index(db, company_id, devices=devices)
    except TypeError:  # legacy test stub (_StubIndex) accepting (db, company_id) only
        index = _Index(db, company_id)
    tags = _TagAllocator(db)
    # Devices that have ever been checked out get their assigned user from check-outs only. Read
    # once, and only when a device is matched, so a software-only pass runs no extra query.
    checked_out: set[int] | None = None
    field_priorities: dict[str, dict[str, int]] | None = None
    counted_ids: set[str] = set()  # listed and not retired in the tool: the devices counts are kept for
    too_long = 0

    # Phase A: filter & resolve each device to either a matched existing asset id or a new creation,
    # then lock all matched existing Asset rows in strict ascending Asset.id order (FOR UPDATE +
    # populate_existing) BEFORE mutating any row. This eliminates both disjoint-key deadlocks and
    # Read Committed lost updates on attributes["field_sources"]/mac_addresses, AND lets us lock
    # tag_counters ONLY for categories that actually allocate new tags (keeping steady-state syncs
    # 100% non-blocking on tag_counters).
    valid_devices: list[DiscoveredDevice] = []
    for dev in devices:
        if dev.source != kind:
            raise ConnectorError(f"Connector returned source '{dev.source}', expected '{kind}'.")
        if not dev.external_id or dev.external_id in seen_ids:
            continue
        if pending is not None and result.partial and dev.retired_in_source:
            result.skipped += 1
            continue
        if len(dev.external_id) > MAX_EXTERNAL_ID:
            too_long += 1
            continue
        seen_ids.add(dev.external_id)
        if not dev.retired_in_source:
            counted_ids.add(dev.external_id)
        result.fetched += 1
        valid_devices.append(dev)

    # Pre-lock all matched existing Asset rows in one strict ascending Asset.id FOR UPDATE pass,
    # followed by one sorted tag_counters pre-lock pass. This upholds the global lock hierarchy
    # (MATCH_KEY -> Asset.id ASC -> tag_counters prefix ASC) against concurrent syncs and CSV imports.
    records = _snapshot_records(db, integration.id, seen_ids, index) if pending is not None else None
    matched_asset_ids: set[int] = set()
    creation_categories: set[str] = set()
    new_virtuals = new_endpoints = 0
    for dev in valid_devices:
        cand, _reason = match_asset(db, dev, index, integration, enforce_scope=pending is not None, records=records)
        if cand is not None:
            matched_asset_ids.add(cand.id)
        elif not dev.retired_in_source:
            extra = dev.extra or {}
            if extra.get("form") == CLOUD_RESOURCE_FORM:
                creation_categories.add("cloud_service")
            elif dev.is_virtual:
                creation_categories.add("virtual")
                new_virtuals += 1
            else:
                creation_categories.add("hardware")
                new_endpoints += 1

    if matched_asset_ids:
        sorted_ids = sorted(matched_asset_ids)
        for start in range(0, len(sorted_ids), asset_matching.MATCH_BATCH_SIZE):
            chunk = sorted_ids[start:start + asset_matching.MATCH_BATCH_SIZE]
            locked_assets = (
                db.query(Asset)
                .filter(Asset.id.in_(chunk))
                .order_by(Asset.id.asc())
                .with_for_update()
                .populate_existing()
                .all()
            )

            if records is not None:
                if len(locked_assets) != len(chunk):
                    raise ConnectorError("A matched asset changed during this sync. Start a new sync.")
                records.assets.update((a.id, a) for a in locked_assets)

    if creation_categories and hasattr(tags, "prelock_categories"):
        tags.prelock_categories(creation_categories)
    if kind == "aws" and new_virtuals > 1 and hasattr(tags, "reserve"):
        tags.reserve("virtual", new_virtuals)
    if kind in asset_matching.ENDPOINT_SOURCES and new_endpoints > 1 and hasattr(tags, "reserve"):
        tags.reserve("hardware", new_endpoints)

    disputes: list[ReconciliationQueueItem] = []
    dispute_events: list[dict] = []
    for dev in valid_devices:
        asset, reason = match_asset(db, dev, index, integration, enforce_scope=pending is not None, records=records)
        if asset is None:
            if dev.retired_in_source:
                _upsert_record(db, dev, None, integration, records=records)
                result.skipped += 1
                continue
            note = None
            if reason == "ambiguous":
                result.ambiguous += 1
                note = f"Created by {kind}: matched more than one existing asset. Review and merge by hand."
            elif reason.startswith("conflict:"):
                other_tag, key, why = _parse_conflict_reason(reason)
                result.conflicts += 1
                label = {
                    "hostname": "host name",
                    "serial": "serial number",
                    "bios_uuid": "BIOS UUID",
                    "cloud_instance_id": "cloud instance ID",
                    "edr_agent_id": "EDR agent ID",
                }.get(key, "MAC address")
                note = (f"Created by {kind}: same {label} as {other_tag} but {why}, so treated as a different "
                        f"device. If they are the same machine, merge by hand.")
                if kind == "crowdstrike":
                    # The other asset can be outside a reader’s tag or company scope.
                    note = f"Falcon reported conflicting {label} evidence. Review before merging."
            asset = _new_asset(db, dev, tags, note, company_id)
            index.add_asset(asset)
            if hasattr(index, "add_source_keys"):
                index.add_source_keys(asset.id, dev.bios_uuid, dev.cloud_instance_id, dev.edr_agent_id)
                if hasattr(index, "source_keys_loaded"):
                    index.source_keys_loaded.add(asset.id)
            _upsert_record(db, dev, asset.id, integration, matched_on="external_id", records=records)
            if reason == "ambiguous" or reason.startswith("conflict:"):
                disputes.append(_connector_reconciliation_item(
                    db,
                    company_id=asset.company_id,
                    integration=integration,
                    kind=kind,
                    dev=dev,
                    created_asset=asset,
                    reason=reason,
                    index=index,
                ))
                if kind != "crowdstrike":
                    for data in _enqueue_connector_reconciliation(db, disputes):
                        webhook_events.emit(db, asset.company_id, "reconciliation.dispute_opened", data)
                    disputes.clear()
                elif len(disputes) >= asset_matching.MATCH_BATCH_SIZE:
                    dispute_events.extend(_enqueue_connector_reconciliation(db, disputes))
                    disputes.clear()
            audit.record(db, actor, "create", "asset", asset.id,
                         f"Discovered {asset.asset_tag} ({asset.name}) from {kind}")
            result.created += 1
            continue

        if asset.lifecycle_stage in constants.INACTIVE_STAGES and not dev.retired_in_source:
            result.reappeared += 1
            result.notes.append(f"{asset.asset_tag} is {asset.lifecycle_stage} but {kind} still reports it.")
        before = asset_snapshot(asset)
        if not dev.retired_in_source:
            if checked_out is None:
                checked_out = {row[0] for row in db.query(AssetCheckout.asset_id).distinct().all()}
            if field_priorities is None:
                field_priorities = _resolve_field_priority(db, company_id or asset.company_id)
            _apply_device(
                db,
                asset,
                dev,
                assign=asset.id not in checked_out,
                field_priorities=field_priorities,
            )
        _upsert_record(db, dev, asset.id, integration, matched_on=MATCHED_ON.get(reason), records=records)
        index.add_asset(asset)
        if hasattr(index, "add_source_keys"):
            index.add_source_keys(asset.id, dev.bios_uuid, dev.cloud_instance_id, dev.edr_agent_id)
        changes = {k: v for k, v in audit.diff(before, asset_snapshot(asset)).items() if k not in NOISY_AUDIT_FIELDS}
        if changes:
            audit.record(db, actor, "update", "asset", asset.id,
                         f"Updated {asset.asset_tag} from {kind} (matched on {reason})", changes=changes)
            result.updated += 1
        else:
            result.unchanged += 1

    if disputes:
        dispute_events.extend(_enqueue_connector_reconciliation(db, disputes))
    if dispute_events:
        webhook_events.emit_many(db, company_id, "reconciliation.dispute_opened", dispute_events)
    if too_long:
        result.notes.append(f"{too_long} device(s) left out: the tool's identifier is longer than {MAX_EXTERNAL_ID} characters.")
    covered = counted_ids
    if not connector.provides_software and getattr(connector, "inventory_omissions", ()):
        result.partial = True
        result.notes.insert(0, f"{source_presence.SOFTWARE_INCOMPLETE} Collector did not send software coverage.")
    if use_inventory and connector.provides_software:
        covered = software_inventory.completed_scope(db, connector, counted_ids)
        if kind in asset_matching.ENDPOINT_SOURCES:
            snapshot.verify_rollups(covered, posture, connector.unapproved_titles)
        omissions = getattr(connector, "inventory_omissions", ())
        result.partial = result.partial or bool(omissions)
        additive = getattr(connector, "inventory_additive", False)
        if kind == "snow" and getattr(connector, "inventory_scope", None) is not None and not additive:
            from app.platform import extensions

            record_scans = extensions.load().capability("connectors.snow_record_scans")
            if callable(record_scans):
                posture = record_scans(db, integration, covered, devices)
        count = software_inventory.publish(db, integration, run_id, set() if additive else covered,
                                           complete=not result.partial)
        if omissions:
            detail = _scrub(", ".join(omissions), getattr(connector, "secrets", {}))
            result.notes.insert(0, f"{source_presence.SOFTWARE_INCOMPLETE} {len(covered)} of {len(counted_ids)} "
                                f"devices read. Previous evidence retained for omissions. {detail}"[:500])
        elif not count:
            result.notes.insert(0, f"Software inventory complete. No applications on {len(covered)} covered devices."
                                if covered else "Software inventory complete. No devices required a software read.")
        if additive:
            posture = security = None
    if connector.provides_software:
        skip_retire = (
            result.partial
            or bool(getattr(connector, "inventory_omissions", ()))
            or (posture_on and bool(posture_error))
        )
        retired, kept = (0, 0) if skip_retire else software_gate.retire_flat(db, kind, company_id, actor)
        result.software_retired = retired
        if retired or kept:
            result.notes.append(f"{retired} flat software row(s) retired: {kind} now reports software into the software "
                                f"catalogue and device rollups instead of separate software assets. "
                                f"{kept} kept because a person or the register uses them.")
    # 2.42.0: links the connector knows (a machine on its host), kept in step; people's links are never touched.
    # 3.11.0 (#521 Slice 2B): in a savepoint, so a broken link rule is logged and never fails the device sync.
    try:
        from app.platform import extensions

        refresh_links = extensions.load().capability("links.refresh")
        links = None
        if callable(refresh_links):
            with db.begin_nested():
                links = refresh_links(db, kind, devices, integration.id)
    except Exception:  # noqa: BLE001 - the assets this sync wrote must stand whatever the link rule does
        log.exception("Connector links for %s failed; the device sync is unaffected", kind)
        result.notes.append(f"{kind} links not updated: internal error. See the server log.")
    else:
        if links is not None and (links.added or links.removed):
            audit.record(db, actor, "link_sync", "integration", integration.id,
                         f"{kind} links: {links.added} added, {links.removed} removed")
    if pending is not None and pending.attr == "falcon_snapshot":
        from app.platform import extensions

        publish = extensions.load().capability("connectors.falcon_security")
        if not callable(publish):
            raise ConnectorError("The Falcon security service is unavailable.")
        publish(db, integration, snapshot, run_id=pending.run_id)
    if security_error:
        result.notes.append(f"Vulnerability and end-of-life counts not updated: {security_error}"[:400])
        if kind in device_security.SOURCES and covered:
            device_security.mark_incomplete(db, kind, covered, integration_id=integration.id)
    elif security is not None:
        # Three-valued evidence (#115): listed devices absent from sparse exports preserve prior dated
        # counts as missing_row (never overwritten with fake zeros); partial runs mark incomplete_import.
        security_complete = not result.partial and (
            bool(getattr(connector, "inventory_complete", True))
            if getattr(connector, "provides_software", False)
            else True
        )
        device_security.store(db, kind, security, covered, integration_id=integration.id, complete=security_complete)
    exposure_batch = getattr(connector, "exposure_batch", None)
    if exposure_batch is not None and kind in ("tenable", "defender") and run_id is not None:
        from app.platform import extensions

        ingest = extensions.load().capability("exposures.vulnerabilities")
        if callable(ingest):
            note = ingest(db, integration, exposure_batch, run_id=run_id, listed=counted_ids,
                          complete=not (result.partial or security_error or posture_error or too_long)
                          and len(seen_ids) == len(devices))
            if note:
                result.notes.append(note)
    if posture_error:
        result.notes.append(f"Endpoint software posture not updated: {posture_error}"[:400])
    elif posture is not None:
        # As the counts above: devices the tool reports as retired keep their last rollup, marked stale.
        software_posture.store(db, kind, posture, covered, integration_id=integration.id,
                               mark_missing=(kind in asset_matching.ENDPOINT_SOURCES
                                             or getattr(connector, "inventory_scope", None) is None))
    if pending is not None and result.partial:
        # source_presence treats a software-only warning as a complete device list.
        # A partial snapshot never constitutes proof of absence, even with software omissions.
        result.notes.insert(0, "Connector evidence incomplete. Previous evidence retained for unread items.")
    return result


def _scrub(message: str, secrets: dict) -> str:
    for value in (secrets or {}).values():
        if isinstance(value, str) and len(value) >= 4:
            message = message.replace(value, "***")
    return message[:1000]


def run_is_alive(db: Session, run_id: int) -> bool:
    """True while some connection to this database holds the run's lock (the sync is still going)."""
    return bool(db.execute(text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        " AND classid = CAST(:c AS oid) AND objid = CAST(:o AS oid) AND objsubid = 2)"
    ), {"c": RUN_LOCK_CLASS, "o": run_id}).scalar())


def abandon_dead_runs(db: Session) -> int:
    """Mark every running sync whose process is gone as abandoned. Flushes; the caller commits.

    Safe from any process at any time (start-up, the CLI, before a sync): a live sync holds its lock.
    """
    count = 0
    for run in db.query(IntegrationRun).filter(IntegrationRun.status == "running").all():
        if run_is_alive(db, run.id):
            continue
        run.status, run.error, run.finished_at = "error", ABANDONED, utcnow()
        integration = db.get(Integration, run.integration_id)
        if integration is not None and integration.last_status == "running":
            integration.last_status = "error"
        count += 1
    db.flush()
    return count


def _hold_run_lock(db: Session, run_id: int):
    """Take the run's lock on a connection of its own and return the connection (idle, not in a transaction)."""
    bind = db.get_bind()
    conn = bind.connect() if isinstance(bind, Engine) else bind.engine.connect()
    conn.execute(text("SELECT pg_advisory_lock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": run_id})
    conn.commit()  # the lock is session level: it stays; the connection waits idle, not idle in transaction
    return conn


def _release_run_lock(conn, run_id: int) -> None:
    """Release the run's lock. If that fails, the connection is thrown away instead of going back to the
    pool, because a pooled connection still holding the lock would make the run look alive for ever."""
    try:
        conn.execute(text("SELECT pg_advisory_unlock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": run_id})
        conn.commit()
    except Exception:  # noqa: BLE001 - a broken connection: drop it, PostgreSQL then frees the lock
        conn.invalidate()
    finally:
        conn.close()


def execute_sync(db: Session, integration: Integration, connector: Connector, actor: str) -> IntegrationRun | None:
    """Run one sync atomically and record it. Never raises for connector failures; the run says what happened.

    Returns None when the run row or the integration was deleted while the sync was running.
    """
    # Write first so the check below is atomic: PostgreSQL takes a row lock on this integration, so a second "Sync now" for the same integration waits here
    # until this one has committed its running row, then sees it.
    db.execute(update(Integration).where(Integration.id == integration.id)
               .values(last_status=Integration.last_status))
    running = (
        db.query(IntegrationRun)
        .filter(IntegrationRun.integration_id == integration.id, IntegrationRun.status == "running")
        .order_by(IntegrationRun.id.desc())
        .first()
    )
    if running and run_is_alive(db, running.id):
        db.rollback()  # release the lock taken above
        raise ValueError("A sync for this connector is already running.")
    if running:
        running.status, running.error, running.finished_at = "error", ABANDONED, utcnow()

    run = IntegrationRun(integration_id=integration.id, status="running")
    db.add(run)
    integration.last_status = "running"
    db.flush()
    # The run's lock is taken before its row is committed, so nobody can see the row without the lock.
    run_id, integration_id = run.id, integration.id
    lock_conn = _hold_run_lock(db, run_id)
    try:
        db.commit()
        finished = _finish_sync(db, integration, connector, actor, run_id, integration_id)
        # A partial run whose devices were all read counts too (source_presence.listing_read): the retire rule, the
        # link rules and the service desk check use device facts only.
        if finished is not None and registry.snapshot_attr(integration.kind) == "directory_snapshot":
            return finished
        if finished is not None and source_presence.listing_read(finished):
            _retire_missing_after(db, finished)
            _link_rules_after(db, finished)
            _query_catalog_after(db, finished)
            # #268 (call 20, Task X4): once per such sync, after its retire step, so a sent asset the sync retired
            # is confirmed at once rather than shown as "still listed" first.
            try:
                service_desk.check_after_sync(db)
                db.commit()
            except Exception as exc:  # noqa: BLE001 - the sync is already recorded ok; this hook must not undo that
                db.rollback()
                log.warning("Service desk check after the %s sync failed (%s)", integration.kind, type(exc).__name__)
        if finished is not None and integration.kind == "intune":
            _offboarding_after(db, integration, finished)
        return finished
    finally:
        _release_run_lock(lock_conn, run_id)


def _offboarding_after(db: Session, integration: Integration, run: IntegrationRun) -> None:
    """Wave 22 (Item 31): trigger closed-loop offboarding sync verification after an Intune sync."""
    from app.platform import extensions

    after = extensions.load().capability("offboarding.after_sync")
    if not callable(after):
        return
    sync_ok = run.status == "ok" and run.finished_at is not None
    reason = "" if sync_ok else f"sync finished with status '{run.status}'"
    try:
        after(
            db,
            source="intune",
            run_id=str(run.id),
            synced_at=run.finished_at,
            sync_ok=sync_ok,
            company_id=integration.company_id,
            incomplete_reason=reason,
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001 - never fail a completed sync
        db.rollback()
        log.warning("Offboarding sync verification after %s sync failed (%s)", integration.kind, type(exc).__name__)


def _link_rules_after(db: Session, run: IntegrationRun) -> None:
    """3.11.0 (#521 Slice 2B): the auto-link rules this kind triggers, in the
    connection's company, in a transaction of their own after the sync is recorded. Never fails the sync: a rule that
    raises is rolled back to its savepoint and logged, and a failure here at all is logged and rolled back."""
    from app.platform import extensions

    after = extensions.load().capability("links.after_event")
    if not callable(after):
        return
    integration = db.get(Integration, run.integration_id)
    if integration is None:
        return
    kind, company_id = integration.kind, integration.company_id
    try:
        after(db, kind, company_id)
        db.commit()
    except Exception:  # noqa: BLE001 - the sync is already recorded ok; this hook must not undo that
        db.rollback()
        log.exception("Auto-link rules after the %s sync failed", kind)


def _query_catalog_after(db: Session, run: IntegrationRun) -> None:
    """Refresh discovered ``AdapterFieldSchema`` paths post-commit outside ``RECONCILE_LOCK_ID`` (#631)."""
    from app.platform import extensions

    refresh = extensions.load().capability("query.refresh_catalog")
    if not callable(refresh):
        return
    integration = db.get(Integration, run.integration_id)
    if integration is None:
        return
    kind, company_id = integration.kind, integration.company_id
    try:
        refresh(db, kind, company_id)
        db.commit()
    except Exception:  # noqa: BLE001 - the sync is already recorded ok; catalog refresh never fails a sync
        db.rollback()
        log.exception("Adapter field catalog refresh after the %s sync failed", kind)


def _retire_missing_after(db: Session, run: IntegrationRun) -> None:
    """The connector's retire rule after a sync that read every device (2.21.0). Its own transaction: a failure
    here is noted on the run and never turns the sync into an error."""
    run_id = run.id
    integration = db.get(Integration, run.integration_id)
    if integration is None or integration.kind not in source_presence.SOURCE_LABELS:
        return
    try:
        outcome = source_presence.retire_missing_machines(db, integration)
    except Exception as exc:  # noqa: BLE001 - recorded on the run, the sync itself stays ok
        db.rollback()
        log.exception("Retiring missing machines failed for integration %s", integration.id)
        note = f"Retiring missing machines failed ({type(exc).__name__}). See the server log."
    else:
        parts = []
        if outcome.held:
            parts.append(outcome.held)
        elif outcome.retired:
            shown = ", ".join(outcome.retired[:20]) + (" and more" if len(outcome.retired) > 20 else "")
            parts.append(f"Retired {len(outcome.retired)} missing for too long: {shown}.")
        if outcome.out_of_scope:
            parts.append(f"{outcome.out_of_scope} due machine(s) were not retired: their subscription or datacentre "
                         "was not seen in this sync, or they are ESXi hosts while host import is off. "
                         "Retire them by hand if they are gone.")
        if not parts:
            return
        note = " ".join(parts)
    latest = db.get(IntegrationRun, run_id)
    if latest is None:
        return
    latest.error = ("; ".join(part for part in (latest.error, note) if part))[:1000]
    db.commit()


def _finish_sync(db: Session, integration: Integration, connector: Connector, actor: str, run_id: int,
                 integration_id: int) -> IntegrationRun | None:
    """Run the sync for an already-recorded run and record its result (execute_sync holds the run lock)."""
    original_kind, original_company = integration.kind, integration.company_id
    try:
        result = run_sync(db, integration, connector, f"connector:{integration.kind}", run_id=run_id)
    except Exception as exc:  # noqa: BLE001 - every failure must be recorded, then the run ends cleanly
        db.rollback()
        if isinstance(exc, ConnectorError):
            message = str(exc)
        else:
            log.exception("Sync failed for integration %s", integration_id)
            message = f"Internal error ({type(exc).__name__}). See the server log."
        if registry.snapshot_attr(original_kind) and not snapshots.current_failure(
                db, integration_id, original_company, original_kind, run_id):
            db.commit()
            return None
        err_run = db.get(IntegrationRun, run_id)
        err_integration = db.get(Integration, integration_id)
        if err_run is None or err_integration is None:
            # Deleted mid-sync: log and return quietly; there is nothing left to record against.
            log.warning("Integration %s or its run %s was deleted during the sync; result not recorded",
                        integration_id, run_id)
            db.commit()
            return None
        err_run.status = "error"
        err_run.error = _scrub(message, getattr(connector, "secrets", {}))
        err_run.finished_at = utcnow()
        err_integration.last_status = "error"
        err_integration.last_run_at = err_run.finished_at
        audit.record(db, actor, "sync", "integration", err_integration.id,
                     f"{err_integration.kind} sync failed: {err_run.error}"[:500])
        if registry.snapshot_attr(original_kind):
            notify_sources.connector_failure(db, actor, company_id=original_company)
        else:
            notify_sources.connector_failure(db, actor)
        db.commit()
        return err_run

    # The integration (and with it this run's row) may have been deleted while the connector was
    # paging (2.12.0 review fix): read both again from the database before writing to them.
    saved_run = db.get(IntegrationRun, run_id, populate_existing=True)
    saved_integration = db.get(Integration, integration_id, populate_existing=True)
    if saved_run is None or saved_integration is None:
        db.rollback()
        log.warning("Integration %s or its run %s was deleted during the sync; result not recorded",
                    integration_id, run_id)
        return None
    saved_run.status = "partial" if result.partial else "ok"
    saved_run.fetched, saved_run.created, saved_run.updated = result.fetched, result.created, result.updated
    saved_run.finished_at = utcnow()
    summary = (
        f"fetched {result.fetched}, created {result.created}, updated {result.updated}, unchanged {result.unchanged}, "
        f"skipped {result.skipped}, ambiguous {result.ambiguous}, conflicts {result.conflicts}, "
        f"reappeared {result.reappeared}, "
        f"software titles {result.software_titles}"
        + (f", software retired {result.software_retired}" if result.software_retired else "")
    )
    saved_run.error = ("; ".join(result.notes))[:1000] or None  # warnings, not failures
    saved_integration.last_status = saved_run.status
    saved_integration.last_run_at = saved_run.finished_at
    if saved_integration.first_synced_at is None:
        saved_integration.first_synced_at = saved_run.finished_at or saved_run.started_at
    audit.record(db, actor, "sync", "integration", saved_integration.id,
                 f"{saved_integration.kind} sync: {summary}"[:500])
    db.commit()
    return saved_run
