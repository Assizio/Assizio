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
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime

from sqlalchemy import Engine, func, text, update
from sqlalchemy.orm import Session

from app import constants
from app.connectors.base import Connector, ConnectorError, DiscoveredDevice, DiscoveredSoftware, normalise_mac
from app.models import Asset, AssetCheckout, Integration, IntegrationRun, SourceRecord, User, utcnow
from app.platform.services import audit
from app.connectors import registry
from app.connectors.services import device_security, software_gate, software_posture, source_presence
from app.collaboration.services import notify_sources, service_desk  # #268
from app.register.services.assets import MAX_LIST_ITEMS, asset_snapshot, next_asset_tag

log = logging.getLogger("assizio.reconcile")

# Higher wins for refreshed fields. Intune and Defender read the device itself. Configuration Manager
# (2.5.0) also reads it through its client, but reports the operating system as a less readable string
# ("Microsoft Windows NT Server 10.0"), so it ranks below Defender and above Snow. Azure (2.6.0) knows a
# virtual machine only from outside (the image's operating system type, "Windows" or "Linux"), so it
# ranks below vCenter and above Tenable's network guess.
SOURCE_PRIORITY = {constants.MANUAL_SOURCE: 1000, "intune": 40, "defender": 30, "configmgr": 25, "snow": 20,
                   "vcenter": 15, "azure": 12, "tenable": 10}
REFRESH_FIELDS = constants.CONNECTOR_REFRESH_FIELDS
FILL_FIELDS = ("serial_number", "hostname", "entra_device_id", "manufacturer", "model")
# Telemetry that changes on most syncs; left out of per-asset audit diffs to keep the log useful.
NOISY_AUDIT_FIELDS = {"last_seen", "ip_addresses", "attributes"}
MAX_SOFTWARE_TITLES = 5000
# Whether a sync marked running is still alive (2.14.0, docs/HOUSEKEEPING-SPEC.md): each sync holds a
# session-level advisory lock (class RUN_LOCK_CLASS, key the run id) on a connection of its own while it
# runs. PostgreSQL drops the lock when that connection ends, also when the process is killed or the
# container restarts, so a running row whose lock nobody holds belongs to a dead process. This replaces
# the 2-hour rule (STALE_RUN_SECONDS), which ended long syncs and let dead ones block for two hours.
from app.platform.services.lock_ids import RUN_LOCK_CLASS  # noqa: E402,F401  (registry, #411)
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
    if not hostname:
        return None
    short = hostname.strip().lower().split(".", 1)[0]
    return short or None


def _serial_key(serial: str | None) -> str | None:
    if not serial:
        return None
    key = serial.strip().lower()
    if key in constants.PLACEHOLDER_SERIALS or len(set(key)) == 1:  # one character repeated: "00000000"
        return None
    return key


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


class _Index:
    """In-memory lookups over device assets, kept current as the run creates assets. With ``company_id`` (2.47.0,
    design call 4) only that company's assets are candidates: matching never crosses companies."""

    def __init__(self, db: Session, company_id: int | None = None):
        self.entra: dict[str, set[int]] = defaultdict(set)
        self.serial: dict[str, set[int]] = defaultdict(set)
        self.mac: dict[str, set[int]] = defaultdict(set)
        self.host: dict[str, set[int]] = defaultdict(set)
        query = db.query(
            Asset.id, Asset.category, Asset.entra_device_id, Asset.serial_number, Asset.mac_addresses, Asset.hostname
        )
        if company_id is not None:
            query = query.filter(Asset.company_id == company_id)
        query = query.filter(Asset.merged_into_asset_id.is_(None))  # #537: a merged-away asset is never matched again
        rows = query.all()
        for row in rows:
            self._add(row.id, row.category, row.entra_device_id, row.serial_number, row.mac_addresses, row.hostname)

    def _add(self, asset_id, category, entra, serial, macs, hostname) -> None:
        if entra:
            self.entra[entra.strip().lower()].add(asset_id)
        if category not in constants.DEVICE_CATEGORIES:
            return
        key = _serial_key(serial)
        if key:
            self.serial[key].add(asset_id)
        for mac in macs or []:
            norm = normalise_mac(mac)
            if norm:
                self.mac[norm].add(asset_id)
        short = _short(hostname)
        if short:
            self.host[short].add(asset_id)

    def add_asset(self, asset: Asset) -> None:
        self._add(asset.id, asset.category, asset.entra_device_id, asset.serial_number, asset.mac_addresses, asset.hostname)


class _TagAllocator:
    """Asset tags for one sync run, through services.assets.next_asset_tag (locks and counts).

    The first tag per prefix rescans the table; later ones in the same run only bump the
    counter, which is safe because the first allocation took the write lock for the run.
    """

    def __init__(self, db: Session):
        self.db = db
        self.scanned: set[str] = set()

    def allocate(self, category: str) -> str:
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


def match_asset(db: Session, dev: DiscoveredDevice, index: _Index | None = None,
                integration: Integration | None = None) -> tuple[Asset | None, str]:
    """(asset, reason). reason in source_record / entra_device_id / serial / mac / hostname / none /
    ambiguous / "conflict:<tag>:<key>:<why>" (a weak-key match contradicted by a stronger identifier).
    With ``integration`` the record is the connection's own and candidates are its company's assets."""
    index = index or _Index(db, integration.company_id if integration is not None else None)
    record = _record_query(db, dev, integration).first()
    if record is not None and record.asset_id is not None:
        asset = db.get(Asset, record.asset_id)
        # Its own record wins whatever the asset's company: a person who moved the asset to another company made
        # that choice, and a connection never moves an asset back (design call 5).
        if asset is not None:
            return asset, "source_record"

    steps: list[tuple[str, set[int]]] = []
    if dev.entra_device_id:
        steps.append(("entra_device_id", index.entra.get(dev.entra_device_id.strip().lower(), set())))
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
        if len(candidates) == 1:
            asset = db.get(Asset, next(iter(candidates)))
            if asset is None:  # deleted while this sync ran: the index is stale, so the device matches nothing
                return None, "none"
            if reason in WEAK_KEYS:
                clash = _conflict(db, asset, dev, integration)
                if clash:
                    return None, f"conflict:{asset.asset_tag}:{reason}:{clash}"
            elif reason == "serial" and _entra_differs(asset, dev):
                return None, f"conflict:{asset.asset_tag}:serial:different Entra device id"
            return asset, reason
        if len(candidates) > 1:
            return None, "ambiguous"
    return None, "none"


WEAK_KEYS = ("mac", "hostname")


def _entra_differs(asset: Asset, dev: DiscoveredDevice) -> bool:
    """Both carry an Entra device id and they are not the same (case and spaces aside)."""
    return bool(asset.entra_device_id and dev.entra_device_id
                and asset.entra_device_id.strip().lower() != dev.entra_device_id.strip().lower())


def _conflict(db: Session, asset: Asset, dev: DiscoveredDevice, integration: Integration | None = None) -> str | None:
    """Why ``asset`` cannot be ``dev`` despite a weak-key match, or None if nothing contradicts it."""
    mine, theirs = _serial_key(asset.serial_number), _serial_key(dev.serial_number)
    if mine and theirs and mine != theirs:
        return "different serial number"
    if _entra_differs(asset, dev):
        return "different Entra device id"
    other = db.query(SourceRecord.id).filter(SourceRecord.asset_id == asset.id,
                                             SourceRecord.external_id != dev.external_id)
    other_row = (other.filter(SourceRecord.integration_id == integration.id) if integration is not None
                 else other.filter(SourceRecord.source == dev.source)).first()
    if other_row is not None:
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


def _apply_device(db: Session, asset: Asset, dev: DiscoveredDevice, assign: bool = True) -> None:
    """Apply the field-ownership rules for one matched device.

    ``assign`` False leaves the assigned user alone: check-outs and returns decide it for a device
    that has ever been checked out (2.12.0 review fix), so a sync cannot hand a returned laptop
    back to the person who returned it.
    """
    attributes = dict(asset.attributes or {})
    owners = dict(attributes.get("field_sources") or {})
    priority = SOURCE_PRIORITY.get(dev.source, 0)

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
        if current_owner is None or priority >= SOURCE_PRIORITY.get(current_owner, 0) or getattr(asset, name) in (None, "", []):
            setattr(asset, name, list(incoming) if isinstance(incoming, list) else _fit(name, incoming))
            owners[name] = dev.source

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
        if incoming and not getattr(asset, name):
            setattr(asset, name, _fit(name, incoming))

    if assign and asset.assigned_user_id is None:
        user_id = _user_id_for_email(db, dev.assigned_user_email)
        if user_id is not None:
            asset.assigned_user_id = user_id

    if dev.last_seen and (asset.last_seen is None or dev.last_seen > asset.last_seen):
        asset.last_seen = dev.last_seen

    if owners != (attributes.get("field_sources") or {}):
        attributes["field_sources"] = owners
        asset.attributes = attributes  # new dict so SQLAlchemy sees the JSON change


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
    extra = dev.extra or {}
    cloud = extra.get("form") == CLOUD_RESOURCE_FORM
    category = "cloud_service" if cloud else ("virtual" if dev.is_virtual else "hardware")
    if cloud:  # "Key Vault: kv-payroll", named by the resource, never by its long id
        name = f"{extra.get('type_label') or 'Azure'}: {extra.get('resource_name') or dev.external_id}"
    else:
        name = dev.hostname or dev.serial_number or dev.external_id
    asset = Asset(
        company_id=company_id,  # 2.47.0 design call 5: the connection's company (None: the first company)
        asset_tag=tags.allocate(category),
        name=name[:300],
        category=category,
        subtype=_subtype_for(dev),
        lifecycle_stage="in_use",
        discovered=True,
        source=dev.source,
        serial_number=_fit("serial_number", dev.serial_number) if _serial_key(dev.serial_number) else None,
        hostname=_fit("hostname", dev.hostname),
        entra_device_id=_fit("entra_device_id", dev.entra_device_id),
        mac_addresses=list(dict.fromkeys(m for m in (normalise_mac(x) for x in dev.mac_addresses or []) if m))[:MAX_LIST_ITEMS] or None,
        ip_addresses=_clean_ips(dev.ip_addresses) or None,
        manufacturer=_fit("manufacturer", dev.manufacturer),
        model=_fit("model", dev.model),
        os_name=_fit("os_name", dev.os_name),
        os_version=_fit("os_version", dev.os_version),
        last_seen=dev.last_seen,
        assigned_user_id=_user_id_for_email(db, dev.assigned_user_email),
        attributes={"field_sources": {name: dev.source for name in REFRESH_FIELDS if getattr(dev, name)}},
        notes=note,
    )
    db.add(asset)
    db.flush()
    return asset


# #537: the key that linked a source record to its asset, by the reason match_asset gives. A device matched through its
# own record keeps what the record already says (it was linked by an earlier run); a new asset is linked by the
# device's own id.
MATCHED_ON = {"entra_device_id": "entra_id", "serial": "serial", "mac": "mac", "hostname": "hostname"}


def _upsert_record(db: Session, dev: DiscoveredDevice, asset_id: int | None,
                   integration: Integration | None = None, matched_on: str | None = None) -> None:
    """Create or refresh the device's source record, and flush it.

    The flush matters (2.12.0 review fix): sessions run with autoflush off, so an unflushed record
    is invisible to the SQL queries later in the same run. The weak-key conflict check could miss
    that this run already linked another device to the asset, and device_security.store() did not
    find the record of a device matched to an asset that needed no change (nothing else flushed),
    so its counts were dropped on the tool's first sync.
    """
    record = _record_query(db, dev, integration).first()
    if record is None:
        # first_listed_at (2.8.0): the coverage gap alerts' grace period runs from here.
        record = SourceRecord(source=dev.source, external_id=dev.external_id, first_listed_at=utcnow(),
                              integration_id=integration.id if integration is not None else None)
        db.add(record)
    record.asset_id = asset_id
    if matched_on and asset_id is not None:
        record.matched_on = matched_on
    checkpoint = (record.payload or {}).get("inventory_scan")
    payload = _json_safe(asdict(dev))
    if checkpoint:
        payload["inventory_scan"] = checkpoint
    record.payload = _bound_payload(payload)
    record.last_seen = dev.last_seen
    record.synced_at = utcnow()
    record.retired_in_source = bool(dev.retired_in_source)  # 2.7.0: never counts as "seen" (app/connectors/services/sightings.py)
    db.flush()


# One reconciliation at a time across every connector (2.12.0 review fix). Each sync locks only its
# own integration row, so two connectors syncing together could both create an asset for the same
# new machine, and their tag allocations could deadlock on tag_counters. Taken after the fetch, so
# the slow vendor calls still run side by side; released when the sync's transaction ends.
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
    devices = list(connector.fetch_devices())
    # What the account could see in this run (#337): asked here, with the other network calls, never under the lock.
    scope_seen = getattr(connector, "scope_seen", None)
    scope = scope_seen() if callable(scope_seen) and kind in source_presence.SOURCE_LABELS else None
    # 3.10.0 (#520 Slice 1C): a tool whose manifest provides software posture builds per-device rollups while its
    # software streams; it is told first which titles the register refused, so it can count them.
    posture_on = software_posture.CAPABILITY in registry.capabilities(kind).provides
    if posture_on:
        try:
            connector.unapproved_titles = software_posture.unapproved_titles(db)
        except AttributeError:  # a connector-like object that keeps no attributes
            pass
    inventory_on = (software_inventory.CAPABILITY in registry.capabilities(kind).provides
                    or getattr(connector, "inventory_feed", False))
    software = None
    if connector.provides_software:
        if inventory_on:
            if hasattr(connector, "inventory_checkpoints"):
                from app.platform import extensions

                checkpoints = extensions.load().capability("connectors.snow_checkpoints")
                if callable(checkpoints):
                    connector.inventory_checkpoints = checkpoints(db, integration)
            software_inventory.stage(db, connector.fetch_software(), kind)
            if getattr(connector, "inventory_complete", False) is not True:
                raise ConnectorError("Software inventory incomplete. Previous observations retained.")
        elif posture_on:
            software_gate.drain(connector.fetch_software())
        else:
            software = aggregate_software(connector.fetch_software())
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
    # The lookups are built after the fetch so assets created by hand while the connector
    # was paging are matched by this run instead of duplicated. The reconcile lock comes first, so
    # another connector's sync that is writing finishes before this run reads the register.
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": RECONCILE_LOCK_ID})
    if integration.kind in source_presence.SOURCE_LABELS:
        source_presence.record_scope(db, integration.id, scope)  # for the retire step (#337); None clears an older one
    company_id = integration.company_id
    if kind == "snow":
        from app.platform import extensions

        adopt = extensions.load().capability("connectors.snow_adopt_report_keys")
        if callable(adopt):
            adopt(db, integration, devices)
    index = _Index(db, company_id)
    tags = _TagAllocator(db)
    # Devices that have ever been checked out get their assigned user from check-outs only. Read
    # once, and only when a device is matched, so a software-only pass runs no extra query.
    checked_out: set[int] | None = None
    counted_ids: set[str] = set()  # listed and not retired in the tool: the devices counts are kept for
    too_long = 0

    for dev in devices:
        if dev.source != kind:
            raise ConnectorError(f"Connector returned source '{dev.source}', expected '{kind}'.")
        if not dev.external_id or dev.external_id in seen_ids:
            continue
        if len(dev.external_id) > MAX_EXTERNAL_ID:
            # Cut to fit, it would never be found again by its full id and the next sync would
            # fail on the unique key; such a device is left out and counted in the run's notes.
            too_long += 1
            continue
        seen_ids.add(dev.external_id)
        if not dev.retired_in_source:
            counted_ids.add(dev.external_id)
        result.fetched += 1

        asset, reason = match_asset(db, dev, index, integration)
        if asset is None:
            if dev.retired_in_source:
                _upsert_record(db, dev, None, integration)
                result.skipped += 1
                continue
            note = None
            if reason == "ambiguous":
                result.ambiguous += 1
                note = f"Created by {kind}: matched more than one existing asset. Review and merge by hand."
            elif reason.startswith("conflict:"):
                _, other_tag, key, why = reason.split(":", 3)
                result.conflicts += 1
                label = {"hostname": "host name", "serial": "serial number"}.get(key, "MAC address")
                note = (f"Created by {kind}: same {label} as {other_tag} but {why}, so treated as a different "
                        f"device. If they are the same machine, merge by hand.")
            asset = _new_asset(db, dev, tags, note, company_id)
            index.add_asset(asset)
            _upsert_record(db, dev, asset.id, integration, matched_on="external_id")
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
            _apply_device(db, asset, dev, assign=asset.id not in checked_out)
        _upsert_record(db, dev, asset.id, integration, matched_on=MATCHED_ON.get(reason))
        index.add_asset(asset)
        changes = {k: v for k, v in audit.diff(before, asset_snapshot(asset)).items() if k not in NOISY_AUDIT_FIELDS}
        if changes:
            audit.record(db, actor, "update", "asset", asset.id,
                         f"Updated {asset.asset_tag} from {kind} (matched on {reason})", changes=changes)
            result.updated += 1
        else:
            result.unchanged += 1

    if too_long:
        result.notes.append(f"{too_long} device(s) left out: the tool's identifier is longer than {MAX_EXTERNAL_ID} characters.")
    covered = counted_ids
    if not connector.provides_software and getattr(connector, "inventory_omissions", ()):
        result.partial = True
        result.notes.insert(0, f"{source_presence.SOFTWARE_INCOMPLETE} Collector did not send software coverage.")
    if inventory_on and connector.provides_software:
        covered = software_inventory.completed_scope(db, connector, counted_ids)
        omissions = getattr(connector, "inventory_omissions", ())
        result.partial = bool(omissions)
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
    if software is not None:
        result.software_titles = _sync_software(db, kind, software, tags, actor, result, company_id)
    elif posture_on and connector.provides_software:
        retired, kept = (0, 0) if result.partial else software_gate.retire_flat(db, kind, company_id, actor)
        result.software_retired = retired
        if retired or kept:
            result.notes.append(f"{retired} flat software row(s) retired: {kind} now reports software as a rollup on each "
                                f"device. {kept} kept because a person or the register uses them.")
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
    if posture_error:
        result.notes.append(f"Endpoint software posture not updated: {posture_error}"[:400])
    elif posture is not None:
        # As the counts above: devices the tool reports as retired keep their last rollup, marked stale.
        software_posture.store(db, kind, posture, covered, integration_id=integration.id,
                               mark_missing=getattr(connector, "inventory_scope", None) is None)
    return result


def aggregate_software(items: Iterable[DiscoveredSoftware]) -> dict[tuple[str, str], dict]:
    """Aggregate per-device software records into one entry per (vendor, name).

    Streams the connector output so a sync never holds one row per device in memory.
    The vendor is normalised once, here: surrounding spaces are stripped and a blank
    vendor becomes None, so " Microsoft " and "Microsoft" are one title.
    """
    titles: dict[tuple[str, str], dict] = {}
    for item in items:
        if not item.name:
            continue
        vendor = item.vendor.strip() if item.vendor and item.vendor.strip() else None
        key = ((vendor or "").lower(), item.name.strip().lower())
        entry = titles.setdefault(key, {"vendor": _fit("manufacturer", vendor), "name": item.name.strip()[:300],
                                        "versions": defaultdict(set),
                                        "devices": set(), "last_seen": None})
        device = item.device_external_id or ""
        entry["versions"][item.version or "unknown"].add(device)
        entry["devices"].add(device)
        if item.last_seen and (entry["last_seen"] is None or item.last_seen > entry["last_seen"]):
            entry["last_seen"] = item.last_seen
    return titles


def _sync_software(db: Session, kind: str, titles: dict, tags: _TagAllocator, actor: str, result: SyncResult,
                   company_id: int | None = None) -> int:
    """Store aggregated software: one software asset per (vendor, name), per company from 2.47.0 (design call 4)."""
    ranked = sorted(titles.values(), key=lambda e: len(e["devices"]), reverse=True)
    if len(ranked) > MAX_SOFTWARE_TITLES:
        result.notes.append(f"Software truncated to the {MAX_SOFTWARE_TITLES} most installed of {len(ranked)} titles.")
        ranked = ranked[:MAX_SOFTWARE_TITLES]

    # One query for the existing software assets instead of one per title: the dict is keyed
    # like the aggregation keys, and assets created below are added to it as they appear.
    existing: dict[tuple[str, str], Asset] = {}
    # Oldest first, and setdefault keeps the first: where duplicates already exist (left by the
    # old whitespace bug) the sync keeps updating the original row, as the old .first() did.
    software = db.query(Asset).filter(Asset.category == "software")
    if company_id is not None:
        software = software.filter(Asset.company_id == company_id)
    for existing_asset in software.order_by(Asset.id.asc()).all():
        if existing_asset.name and existing_asset.name.strip():
            existing.setdefault(((existing_asset.manufacturer or "").strip().lower(), existing_asset.name.strip().lower()), existing_asset)

    now = utcnow()
    for entry in ranked:
        vendor = entry["vendor"]
        key = ((vendor or "").strip().lower(), entry["name"].strip().lower())
        asset = existing.get(key)
        discovery = {
            "versions": {v: len(d) for v, d in sorted(entry["versions"].items())},
            "installed_on_devices": len(entry["devices"]),
            "synced_at": now.isoformat(),
        }
        if asset is None:
            asset = Asset(
                asset_tag=tags.allocate("software"), name=entry["name"][:300], category="software",
                company_id=company_id,
                subtype="Application", manufacturer=entry["vendor"], lifecycle_stage="in_use",
                discovered=True, source=kind, last_seen=entry["last_seen"] or now,
                attributes={"discovery": {kind: discovery}},
            )
            db.add(asset)
            db.flush()
            audit.record(db, actor, "create", "asset", asset.id, f"Discovered software {asset.asset_tag} ({asset.name}) from {kind}")
            existing[key] = asset
        else:
            attributes = dict(asset.attributes or {})
            per_source = dict(attributes.get("discovery") or {})
            per_source[kind] = discovery
            attributes["discovery"] = per_source
            asset.attributes = attributes
            seen = entry["last_seen"] or now
            if asset.last_seen is None or seen > asset.last_seen:
                asset.last_seen = seen
    return len(ranked)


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
        return finished
    finally:
        _release_run_lock(lock_conn, run_id)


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
    try:
        result = run_sync(db, integration, connector, f"connector:{integration.kind}", run_id=run_id)
    except Exception as exc:  # noqa: BLE001 - every failure must be recorded, then the run ends cleanly
        db.rollback()
        if isinstance(exc, ConnectorError):
            message = str(exc)
        else:
            log.exception("Sync failed for integration %s", integration_id)
            message = f"Internal error ({type(exc).__name__}). See the server log."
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
        # #268 (call 13, Task X4): every active Admin but the one who ran the sync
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
