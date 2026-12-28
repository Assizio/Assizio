"""Warranty dates from the maker (2.46.0, FINAL; issue #79, docs/CONNECTORS-FIXES-2.46.0-SPEC.md).

- Settings (Admins): Lenovo on or off, its client ID (encrypted with ENCRYPTION_KEY, write-only, never shown back:
  design call 16) and "Replace dates people typed" (off by default: call 15).
- ``eligible`` picks the assets to send: hardware whose manufacturer names Lenovo, with a real serial number, not
  retired, disposed or lost, never looked up or last looked up more than ``RECHECK_DAYS`` ago (calls 12 and 18).
- ``run_lookups`` sends their serial numbers only (connectors/warranty.py), records each answer in warranty_lookups and
  writes a date only where the field is empty, holds the maker's own earlier date, or the admin chose to replace typed
  dates (call 15). One run at a time.
- ``test_connection`` sends the fixed test serial, never a real one (call 17).
Functions flush and never commit, except ``run_lookups``, which commits after each batch of answers (3.7.0, #491); the
caller commits the rest. Everything runs with no person's limit by tag.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from datetime import datetime, timedelta

from cryptography.fernet import InvalidToken
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import constants
from app.connectors import warranty as makers
from app.connectors.base import UNEXPECTED_TEST_ERROR, ConnectorError, HttpClient
from app.models import AppSetting, Asset, WarrantyLookup, utcnow
from app.platform.services import access, app_settings, audit, run_lock
from app.platform.services.form_errors import FieldError
from app.platform.services import keyring

from app.platform.services.lock_ids import WARRANTY_LOOKUP_LOCK_ID as ADVISORY_LOCK_ID  # noqa: E402  (registry, #411)
log = logging.getLogger(__name__)
SETTINGS_KEY = "warranty.settings"
SECRET_KEYS = {"lenovo": "warranty.lenovo.secret"}
LAST_RUN_KEY = "warranty.last_run"
RECHECK_DAYS = 30
MAX_PER_RUN = 2_000
MANUFACTURER_WORDS = {"lenovo": "lenovo"}  # maker -> word the manufacturer field must contain (case-insensitive)


@dataclass
class WarrantyConfig:
    lenovo_enabled: bool = False
    replace_typed: bool = False
    has_key: dict[str, bool] = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.lenovo_enabled and self.has_key.get("lenovo", False)


@dataclass
class RunResult:
    ok: bool
    message: str
    counts: dict[str, int] = field(default_factory=dict)


def config(db: Session) -> WarrantyConfig:
    raw = app_settings.get(db, SETTINGS_KEY, {}) or {}
    raw = raw if isinstance(raw, dict) else {}
    has_key = {}
    for maker, key in SECRET_KEYS.items():
        row = db.get(AppSetting, key)
        has_key[maker] = bool(row is not None and row.value)
    return WarrantyConfig(raw.get("lenovo_enabled") is True, raw.get("replace_typed") is True, has_key)


def form_bool(value) -> bool:
    return str(value or "").strip().lower() in ("1", "on", "yes", "true")


def save_settings(db: Session, encryption_key: str, form: dict, actor: str) -> list[FieldError]:
    """Store the switches and, when given, the Lenovo client ID (write-only). Form keys: lenovo_enabled, replace_typed,
    lenovo_key (blank keeps the stored one), clear_lenovo_key."""
    errors: list[FieldError] = []
    key = str(form.get("lenovo_key") or "").strip()
    clear = form_bool(form.get("clear_lenovo_key"))
    if key and clear:
        errors.append(FieldError("Lenovo client ID: either tick Clear or enter a new value, not both.", "lenovo_key"))
    if key and (len(key) > 200 or not key.isascii() or not key.isprintable() or " " in key):
        errors.append(FieldError("Lenovo client ID must be at most 200 characters with no spaces.", "lenovo_key"))
    if key and not encryption_key:
        errors.append(FieldError("ENCRYPTION_KEY is not set, so the client ID cannot be saved.", "lenovo_key"))
    enabled = form_bool(form.get("lenovo_enabled"))
    current = config(db)
    if enabled and not (key or (current.has_key.get("lenovo") and not clear)):
        errors.append(FieldError("Enter Lenovo's client ID before switching Lenovo on.", "lenovo_key"))
    if errors:
        return errors
    app_settings.set(db, SETTINGS_KEY, {"lenovo_enabled": enabled, "replace_typed": form_bool(form.get("replace_typed"))},
                     actor, "Changed the warranty lookup settings")
    if key or clear:
        row = db.get(AppSetting, SECRET_KEYS["lenovo"]) or AppSetting(key=SECRET_KEYS["lenovo"])
        row.value = keyring.fernet(encryption_key).encrypt(key.encode()).decode() if key else None
        row.updated_at, row.updated_by = utcnow(), actor[:254]
        db.add(row)
        audit.record(db, actor, "update", "settings", None,
                     "Set the Lenovo warranty client ID" if key else "Cleared the Lenovo warranty client ID")
    db.flush()
    return []


def _key(db: Session, encryption_key: str, maker: str) -> str:
    row = db.get(AppSetting, SECRET_KEYS[maker])
    if row is None or not row.value:
        raise ConnectorError(f"No {makers.MAKER_LABELS[maker]} client ID is stored.")
    if not encryption_key:
        raise ConnectorError("ENCRYPTION_KEY is not set, so the client ID cannot be read.")
    try:
        return keyring.fernet(encryption_key).decrypt(str(row.value).encode()).decode()
    except (InvalidToken, ValueError):
        raise ConnectorError("The stored client ID cannot be read with the current ENCRYPTION_KEY. Enter it "
                             "again.") from None


def test_connection(db: Session, encryption_key: str, maker: str = "lenovo",
                    client_factory: Callable[[], HttpClient] = HttpClient) -> tuple[bool, str]:
    secret = ""
    try:
        secret = _key(db, encryption_key, maker)
        with client_factory() as http:
            return True, makers.MAKERS[maker](http, secret).test()
    except ConnectorError as exc:
        return False, str(exc).replace(secret, "[key]") if secret else str(exc)
    except Exception as exc:  # noqa: BLE001 - never let a vendor failure leak details
        log.warning("Warranty connection test for %s raised an unexpected %s", maker, type(exc).__name__, exc_info=True)
        return False, UNEXPECTED_TEST_ERROR


def real_serial(value) -> str:
    serial = " ".join(str(value or "").split())
    return "" if serial.lower() in constants.PLACEHOLDER_SERIALS else serial


def _due_rows(db: Session, maker: str, now: datetime, limit: int) -> list[Asset]:
    now = now or utcnow()
    due = now - timedelta(days=RECHECK_DAYS)
    word = MANUFACTURER_WORDS[maker]
    return (db.query(Asset).outerjoin(WarrantyLookup, WarrantyLookup.asset_id == Asset.id)
            .filter(Asset.category == "hardware", Asset.lifecycle_stage.notin_(constants.INACTIVE_STAGES),
                    func.lower(Asset.manufacturer).contains(word), Asset.serial_number.isnot(None),
                    or_(WarrantyLookup.id.is_(None), WarrantyLookup.checked_at < due))
            .order_by(WarrantyLookup.checked_at.asc().nullsfirst(), Asset.id).limit(limit * 2).all())


def consider(db: Session, maker: str = "lenovo", now: datetime | None = None,
             limit: int = MAX_PER_RUN) -> tuple[list[Asset], list[tuple[Asset, str]]]:
    """(assets to send, assets to skip with the reason) for this run. An asset with a placeholder or malformed serial
    number, or the same serial number as an earlier asset in the run, is skipped; the caller records it so it never
    blocks the queue (#350)."""
    send: list[Asset] = []
    skipped: list[tuple[Asset, str]] = []
    seen: set[str] = set()
    for asset in _due_rows(db, maker, now or utcnow(), limit):
        serial = real_serial(asset.serial_number)
        key = serial.upper()
        if not serial:
            skipped.append((asset, "Skipped: the serial number is empty or a placeholder."))
        elif not makers.SERIAL_RE.fullmatch(serial):
            skipped.append((asset, "Skipped: the serial number is not in a form Lenovo can look up."))
        elif key in seen:
            skipped.append((asset, "Skipped: another asset in this run has the same serial number."))
        elif len(send) < limit:
            seen.add(key)
            send.append(asset)
    return send, skipped


def eligible(db: Session, maker: str = "lenovo", now: datetime | None = None, limit: int = MAX_PER_RUN) -> list[Asset]:
    """Assets to look up now (design calls 12 and 18), oldest check first, at most ``limit``."""
    return consider(db, maker, now, limit)[0]


def apply_dates(asset: Asset, answer: makers.MakerAnswer, maker: str, replace_typed: bool) -> dict[str, list]:
    """Write the maker's dates where design call 15 allows; returns {field: [old, new]} for what changed."""
    attributes = dict(asset.attributes or {})
    sources = dict(attributes.get("field_sources") or {})
    before = {"warranty_start": asset.warranty_start, "warranty_end": asset.warranty_end}
    after = dict(before)
    owners = dict(sources)
    for name, value in (("warranty_start", answer.start), ("warranty_end", answer.end)):
        if value is None:
            continue
        current = before[name]
        if current is None or sources.get(name) == maker or replace_typed:
            after[name] = value
            owners[name] = maker
    if after["warranty_start"] and after["warranty_end"] and after["warranty_end"] < after["warranty_start"]:
        return {}  # the maker's date would contradict a date it may not replace; leave both
    changes = {k: [str(before[k]) if before[k] else None, str(after[k])] for k in after if after[k] != before[k]}
    for name in after:
        setattr(asset, name, after[name])
    if owners != sources:
        attributes["field_sources"] = owners
        asset.attributes = attributes
    return changes


def run_lookups(db: Session, encryption_key: str, actor: str, client_factory: Callable[[], HttpClient] = HttpClient,
                now: datetime | None = None) -> RunResult:
    """Look up every eligible asset with its maker and apply the answers.

    3.7.0 (#491, CORE-009): no transaction is open while the maker answers. The run's lock is a session-level one
    (app/platform/services/run_lock.py), so it survives the commits; the skipped assets are committed first, then each
    batch is asked for with nothing open and its answers are written and committed on their own. A failure in a later
    batch keeps every batch before it. The caller still commits the status line at the end."""
    with run_lock.held(db, ADVISORY_LOCK_ID) as got:
        if not got:
            return RunResult(True, "Another warranty lookup is running; nothing done.")
        return _run_lookups(db, encryption_key, actor, client_factory, now)


def _run_lookups(db: Session, encryption_key: str, actor: str, client_factory: Callable[[], HttpClient],
                 now: datetime | None) -> RunResult:
    cfg = config(db)
    if not cfg.ready:
        return _finish(db, RunResult(False, "Switch Lenovo on and enter its client ID first."), actor)
    now = now or utcnow()
    maker = "lenovo"
    counts = {"sent": 0, "found": 0, "updated": 0, "not_found": 0, "skipped": 0}
    secret = ""
    with access.unlimited(db):
        assets, skipped = consider(db, maker, now)
        for asset, reason in skipped:  # recorded first, so they leave the queue even if the run fails later (#350)
            _record_skipped(db, asset, maker, reason, now)
            counts["skipped"] += 1
        db.commit()  # the skipped rows are kept whatever happens next, and nothing stays open across the maker's answers
        try:
            secret = _key(db, encryption_key, maker)
            db.commit()  # ends the transaction the key's read began (it wrote nothing)
            with client_factory() as http:
                client = makers.MAKERS[maker](http, secret)
                for start in range(0, len(assets), makers.BATCH):
                    batch = assets[start:start + makers.BATCH]
                    by_serial = {real_serial(a.serial_number): a for a in batch}
                    answers = client.lookup(list(by_serial))
                    counts["sent"] += len(by_serial)
                    for serial, asset in by_serial.items():
                        _record(db, asset, maker, answers.get(serial), cfg.replace_typed, actor, now, counts)
                    db.commit()
        except ConnectorError as exc:
            db.rollback()
            message = str(exc).replace(secret, "[key]") if secret else str(exc)
            return _finish(db, RunResult(False, f"{message[:300]} Lookups already answered were kept.", counts), actor)
        except Exception as exc:  # noqa: BLE001 - never let a vendor failure leak details
            db.rollback()
            return _finish(db, RunResult(False, f"The lookup failed ({type(exc).__name__}). Lookups already "
                                                "answered were kept.", counts), actor)
    result = RunResult(True, f"Looked up {counts['sent']} devices with Lenovo: {counts['found']} found, "
                             f"{counts['updated']} with new dates, {counts['not_found']} not found.", counts)
    audit.record(db, actor, "import", "warranty", None, result.message[:500])
    return _finish(db, result, actor)


def _record_skipped(db: Session, asset: Asset, maker: str, reason: str, now: datetime) -> None:
    """A lookup row for an asset that was considered but not sent. The status is "error" (the table's check allows
    found, not_found, ambiguous and error only) and the note says why; the asset is looked at again after
    RECHECK_DAYS."""
    row = db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == asset.id).one_or_none()
    if row is None:
        row = WarrantyLookup(asset_id=asset.id, maker=maker, cover=[])
        db.add(row)
    row.maker, row.status, row.checked_at = maker, "error", now
    row.warranty_start = row.warranty_end = None
    row.cover, row.note, row.applied = [], reason[:300], False
    db.flush()


def _record(db: Session, asset: Asset, maker: str, answer: makers.MakerAnswer | None, replace_typed: bool, actor: str,
            now: datetime, counts: dict) -> None:
    row = db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == asset.id).one_or_none()
    if row is None:
        row = WarrantyLookup(asset_id=asset.id, maker=maker, cover=[])
        db.add(row)
    answer = answer or makers.MakerAnswer("", "error", note="Lenovo did not answer for this serial number.")
    row.maker, row.status, row.checked_at = maker, answer.status, now
    row.warranty_start, row.warranty_end, row.cover = answer.start, answer.end, list(answer.cover)
    row.note, row.applied = answer.note[:300], False
    if answer.status == "found":
        counts["found"] += 1
        changes = apply_dates(asset, answer, maker, replace_typed)
        if changes:
            counts["updated"] += 1
            audit.record(db, actor, "update", "asset", asset.id,
                         f"Warranty dates for {asset.asset_tag} from {makers.MAKER_LABELS[maker]}", changes)
        # The asset shows the maker's dates only when its end date is the maker's (a start alone is not enough).
        row.applied = answer.end is not None and asset.warranty_end == answer.end
    elif answer.status in ("not_found", "ambiguous"):
        counts["not_found"] += 1
    db.flush()


def _finish(db: Session, result: RunResult, actor: str) -> RunResult:
    row = db.get(AppSetting, LAST_RUN_KEY) or AppSetting(key=LAST_RUN_KEY)
    now = utcnow()
    row.value = {"at": now.isoformat(timespec="seconds"), "ok": result.ok, "message": result.message[:1000],
                 "counts": dict(result.counts)}
    row.updated_at, row.updated_by = now, actor[:254]
    db.add(row)
    db.flush()
    return result


def last_run(db: Session) -> dict | None:
    value = app_settings.get(db, LAST_RUN_KEY)
    return value if isinstance(value, dict) else None


def lookup_for_asset(db: Session, asset_id: int) -> WarrantyLookup | None:
    return db.query(WarrantyLookup).filter(WarrantyLookup.asset_id == asset_id).one_or_none()


def date_source(asset: Asset) -> str | None:
    """Who last wrote the warranty end date: a maker's key, "manual", or None when unknown (before 2.46.0)."""
    sources = (asset.attributes or {}).get("field_sources") or {}
    value = sources.get("warranty_end")
    return value if isinstance(value, str) else None

