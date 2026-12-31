"""Unified duplicate-free CSV/spreadsheet asset import service (Wave 12, Item 11 & Item 33).

Key guarantees:
- **Shared canonical matching** (`app/connectors/services/asset_matching.py`): matches every row via
  `asset_tag` -> `serial_number` -> `hostname` (device categories) with bounded 500-key indexed
  queries, bounded striped match-key locks (`MATCH_KEY_LOCK_CLASS`), ascending `Asset.id FOR UPDATE`,
  and on-demand sorted `tag_counters` pre-locking. Importing a laptop CSV twice and then syncing
  Intune converges cleanly to 1 Asset.
- **Ambiguity safety**: rows matching >1 existing assets (or conflicting hostname vs serial) are
  classified as **Possible duplicate** in the dry-run preview and routed to
  ``reconciliation_queue_items`` on apply instead of blindly creating duplicates.
- **Multi-container safe (`C5`)**: compressed CSV payload (`payload_gzip`) lives in PostgreSQL
  (`csv_import_jobs`), never `/tmp`, so web `app` and background `worker` containers share state
  reliably. Compressed payloads are cleared to `NULL` immediately upon completion, failure, or expiry.
- **Remembered column mappings**: header-to-field mappings persist in ``csv_import_mappings`` keyed
  by `(company_id, header_signature)` via atomic PostgreSQL upsert and case-insensitive restoration.
- **Opt-in auto-create lookups**: missing Suppliers and Locations can be previewed and created on
  apply (strictly gated on the caller's edit permissions, advisory-locked against case-variant
  races, and audited).
"""
from __future__ import annotations

import gzip
import hashlib
import io
import logging
import secrets
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, exists, func, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app.config import Settings
from app.connectors.reconcile import _TagAllocator
from app.connectors.services import asset_matching
from app.models import (
    Asset,
    Company,
    CsvImportJob,
    CsvImportMapping,
    Location,
    ReconciliationQueueItem,
    Supplier,
    User,
    utcnow,
)
from app.platform.services import access, audit, companies, csvio, permissions
from app.platform.services import jobs as job_queue
from app.platform.services.lock_ids import LOOKUP_CREATE_LOCK_CLASS
from app.register.routes.assets import _asset_to_form
from app.register.services import assets as asset_service
from app.register.services import custom_fields, lifecycle, register_conflicts

log = logging.getLogger("assizio.csv_import")

SYNC_APPLY_THRESHOLD = 500
APPLY_BATCH_SIZE = 250
JOB_TTL = timedelta(hours=1)
ORPHAN_TIMEOUT = timedelta(hours=6)
EXPIRED_RETENTION = timedelta(days=7)
SESSION_TOKENS_KEY = "csv_import_tokens"
MAX_SESSION_TOKENS = 20

# Friendly spreadsheet header synonyms -> canonical Assizio import column key.
HEADER_SYNONYMS: dict[str, str] = {
    "tag": "asset_tag",
    "asset tag": "asset_tag",
    "asset id": "asset_tag",
    "device name": "name",
    "asset name": "name",
    "title": "name",
    "type": "category",
    "asset type": "category",
    "sub type": "subtype",
    "sub-type": "subtype",
    "device type": "subtype",
    "owner": "owner_email",
    "owner email": "owner_email",
    "owner group": "owner_group",
    "team": "owner_group",
    "custodian": "custodian_email",
    "custodian email": "custodian_email",
    "stage": "lifecycle_stage",
    "status": "lifecycle_stage",
    "lifecycle": "lifecycle_stage",
    "site": "location",
    "office": "location",
    "building": "location",
    "vendor": "supplier",
    "serial": "serial_number",
    "serial #": "serial_number",
    "serial no": "serial_number",
    "serial number": "serial_number",
    "s/n": "serial_number",
    "sn": "serial_number",
    "host": "hostname",
    "host name": "hostname",
    "computer name": "hostname",
    "fqdn": "hostname",
    "dns name": "hostname",
    "purchase date": "purchase_date",
    "purchased": "purchase_date",
    "warranty end": "warranty_end",
    "warranty expiry": "warranty_end",
    "support end": "support_end",
    "end of life": "end_of_life",
    "eol": "end_of_life",
    "next review": "next_review",
    "last reviewed": "last_reviewed",
}


# ------------------------------------------------------------------ compression & signatures

def compress_payload(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=6)


def decompress_payload(blob: bytes | None) -> bytes:
    """Bounded streaming gzip decompression protecting against decompression bombs."""
    if not blob:
        raise csvio.CsvImportError("This import's file payload is no longer available. Upload the file again.")
    limit = csvio.MAX_BACKGROUND_UPLOAD_BYTES
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(blob), mode="rb") as gz:
            data = gz.read(limit + 1)
    except OSError as exc:
        raise csvio.CsvImportError("The stored import file could not be read. Upload the file again.") from exc
    if len(data) > limit:
        mb = max(1, limit // (1024 * 1024))
        raise csvio.CsvImportError(f"The uncompressed file is larger than {mb} MB.")
    return data


def header_signature(raw_headers: Sequence[str]) -> str:
    canonical = "\x1f".join(sorted(h.strip().lower() for h in raw_headers))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ session token ownership

def remember_session_token(session_dict: dict, token: str) -> None:
    tokens = list(session_dict.get(SESSION_TOKENS_KEY) or [])
    if token not in tokens:
        tokens.append(token)
    session_dict[SESSION_TOKENS_KEY] = tokens[-MAX_SESSION_TOKENS:]


def owns_session_token(session_dict: dict, token: str) -> bool:
    if not token or len(token) < 20 or len(token) > 64:
        return False
    tokens = session_dict.get(SESSION_TOKENS_KEY) or []
    return any(secrets.compare_digest(str(existing), token) for existing in tokens)


def discard_session_token(session_dict: dict, token: str) -> None:
    tokens = [t for t in (session_dict.get(SESSION_TOKENS_KEY) or []) if not secrets.compare_digest(str(t), token)]
    if tokens:
        session_dict[SESSION_TOKENS_KEY] = tokens
    else:
        session_dict.pop(SESSION_TOKENS_KEY, None)


# ------------------------------------------------------------------ column mapping

def suggest_column_map(
    db: Session,
    company_id: int,
    raw_headers: Sequence[str],
    valid_columns: Sequence[str],
) -> tuple[dict[str, str], list[str], bool]:
    """Return ``(column_map, unknown_headers, needs_mapping)``.

    ``needs_mapping`` is False when EVERY raw header matches a canonical Assizio column directly
    (case-insensitively) OR a saved ``CsvImportMapping`` exists for this exact ``header_signature``
    and maps at least one column (case-insensitive lookup).
    """
    valid_lookup = {c.lower(): c for c in valid_columns}
    sig = header_signature(raw_headers)
    saved = (
        db.query(CsvImportMapping)
        .filter_by(company_id=company_id, header_signature=sig)
        .one_or_none()
    )
    if saved is not None and isinstance(saved.column_map, dict):
        saved_by_lower = {str(k).strip().lower(): str(v or "").strip() for k, v in saved.column_map.items()}
        restored: dict[str, str] = {}
        used_targets: set[str] = set()
        for h in raw_headers:
            target = saved_by_lower.get(h.strip().lower(), "")
            if target and target.lower() in valid_lookup and valid_lookup[target.lower()] not in used_targets:
                canon = valid_lookup[target.lower()]
                restored[h] = canon
                used_targets.add(canon)
            else:
                restored[h] = ""
        if any(restored.values()):
            return restored, [], False

    col_map: dict[str, str] = {}
    unknown: list[str] = []
    used: set[str] = set()
    exact_all = True
    for h in raw_headers:
        key = h.strip().lower()
        if key in valid_lookup and valid_lookup[key] not in used:
            canon = valid_lookup[key]
            col_map[h] = canon
            used.add(canon)
            continue
        exact_all = False
        syn = HEADER_SYNONYMS.get(key)
        if syn and syn.lower() in valid_lookup and valid_lookup[syn.lower()] not in used:
            canon = valid_lookup[syn.lower()]
            col_map[h] = canon
            used.add(canon)
        else:
            col_map[h] = ""
            unknown.append(h)
    return col_map, unknown, not exact_all


def save_column_mapping(
    db: Session,
    company_id: int,
    raw_headers: Sequence[str],
    column_map: dict[str, str],
    actor: str,
) -> None:
    """Atomically upsert ``column_map`` for ``(company_id, header_signature)`` so concurrent requests never 500."""
    sig = header_signature(raw_headers)
    now = utcnow()
    stmt = pg_insert(CsvImportMapping).values(
        company_id=company_id,
        header_signature=sig,
        header_names=list(raw_headers),
        column_map=dict(column_map),
        updated_by=actor[:254],
        updated_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["company_id", "header_signature"],
        set_={
            "header_names": stmt.excluded.header_names,
            "column_map": stmt.excluded.column_map,
            "updated_by": stmt.excluded.updated_by,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    db.execute(stmt)
    db.flush()


def validate_submitted_mapping(
    raw_headers: Sequence[str],
    submitted: dict[str, str],
    valid_columns: Sequence[str],
) -> tuple[dict[str, str], list[str]]:
    """Validate user-submitted header->target selections; disallow duplicate target mappings."""
    valid_set = set(valid_columns)
    cleaned: dict[str, str] = {}
    seen_targets: dict[str, str] = {}
    errors: list[str] = []
    for idx, h in enumerate(raw_headers):
        target = (submitted.get(f"map_{idx}") or "").strip()
        if not target:
            cleaned[h] = ""
            continue
        if target not in valid_set:
            errors.append(f"Column '{h}' cannot be mapped to unknown field '{target}'.")
            continue
        if target in seen_targets:
            errors.append(f"Field '{target}' is mapped more than once ('{seen_targets[target]}' and '{h}').")
            continue
        seen_targets[target] = h
        cleaned[h] = target
    if not any(cleaned.values()):
        errors.append("Map at least one column before previewing the import.")
    return cleaned, errors


# ------------------------------------------------------------------ lookups & row planning

def _lookup(db: Session, key: str, query: Query, field: str) -> dict[str, int]:
    cache = db.info.setdefault("import_lookups", {})
    if key not in cache:
        cache[key] = {str(getattr(row, field)).lower(): row.id for row in query.all()}
    return cache[key]


def _changes_person(users: dict[str, int], email: str, current: int | None) -> bool:
    if not email:
        return current is not None
    return users.get(email.lower()) is None or users[email.lower()] != current


def _record_pending(bucket: dict[str, str], value: str) -> None:
    """Case-insensitive deduplication keeping the first observed spelling."""
    key = value.lower()
    if key not in bucket:
        bucket[key] = value


def _row_match_company_id(
    db: Session,
    user: User,
    row: dict[str, str],
    default_company_id: int,
) -> int:
    """Company scope for matching one row: explicit asset_tag stays in ``default_company_id`` (#851),
    while an Owner's tagless row naming another valid company matches/dedups inside that target company."""
    if (row.get("asset_tag") or "").strip():
        return default_company_id
    comp_name = (row.get("company") or "").strip()
    if comp_name and companies.may_switch(user):
        cid = _lookup(db, "company_name", db.query(Company).order_by(Company.id), "name_key").get(comp_name.lower())
        if cid is not None:
            return cid
    return default_company_id


def _plan_row_form(
    db: Session,
    row_number: int,
    row: dict[str, str],
    existing: Asset | None,
    *,
    user: User | None,
    auto_create_lookups: bool,
    pending_suppliers: dict[str, str],
    pending_locations: dict[str, str],
) -> tuple[dict[str, str], list[str]]:
    """Validate and map one row's fields into ``apply_asset_form`` values (preserving all 3.19.1 guards)."""
    errors: list[str] = []
    form_values = _asset_to_form(existing, db) if existing else {"currency": "GBP", "lifecycle_stage": "in_use"}

    may_people = user is None or permissions.can(db, user, "people")
    may_create_supplier = user is None or permissions.can(db, user, "suppliers", "edit")
    may_create_location = user is None or permissions.can(db, user, "assets", "edit")
    users = _lookup(db, "user_email", db.query(User).order_by(User.id), "email")
    locations = _lookup(db, "location_name", db.query(Location).order_by(Location.id), "name")
    suppliers = _lookup(db, "supplier_name", db.query(Supplier).order_by(Supplier.id), "name")

    for key, raw_value in row.items():
        value = (raw_value or "").strip()
        if key in ("asset_tag", "source", "last_seen"):
            continue
        if key == "company":
            if value:
                company_id = _lookup(db, "company_name", db.query(Company).order_by(Company.id), "name_key").get(
                    value.lower()
                )
                if company_id is None:
                    errors.append(f"Row {row_number}: Company '{value}' is not a known company.")
                elif user is not None and company_id != user.company_id and not companies.may_switch(user):
                    errors.append(f"Row {row_number}: Only an Owner can choose another company.")
                else:
                    form_values["company_id"] = str(company_id)
            continue
        if key in ("owner_email", "custodian_email"):
            field = "owner_id" if key == "owner_email" else "custodian_id"
            label = "Owner email" if key == "owner_email" else "Custodian email"
            if not may_people and _changes_person(users, value, getattr(existing, field, None)):
                errors.append(f"Row {row_number}: {label}: {asset_service.PEOPLE_REFUSED}")
            elif not value:
                form_values[field] = ""
            else:
                user_id = users.get(value.lower())
                current = getattr(existing, field, None) if existing else None
                if user_id is None:
                    errors.append(f"Row {row_number}: {label} '{value}' is not a known user.")
                else:
                    matched_user = db.get(User, user_id) if user_id != current else None
                    if (
                        user is not None
                        and matched_user is not None
                        and not companies.person_in_reach(db, user, matched_user)
                    ):
                        errors.append(f"Row {row_number}: {label} '{value}' is not a known user.")
                    elif user_id != current and (matched_user is None or not matched_user.is_active):
                        errors.append(f"Row {row_number}: {label} '{value}' belongs to a deactivated user.")
                    else:
                        form_values[field] = str(user_id)
        elif key in ("location", "supplier"):
            field = "location_id" if key == "location" else "supplier_id"
            names = locations if key == "location" else suppliers
            if not value:
                form_values[field] = ""
            else:
                entity_id = names.get(value.lower())
                if entity_id is not None:
                    form_values[field] = str(entity_id)
                elif auto_create_lookups:
                    if key == "supplier" and not may_create_supplier:
                        errors.append(f"Row {row_number}: Suppliers edit access is required to auto-create '{value}'.")
                    elif key == "location" and not may_create_location:
                        errors.append(f"Row {row_number}: Assets edit access is required to auto-create location '{value}'.")
                    elif len(value) > 200:
                        errors.append(f"Row {row_number}: {key.capitalize()} '{value[:40]}...' is too long (max 200).")
                    else:
                        _record_pending(pending_suppliers if key == "supplier" else pending_locations, value)
                        form_values[field] = ""
                else:
                    _record_pending(pending_suppliers if key == "supplier" else pending_locations, value)
                    errors.append(f"Row {row_number}: {key.capitalize()} '{value}' is not a known {key}.")
        elif key.startswith(custom_fields.CSV_PREFIX):
            field_def = custom_fields.get(db, key[len(custom_fields.CSV_PREFIX):])
            if field_def is None:
                continue
            current = custom_fields.values_of(existing).get(field_def.key) if existing else None
            if field_def.type == "person" and not may_people and _changes_person(users, value, current):
                errors.append(f"Row {row_number}: {field_def.label}: {asset_service.PEOPLE_REFUSED}")
                continue
            converted, message = custom_fields.from_csv_value(db, field_def, value)
            if message:
                errors.append(f"Row {row_number}: {message}")
            else:
                person_obj = (
                    db.get(User, int(converted))
                    if field_def.type == "person" and converted and user is not None and int(converted) != current
                    else None
                )
                if (
                    field_def.type == "person"
                    and converted
                    and user is not None
                    and int(converted) != current
                    and (person_obj is None or not companies.person_in_reach(db, user, person_obj))
                ):
                    errors.append(f"Row {row_number}: {field_def.label}: '{value}' is not a known user.")
                else:
                    form_values[field_def.form_key] = converted
        else:
            if (
                existing is not None
                and not (row.get("asset_tag") or "").strip()
                and key in ("serial_number", "hostname")
                and not value
            ):
                continue
            form_values[key] = value
    return form_values, errors


def _check_row_people_company(
    db: Session,
    target: Asset,
    company_id_str: str | None,
    user_companies: dict[int, int] | None,
) -> list[str]:
    if user_companies is not None:
        target_cid = int(company_id_str) if company_id_str else target.company_id
        return [
            f"{label} must belong to the selected company."
            for label, person_id in (
                ("Owner", target.owner_id),
                ("Custodian", target.custodian_id),
                ("Assigned user", target.assigned_user_id),
            )
            if person_id and user_companies.get(person_id) != target_cid
        ]
    return register_conflicts.check_people(
        db, target, db.get(Company, int(company_id_str)) if company_id_str else None
    )


def _apply_and_check_row(
    db: Session,
    settings: Settings,
    user: User,
    target: Asset,
    form_values: dict[str, str],
    *,
    user_companies: dict[int, int] | None = None,
) -> list[str]:
    """Apply validated form fields to ``target`` and enforce the People-access and company rules.

    During non-mutating dry-run previews, ``user_companies`` avoids per-row ``SELECT ... FOR SHARE``
    queries against ``users`` (preventing N+1 lock/query blowup on large spreadsheets), while
    ``execute_import_job`` leaves ``user_companies=None`` to run ``register_conflicts.check_people``.
    """
    protected = asset_service.person_values(db, target)
    apply_errors = asset_service.apply_asset_form(target, form_values, db, settings)
    if not permissions.can(db, user, "people") and asset_service.person_values(db, target) != protected:
        apply_errors.append(asset_service.PEOPLE_REFUSED)
    company_id_str = form_values.get("company_id")
    apply_errors.extend(_check_row_people_company(db, target, company_id_str, user_companies))
    return apply_errors


def _build_index_for_rows(
    db: Session,
    company_id: int,
    rows: Sequence[dict[str, str]],
) -> tuple[asset_matching.BatchedAssetIndex, dict[int, str | None]]:
    tags = [t for r in rows if (t := (r.get("asset_tag") or "").strip())]
    serials = [s for r in rows if (s := (r.get("serial_number") or "").strip())]
    hosts = [h for r in rows if (h := (r.get("hostname") or "").strip())]
    idx = asset_matching.BatchedAssetIndex(company_id=company_id).load_keys(
        db, asset_tags=tags, serials=serials, short_hosts=hosts,
    )
    cand_ids = sorted(
        set().union(*idx.tag.values(), *idx.serial.values(), *idx.host.values())
        if (idx.tag or idx.serial or idx.host)
        else set()
    )
    serial_map: dict[int, str | None] = {}
    for start in range(0, len(cand_ids), asset_matching.MATCH_BATCH_SIZE):
        chunk = cand_ids[start:start + asset_matching.MATCH_BATCH_SIZE]
        for aid, ser in db.query(Asset.id, Asset.serial_number).filter(Asset.id.in_(chunk)).all():
            serial_map[aid] = ser
    return idx, serial_map


def _index_add_synthetic(
    idx: asset_matching.BatchedAssetIndex,
    asset_serials: dict[int, str | None],
    asset_id: int,
    asset: Asset,
) -> None:
    """Update live ``idx`` and ``asset_serials`` with a created or mutated asset (works for synthetic IDs too)."""
    idx._add(
        asset_id,
        asset.category,
        asset.entra_device_id,
        asset.serial_number,
        asset.mac_addresses,
        asset.hostname,
        asset.asset_tag,
    )
    asset_serials[asset_id] = asset.serial_number


@dataclass
class PreviewOutcome:
    summary: dict[str, Any]
    has_errors: bool


def create_or_update_job_from_upload(
    db: Session,
    settings: Settings,
    user: User,
    data: bytes,
    filename: str,
    valid_columns: Sequence[str],
    *,
    auto_create_lookups: bool = False,
) -> tuple[CsvImportJob, list[str]]:
    """Parse ``data``, expire any previous draft for this user, store compressed payload in Postgres
    ``csv_import_jobs``, and either pause on column mapping or run dry-run preview."""
    raw_headers, raw_rows = csvio.parse_raw_csv(data)
    col_map, unknown_headers, needs_mapping = suggest_column_map(db, user.company_id, raw_headers, valid_columns)
    now = utcnow()

    # Cap to one active draft per user/company so repeated uploads never accumulate Postgres blobs.
    db.execute(
        update(CsvImportJob)
        .where(
            CsvImportJob.user_id == user.id,
            CsvImportJob.company_id == user.company_id,
            CsvImportJob.status.in_(("mapping", "preview")),
        )
        .values(status="expired", payload_gzip=None, updated_at=now)
    )

    job = CsvImportJob(
        token=secrets.token_urlsafe(32),
        company_id=user.company_id,
        user_id=user.id,
        actor_email=user.email[:254],
        filename=(filename or "upload.csv")[:255],
        status="mapping" if needs_mapping else "preview",
        payload_gzip=compress_payload(data),
        raw_headers=raw_headers,
        column_map=col_map,
        auto_create_lookups=auto_create_lookups,
        total_rows=len(raw_rows),
        created_at=now,
        updated_at=now,
        expires_at=now + JOB_TTL,
    )
    db.add(job)
    db.flush()
    if not needs_mapping:
        preview = build_preview(db, settings, job, user, raw_rows=raw_rows)
        job.summary_json = preview.summary
        job.error_count = preview.summary["error_rows"]
        job.ambiguous_count = preview.summary["to_queue"]
        job.status = "preview"
    db.commit()
    return job, unknown_headers


def build_preview(
    db: Session,
    settings: Settings,
    job: CsvImportJob,
    user: User,
    *,
    raw_rows: Sequence[Sequence[str]] | None = None,
) -> PreviewOutcome:
    """Run a non-mutating dry-run preview across all rows in ``job`` inside a rolled-back savepoint.

    Validates updates directly on the real ORM ``Asset`` instances (preserving lifecycle, checkout,
    disposal-evidence, and tag guards) and maintains live per-company match indexes so intra-file
    duplicates and conflicts match ``execute_import_job`` 1-for-1.
    """
    if raw_rows is None:
        raw_headers, raw_rows = csvio.parse_raw_csv(decompress_payload(job.payload_gzip))
    else:
        raw_headers = list(job.raw_headers or [])
    rows = csvio.apply_column_map(raw_headers, raw_rows, job.column_map or {})

    # Group rows by their target match company_id (supports Owner multi-company imports cleanly).
    row_companies: list[int] = [_row_match_company_id(db, user, r, job.company_id) for r in rows]
    rows_by_company: dict[int, list[dict[str, str]]] = defaultdict(list)
    for cid, r in zip(row_companies, rows):
        rows_by_company[cid].append(r)

    indexes: dict[int, tuple[asset_matching.BatchedAssetIndex, dict[int, str | None]]] = {}
    all_cand_ids: set[int] = set()
    for cid, comp_rows in rows_by_company.items():
        idx, serials = _build_index_for_rows(db, cid, comp_rows)
        indexes[cid] = (idx, serials)
        all_cand_ids.update(serials.keys())

    # Batch-preload candidate existing assets and user->company map so dry-run preview does zero
    # per-row SELECT ... FOR SHARE or N+1 queries even on large files.
    existing_assets: dict[int, Asset] = {}
    sorted_ids = sorted(all_cand_ids)
    for start in range(0, len(sorted_ids), asset_matching.MATCH_BATCH_SIZE):
        chunk = sorted_ids[start:start + asset_matching.MATCH_BATCH_SIZE]
        for a in db.query(Asset).filter(Asset.id.in_(chunk)).all():
            existing_assets[a.id] = a
    user_companies: dict[int, int] = {uid: cid for uid, cid in db.query(User.id, User.company_id).all()}

    first_row_for_tag: dict[str, int] = {}
    errors: list[str] = []
    pending_suppliers: dict[str, str] = {}
    pending_locations: dict[str, str] = {}
    to_create = 0
    to_update = 0
    to_queue = 0
    error_rows = 0
    sample_rows: list[dict[str, Any]] = []

    with db.begin_nested() as sp:
        for row_number, (row, match_cid) in enumerate(zip(rows, row_companies), start=2):
            tag = (row.get("asset_tag") or "").strip()
            if tag:
                tag_key = tag.lower()
                if tag_key in first_row_for_tag:
                    errors.append(f"Row {row_number}: asset tag '{tag}' already appears on row {first_row_for_tag[tag_key]}.")
                    error_rows += 1
                    continue
                first_row_for_tag[tag_key] = row_number

            idx, asset_serials = indexes[match_cid]
            match_res = asset_matching.match_csv_row(
                idx,
                asset_tag=tag,
                serial_number=row.get("serial_number"),
                hostname=row.get("hostname"),
                category=row.get("category"),
                asset_serials=asset_serials,
            )
            if match_res.mode == "error":
                errors.append(f"Row {row_number}: {match_res.error}")
                error_rows += 1
                continue
            if match_res.mode in ("ambiguous", "conflict"):
                to_queue += 1
                if len(sample_rows) < 20:
                    sample_rows.append({
                        "row_number": row_number,
                        "action": "Possible duplicate",
                        "reason": match_res.reason,
                        "label": (row.get("name") or row.get("hostname") or row.get("serial_number") or f"Row {row_number}")[:120],
                        "match_target": f"{len(match_res.candidate_ids)} candidate(s) on {match_res.match_key}",
                    })
                continue

            existing = existing_assets.get(match_res.asset_id) if match_res.mode == "update" and match_res.asset_id is not None else None
            form_values, row_errors = _plan_row_form(
                db,
                row_number,
                row,
                existing,
                user=user,
                auto_create_lookups=bool(job.auto_create_lookups),
                pending_suppliers=pending_suppliers,
                pending_locations=pending_locations,
            )
            if row_errors:
                errors.extend(row_errors)
                error_rows += 1
                continue

            prev_stage = existing.lifecycle_stage if existing is not None else None
            if existing is not None:
                target = existing
            else:
                target = Asset(company_id=match_cid)

            apply_errors = _apply_and_check_row(
                db, settings, user, target, form_values, user_companies=user_companies
            )
            # For intra-file updates to an earlier synthetic creation (target.id is None), enforce
            # lifecycle transition rules too so preview matches execute_import_job cleanly.
            if (
                existing is not None
                and match_res.asset_id is not None
                and match_res.asset_id < 0
                and prev_stage is not None
                and target.lifecycle_stage != prev_stage
            ):
                trans_err = lifecycle.transition_error(prev_stage, target.lifecycle_stage)
                if trans_err:
                    apply_errors.append(trans_err)
            if apply_errors:
                if existing is not None and match_res.asset_id is not None and match_res.asset_id > 0:
                    db.expire(existing)
                elif existing is not None and prev_stage is not None:
                    existing.lifecycle_stage = prev_stage
                errors.extend(f"Row {row_number}: {msg}" for msg in apply_errors)
                error_rows += 1
                continue

            if match_res.mode == "create":
                to_create += 1
                synth_id = -row_number
                existing_assets[synth_id] = target
                _index_add_synthetic(idx, asset_serials, synth_id, target)
            else:
                to_update += 1
                assert match_res.asset_id is not None
                _index_add_synthetic(idx, asset_serials, match_res.asset_id, target)

            if len(sample_rows) < 20:
                if existing is not None and match_res.asset_id is not None and match_res.asset_id > 0:
                    target_desc = f"{existing.asset_tag} ({match_res.reason})"
                elif match_res.mode == "update":
                    target_desc = f"Matched earlier row in file ({match_res.reason})"
                else:
                    target_desc = "New asset"
                sample_rows.append({
                    "row_number": row_number,
                    "action": "Create" if match_res.mode == "create" else "Update",
                    "reason": match_res.reason,
                    "label": (row.get("name") or row.get("hostname") or row.get("serial_number") or (existing.name if existing else f"Row {row_number}"))[:120],
                    "match_target": target_desc,
                })
        sp.rollback()

    db.expire_all()
    db.info.pop("import_lookups", None)
    db.info.pop(lifecycle.NEXT_REASON_KEY, None)

    summary = {
        "rows": len(rows),
        "to_create": to_create,
        "to_update": to_update,
        "to_queue": to_queue,
        "error_rows": error_rows,
        "row_errors": errors[:200],
        "new_suppliers": sorted(pending_suppliers.values(), key=str.lower),
        "new_locations": sorted(pending_locations.values(), key=str.lower),
        "sample_rows": sample_rows,
        "will_run_in_background": len(rows) > SYNC_APPLY_THRESHOLD,
    }
    return PreviewOutcome(summary=summary, has_errors=error_rows > 0)


# ------------------------------------------------------------------ apply (sync & background worker)

def _ensure_lookups(
    db: Session,
    *,
    supplier_names: Sequence[str],
    location_names: Sequence[str],
    actor: str,
) -> tuple[dict[str, int], dict[str, int]]:
    """Create missing Supplier / Location rows (advisory-locked against case-variant races, audited)."""
    db.execute(
        text("SELECT pg_advisory_xact_lock(:c, :k)"),
        {"c": LOOKUP_CREATE_LOCK_CLASS, "k": 1},
    )
    existing_suppliers = {s.name.lower(): s.id for s in db.query(Supplier).order_by(Supplier.id).all()}
    for name in sorted(supplier_names, key=str.lower):
        key = name.lower()
        if key in existing_suppliers:
            continue
        try:
            with db.begin_nested():
                sup = Supplier(name=name[:200])
                db.add(sup)
                db.flush()
                audit.record(db, actor, "create", "supplier", sup.id, f"Created supplier {sup.name} (CSV import)")
                existing_suppliers[key] = sup.id
        except IntegrityError:
            found = db.query(Supplier).filter(func.lower(Supplier.name) == key).first()
            if found is not None:
                existing_suppliers[key] = found.id

    existing_locations = {loc.name.lower(): loc.id for loc in db.query(Location).order_by(Location.id).all()}
    for name in sorted(location_names, key=str.lower):
        key = name.lower()
        if key in existing_locations:
            continue
        try:
            with db.begin_nested():
                loc = Location(name=name[:200])
                db.add(loc)
                db.flush()
                audit.record(db, actor, "create", "location", loc.id, f"Created location {loc.name} (CSV import)")
                existing_locations[key] = loc.id
        except IntegrityError:
            found_loc = db.query(Location).filter(func.lower(Location.name) == key).first()
            if found_loc is not None:
                existing_locations[key] = found_loc.id

    db.info.pop("import_lookups", None)
    return existing_suppliers, existing_locations


def claim_preview_job(
    db: Session,
    token: str,
    user: User,
    *,
    target_status: str,
    enqueue_worker: bool = False,
) -> CsvImportJob | None:
    """Atomically transition a preview job owned by ``user`` to ``running`` or ``queued``.

    When ``enqueue_worker=True``, enqueues the ``csv_import`` background worker ``Job`` in the
    EXACT same database transaction so there is never an orphaned queued ``CsvImportJob``.
    """
    now = utcnow()
    claimed_id = db.execute(
        update(CsvImportJob)
        .where(
            CsvImportJob.token == token,
            CsvImportJob.user_id == user.id,
            CsvImportJob.company_id == user.company_id,
            CsvImportJob.status == "preview",
            CsvImportJob.expires_at > now,
        )
        .values(status=target_status, updated_at=now)
        .returning(CsvImportJob.id)
    ).scalar_one_or_none()
    if claimed_id is None:
        db.commit()
        return None
    if enqueue_worker:
        job_queue.enqueue(
            db,
            "csv_import",
            {"import_job_id": int(claimed_id)},
            actor=user.email,
            max_attempts=1,
        )
    db.commit()
    return db.get(CsvImportJob, claimed_id)


def _fail_job(db: Session, job_id: int, message: str, *, summary: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any]]:
    job = db.get(CsvImportJob, job_id)
    now = utcnow()
    if job is not None:
        job.status = "failed"
        job.error_message = message[:1000]
        if summary is not None:
            job.summary_json = summary
            job.error_count = int(summary.get("error_rows") or 0)
        job.payload_gzip = None
        job.completed_at = now
        job.updated_at = now
        db.commit()
    return False, message, summary or {}


def execute_import_job(
    db: Session,
    settings: Settings,
    job_id: int,
    *,
    atomic_single_tx: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Execute a claimed ``CsvImportJob`` (shared by sync apply & background worker).

    - Re-verifies active user, ``assets:edit`` permission, no tag-access limit, and company match
      before mutating anything.
    - Sync applies (``atomic_single_tx=True``, <= 500 rows) execute in a single all-or-nothing
      database transaction.
    - Background applies commit every ``APPLY_BATCH_SIZE`` (250) rows for live progress tracking.
    - Always clears ``payload_gzip`` to ``NULL`` on completion or failure.
    """
    job = db.get(CsvImportJob, job_id)
    if job is None:
        return False, "Import job not found.", {}
    user = db.get(User, job.user_id) if job.user_id is not None else None
    if user is None or not user.is_active:
        return _fail_job(db, job_id, "The user who started this import is no longer active.")
    if user.company_id != job.company_id:
        return _fail_job(db, job_id, "The user's company changed after this import was queued.")
    if not permissions.can(db, user, "assets", "edit"):
        return _fail_job(db, job_id, "Assets edit access is required to run this import.")
    if access.limit_for(db, user) is not None:
        return _fail_job(db, job_id, "Tag-limited accounts cannot run whole-register CSV imports.")

    job.status = "running"
    job.updated_at = utcnow()
    db.commit()

    try:
        raw_headers, raw_rows = csvio.parse_raw_csv(decompress_payload(job.payload_gzip))
        rows = csvio.apply_column_map(raw_headers, raw_rows, job.column_map or {})
    except csvio.CsvImportError as exc:
        return _fail_job(db, job_id, str(exc))

    # Re-validate permissions and row errors cleanly before writing any assets.
    preview = build_preview(db, settings, job, user, raw_rows=raw_rows)
    if preview.has_errors:
        first_err = preview.summary["row_errors"][0] if preview.summary["row_errors"] else "Import has validation errors."
        return _fail_job(db, job_id, first_err, summary=preview.summary)

    # Refresh references after build_preview's db.expire_all().
    job = db.get(CsvImportJob, job_id)
    user = db.get(User, job.user_id) if job and job.user_id is not None else None
    if job is None or user is None:
        return False, "Import job not found.", {}

    created_tags: list[str] = []
    updated_tags: list[str] = []
    unchanged = 0
    queued = 0
    processed = 0
    committed_created = 0
    committed_updated = 0
    committed_unchanged = 0
    committed_queued = 0
    committed_processed = 0

    lifecycle.set_actor(db, user.email)
    try:
        # 1. Opt-in auto-create missing suppliers and locations once before asset batches.
        if job.auto_create_lookups and (preview.summary["new_suppliers"] or preview.summary["new_locations"]):
            _ensure_lookups(
                db,
                supplier_names=preview.summary["new_suppliers"],
                location_names=preview.summary["new_locations"],
                actor=user.email,
            )
            if not atomic_single_tx:
                # Release LOOKUP_CREATE_LOCK_CLASS immediately before the asset batch loop.
                db.commit()

        # 2. Apply asset rows with striped match-key locks + ascending FOR UPDATE.
        # Sync imports (atomic_single_tx=True, <= 500 rows) MUST run as a single batch so all
        # match-key stripes, Asset.id FOR UPDATE rows, and tag_counters prefixes are acquired in
        # one global ascending pass without intra-transaction lock-order inversions.
        batch_size = max(1, len(rows)) if atomic_single_tx else APPLY_BATCH_SIZE
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + APPLY_BATCH_SIZE]
            batch_cids = [_row_match_company_id(db, user, r, job.company_id) for r in batch]
            rows_by_cid: dict[int, list[dict[str, str]]] = defaultdict(list)
            for cid, r in zip(batch_cids, batch):
                rows_by_cid[cid].append(r)

            # Acquire striped match-key locks across all target companies in deterministic ascending order.
            all_stripes: set[int] = set()
            for cid, comp_rows in rows_by_cid.items():
                all_stripes.update(
                    asset_matching.match_key_hashes(
                        cid,
                        asset_tags=[t for r in comp_rows if (t := (r.get("asset_tag") or "").strip())],
                        serials=[s for r in comp_rows if (s := (r.get("serial_number") or "").strip())],
                        short_hosts=[h for r in comp_rows if (h := (r.get("hostname") or "").strip())],
                    )
                )
            asset_matching.acquire_match_key_locks(db, sorted(all_stripes))

            indexes: dict[int, tuple[asset_matching.BatchedAssetIndex, dict[int, str | None]]] = {}
            cand_ids_by_cid: dict[int, set[int]] = defaultdict(set)
            for cid, comp_rows in rows_by_cid.items():
                idx, serials = _build_index_for_rows(db, cid, comp_rows)
                indexes[cid] = (idx, serials)
                cand_ids_by_cid[cid].update(serials.keys())

            # Lock all candidate DB Asset rows in strict ascending Asset.id order with company & non-merged guards.
            locked_assets: dict[int, Asset] = {}
            all_cand_ids = sorted(set().union(*cand_ids_by_cid.values()) if cand_ids_by_cid else set())
            if all_cand_ids:
                for a in (
                    db.query(Asset)
                    .filter(
                        Asset.id.in_(all_cand_ids),
                        Asset.company_id.in_(sorted(rows_by_cid.keys())),
                        Asset.merged_into_asset_id.is_(None),
                    )
                    .order_by(Asset.id.asc())
                    .with_for_update()
                    .populate_existing()
                    .all()
                ):
                    if a.id in cand_ids_by_cid.get(a.company_id, ()):
                        locked_assets[a.id] = a

            # Prelock tag_counters ONLY for categories of rows that will actually create new assets
            # (matching Slice 12.1 so update-only tagless re-imports never lock tag_counters).
            creation_categories: set[str] = set()
            for cid, r in zip(batch_cids, batch):
                if not (r.get("asset_tag") or "").strip():
                    idx_check, serials_check = indexes[cid]
                    probe = asset_matching.match_csv_row(
                        idx_check,
                        serial_number=r.get("serial_number"),
                        hostname=r.get("hostname"),
                        category=r.get("category"),
                        asset_serials=serials_check,
                    )
                    if probe.mode == "create":
                        cat = (r.get("category") or "hardware").strip().lower() or "hardware"
                        creation_categories.add(cat)
            allocator = _TagAllocator(db)
            if creation_categories:
                allocator.prelock_categories(creation_categories)

            db.info.pop("import_lookups", None)

            for offset, (row, match_cid) in enumerate(zip(batch, batch_cids)):
                row_num = start + offset + 2
                processed += 1
                idx, asset_serials = indexes[match_cid]
                res = asset_matching.match_csv_row(
                    idx,
                    asset_tag=row.get("asset_tag"),
                    serial_number=row.get("serial_number"),
                    hostname=row.get("hostname"),
                    category=row.get("category"),
                    asset_serials=asset_serials,
                )
                if res.mode in ("ambiguous", "conflict"):
                    db.add(
                        ReconciliationQueueItem(
                            company_id=match_cid,
                            source_kind="csv_import",
                            import_job_id=job.id,
                            status="open",
                            reason=res.reason,
                            incoming_label=(row.get("name") or row.get("hostname") or row.get("serial_number") or f"Row {row_num}")[:300],
                            incoming_payload=dict(row),
                            candidate_asset_ids=list(res.candidate_ids),
                            match_key=res.match_key,
                            match_value=res.match_value[:300],
                        )
                    )
                    queued += 1
                    continue

                if res.mode == "error":
                    raise csvio.CsvImportError(f"Row {row_num}: {res.error}")

                existing: Asset | None = None
                if res.mode == "update":
                    if res.asset_id is None or res.asset_id not in locked_assets:
                        raise csvio.CsvImportError(
                            f"Row {row_num}: Matched asset changed or was removed while the import was running."
                        )
                    existing = locked_assets[res.asset_id]

                form_values, row_errors = _plan_row_form(
                    db,
                    row_num,
                    row,
                    existing,
                    user=user,
                    auto_create_lookups=False,
                    pending_suppliers={},
                    pending_locations={},
                )
                if row_errors:
                    raise csvio.CsvImportError(row_errors[0])

                if existing is None:
                    target = Asset(company_id=user.company_id)
                    before = None
                else:
                    target = existing
                    before = asset_service.asset_snapshot(target)

                apply_errors = _apply_and_check_row(db, settings, user, target, form_values)
                company_id_str = form_values.get("company_id")
                if apply_errors:
                    raise csvio.CsvImportError(f"Row {row_num}: {apply_errors[0]}")

                company_id_int = int(company_id_str) if company_id_str else None
                if before is None:
                    if company_id_int is not None:
                        target.company_id = company_id_int
                    target.asset_tag = allocator.allocate(target.category)
                    target.source = "import"
                    db.add(target)
                    db.flush()
                    locked_assets[target.id] = target
                    _index_add_synthetic(idx, asset_serials, target.id, target)
                    created_tags.append(target.asset_tag)
                    audit.record(
                        db,
                        user.email,
                        "create",
                        "asset",
                        target.id,
                        f"Created {target.asset_tag} (import)",
                        changes=audit.diff({}, asset_service.asset_snapshot(target)),
                    )
                else:
                    changes = audit.diff(before, asset_service.asset_snapshot(target))
                    moved = company_id_int is not None and company_id_int != target.company_id
                    if moved and company_id_int is not None:
                        companies.move_asset(db, target, company_id_int, user.email)
                        if company_id_int in indexes:
                            dest_idx, dest_serials = indexes[company_id_int]
                            _index_add_synthetic(dest_idx, dest_serials, target.id, target)
                    _index_add_synthetic(idx, asset_serials, target.id, target)
                    if not changes and moved:
                        updated_tags.append(target.asset_tag)
                    elif not changes:
                        unchanged += 1
                    else:
                        audit.record(
                            db,
                            user.email,
                            "update",
                            "asset",
                            target.id,
                            f"Updated {target.asset_tag} (import)",
                            changes=changes,
                        )
                        updated_tags.append(target.asset_tag)

            if not atomic_single_tx:
                live_job = db.get(CsvImportJob, job_id)
                if live_job is not None:
                    live_job.processed_rows = processed
                    live_job.created_count = len(created_tags)
                    live_job.updated_count = len(updated_tags)
                    live_job.unchanged_count = unchanged
                    live_job.ambiguous_count = queued
                    live_job.updated_at = utcnow()
                db.commit()
                committed_created = len(created_tags)
                committed_updated = len(updated_tags)
                committed_unchanged = unchanged
                committed_queued = queued
                committed_processed = processed

        audit.record(
            db,
            user.email,
            "import",
            "asset",
            None,
            f"Imported {len(created_tags)} new and {len(updated_tags)} updated assets",
            changes={"created": created_tags[:500], "updated": updated_tags[:500]},
        )
        live_job = db.get(CsvImportJob, job_id)
        if live_job is not None:
            live_job.status = "completed"
            live_job.processed_rows = processed
            live_job.created_count = len(created_tags)
            live_job.updated_count = len(updated_tags)
            live_job.unchanged_count = unchanged
            live_job.ambiguous_count = queued
            live_job.payload_gzip = None
            live_job.completed_at = utcnow()
            live_job.updated_at = utcnow()
        db.commit()

        parts = [f"Import applied: {len(created_tags)} created, {len(updated_tags)} updated"]
        if unchanged:
            parts.append(f"{unchanged} unchanged")
        if queued:
            parts.append(f"{queued} queued for duplicate review")
        message = ", ".join(parts) + "."
        return True, message, {
            "created": len(created_tags),
            "updated": len(updated_tags),
            "unchanged": unchanged,
            "queued": queued,
        }
    except Exception as exc:  # noqa: BLE001 - record failure cleanly and drop stored payload
        db.rollback()
        log.exception("CSV import job %s failed", job_id)
        err_job = db.get(CsvImportJob, job_id)
        msg = str(exc) if isinstance(exc, csvio.CsvImportError) else f"Import failed ({type(exc).__name__})."
        if committed_created or committed_updated:
            msg = f"{msg} ({committed_created} created and {committed_updated} updated in earlier batches before failure.)"
        if err_job is not None:
            if committed_created or committed_updated:
                audit.record(
                    db,
                    err_job.actor_email,
                    "import",
                    "asset",
                    None,
                    f"Partial CSV import before failure: {committed_created} created and {committed_updated} updated assets",
                    changes={"created": created_tags[:committed_created][:500], "updated": updated_tags[:committed_updated][:500]},
                )
            err_job.status = "failed"
            err_job.processed_rows = committed_processed
            err_job.created_count = committed_created
            err_job.updated_count = committed_updated
            err_job.unchanged_count = committed_unchanged
            err_job.ambiguous_count = committed_queued
            err_job.error_message = msg[:1000]
            err_job.payload_gzip = None
            err_job.completed_at = utcnow()
            err_job.updated_at = utcnow()
            db.commit()
        return False, msg, {}
    finally:
        lifecycle.set_actor(db, None)


def get_owned_job(db: Session, token: str, user: User) -> CsvImportJob | None:
    """Return the CsvImportJob for ``token`` only if it belongs to ``user`` in their active company."""
    if not token or len(token) < 20 or len(token) > 64:
        return None
    return (
        db.query(CsvImportJob)
        .filter(
            CsvImportJob.token == token,
            CsvImportJob.user_id == user.id,
            CsvImportJob.company_id == user.company_id,
        )
        .one_or_none()
    )


def update_mapping_and_preview(
    db: Session,
    settings: Settings,
    job: CsvImportJob,
    user: User,
    *,
    column_map: dict[str, str],
    auto_create_lookups: bool,
    remember_mapping: bool,
) -> PreviewOutcome:
    """Apply an edited column map or auto-create toggle to a draft job and compute a fresh preview."""
    now = utcnow()
    job.column_map = dict(column_map)
    job.auto_create_lookups = bool(auto_create_lookups)
    job.updated_at = now
    job.expires_at = now + JOB_TTL
    if remember_mapping:
        save_column_mapping(db, user.company_id, list(job.raw_headers or []), job.column_map, user.email)
    preview = build_preview(db, settings, job, user)
    job.summary_json = preview.summary
    job.error_count = preview.summary["error_rows"]
    job.ambiguous_count = preview.summary["to_queue"]
    job.status = "preview"
    db.commit()
    return preview


def prune_expired(db: Session, now: datetime | None = None) -> int:
    """Clear compressed CSV payloads from expired/orphaned jobs and delete old terminal rows."""
    now = now or utcnow()
    drafts_res: Any = db.execute(
        update(CsvImportJob)
        .where(
            CsvImportJob.status.in_(("mapping", "preview")),
            CsvImportJob.expires_at < now,
        )
        .values(status="expired", payload_gzip=None, updated_at=now)
    )
    orphans_res: Any = db.execute(
        update(CsvImportJob)
        .where(
            CsvImportJob.status.in_(("queued", "running")),
            CsvImportJob.updated_at < now - ORPHAN_TIMEOUT,
        )
        .values(
            status="failed",
            error_message="Import timed out before finishing.",
            payload_gzip=None,
            completed_at=now,
            updated_at=now,
        )
    )
    has_open_queue = exists().where(
        ReconciliationQueueItem.import_job_id == CsvImportJob.id,
        ReconciliationQueueItem.status == "open",
    )
    db.execute(
        delete(CsvImportJob).where(
            CsvImportJob.status.in_(("completed", "failed", "expired")),
            CsvImportJob.updated_at < now - EXPIRED_RETENTION,
            ~has_open_queue,
        )
    )
    cleared = int(getattr(drafts_res, "rowcount", 0) or 0) + int(getattr(orphans_res, "rowcount", 0) or 0)
    db.flush()
    return cleared
