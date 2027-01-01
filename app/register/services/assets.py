"""Asset tag allocation, editable-field snapshots, form validation and filters."""
from __future__ import annotations

import copy
import re
from datetime import date
from typing import Any, cast as typing_cast

from sqlalchemy import ColumnElement, Numeric, cast, func, select, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.platform.services.money import parse_money
from app.platform.services.form_errors import FieldError, mark
from app import constants
from app.config import Settings
from app.connectors.base import normalise_mac
from app.ids import parse_id
from app.models import Asset, Location, Supplier, TagCounter, User
from app.reporting.services import metrics

# Values that mean "the box was ticked" in a form or CSV import (case-insensitive).
TRUE_VALUES = frozenset({"on", "1", "true", "yes"})

# Editable columns captured by asset_snapshot for audit diffs.
SNAPSHOT_FIELDS = (
    "name", "category", "subtype", "description",
    "owner_id", "owner_group", "custodian_id", "assigned_user_id", "department",
    "classification", "criticality", "confidentiality", "integrity", "availability",
    "contains_personal_data",
    "lifecycle_stage", "location_id", "supplier_id",
    "purchase_date", "purchase_cost", "currency", "purchase_order", "deployed_date",
    "warranty_start", "warranty_end", "support_end", "end_of_life",
    "next_review", "last_reviewed", "confirm_every_months",
    "disposal_date", "disposal_method", "disposal_evidence",
    "disposal_performed_by", "sanitisation_level", "disposal_destination", "disposal_carrier", "disposal_recycler",
    "serial_number", "hostname", "entra_device_id", "mac_addresses", "ip_addresses",
    "manufacturer", "model", "os_name", "os_version",
    "attributes", "tags", "notes",
    "source", "discovered", "last_seen",
)


def next_asset_tag(db: Session, category: str, *, rescan: bool = True) -> str:
    """Reserve the next tag for a category, e.g. HW-000042 (6-digit zero-padded sequence).

    Each call issues a new number, inside the caller's transaction:
    1. It first writes the prefix's row in tag_counters, which takes a row lock until the
       caller commits or rolls back, so a concurrent allocator (another request, a CSV import
       or a background connector sync) waits here instead of reading the same maximum. The
       first allocation for a new prefix inserts the row in a savepoint, so a concurrent first
       insert falls back to the lock. A rollback also rolls the counter back, so no numbers are lost.
    2. The number is one more than the larger of the counter and the highest tag already in
       the table (tags can arrive from imports), and the counter is set to it. The counter
       also covers assets added earlier in the same transaction but not yet flushed.

    ``rescan=False`` skips the table scan. Only use it for further allocations in a
    transaction that has already called this with ``rescan=True`` for the same prefix
    (bulk creation in a sync): the lock is held, so nobody else can have added tags since.
    """
    from app.register.services.categories import registry

    reg = registry(db)
    if not reg.is_known(category):
        raise ValueError(category)
    prefix = reg.prefix(category)
    touched = typing_cast(
        CursorResult[Any],
        db.execute(update(TagCounter).where(TagCounter.prefix == prefix).values(last=TagCounter.last)),
    ).rowcount
    if not touched:  # a prefix added after migration 0003 (or a new category prefix, 1.4.0)
        # Inside a savepoint: on PostgreSQL two first allocations for a new prefix can both get
        # here, and the second insert fails on the primary key once the first commits. Then the
        # row exists, so lock it with the same no-op update and carry on.
        try:
            with db.begin_nested():
                db.add(TagCounter(prefix=prefix, last=0))
        except IntegrityError:
            db.execute(update(TagCounter).where(TagCounter.prefix == prefix).values(last=TagCounter.last))
    last = db.execute(select(TagCounter.last).where(TagCounter.prefix == prefix)).scalar_one()
    highest = 0
    if rescan:
        # Only '<PREFIX>-<digits>' tags belong to this sequence: 'HW-LAB-999' is a hand tag that must
        # not push the sequence to HW-001000. The database works out the highest number (2.14.0;
        # before, every tag of the prefix was read into Python). [0-9] matches ASCII digits only, and
        # NUMERIC holds any length of digits. The prefix is letters and digits (categories.py checks it).
        # Up to nine digits (2.14.0): a hand tag such as HW-99999999999 would push the counter past
        # PostgreSQL's integer range and make every later allocation fail.
        pattern = f"^{re.escape(prefix)}-([0-9]{{1,9}})$"
        from app.platform.services import access

        with access.unlimited(db):  # 2.44.0: numbering sees every asset, whoever is limited
            found = db.execute(select(func.max(cast(func.substring(Asset.asset_tag, pattern), Numeric)))
                               .where(Asset.asset_tag.like(f"{prefix}-%"))).scalar()
        highest = int(found) if found is not None else 0
    issued = max(last, highest) + 1
    db.execute(update(TagCounter).where(TagCounter.prefix == prefix).values(last=issued))
    return f"{prefix}-{issued:06d}"


# The fields that name a person. Changing one needs People access, on the asset form and in the CSV import (after
# 3.19.1); a custom field of the person type counts too (person_values).
PERSON_FIELDS = ("owner_id", "custodian_id", "assigned_user_id")
PEOPLE_REFUSED = "People access is required to change assignments."


def person_values(db: Session, asset: Asset) -> dict:
    """Every person the asset names, by form key, to tell whether a save would change one."""
    from app.register.services import custom_fields

    stored = custom_fields.values_of(asset)
    return {**{key: getattr(asset, key) for key in PERSON_FIELDS},
            **{field.form_key: stored.get(field.key) for field in custom_fields.active_fields(db)
               if field.type == "person"}}


def asset_snapshot(asset: Asset) -> dict:
    """Plain dict of the asset's editable fields, for audit diffs.

    The JSON list columns are deep-copied: a snapshot must be a stable 'before' image,
    so appending to asset.tags afterwards (an import or a connector sync mutates the
    live list in place) must not change what was already snapshotted and diffed.
    """
    snapshot = {field: getattr(asset, field) for field in SNAPSHOT_FIELDS}
    for field in ("attributes", "tags", "mac_addresses", "ip_addresses"):
        if snapshot[field] is not None:
            snapshot[field] = copy.deepcopy(snapshot[field])
    # Custom field values (1.5.0) appear as custom.<key> so the audit diff names each field;
    # they are left out of the attributes blob so the same change is not listed twice.
    if isinstance(snapshot["attributes"], dict) and "custom" in snapshot["attributes"]:
        from app.register.services.custom_fields import snapshot_values

        snapshot.update(snapshot_values(asset))
        rest = {k: v for k, v in snapshot["attributes"].items() if k != "custom"}
        snapshot["attributes"] = rest or None
    return snapshot


def _serial_key_sql(column):
    """The serial number as connectors match it (app/connectors/reconcile.py ``_serial_key``): trimmed, lower case."""
    return func.lower(func.trim(column))


def _shared_serial_clause() -> ColumnElement[bool]:
    """#114: a device whose serial number another active device holds too, the same way the connectors compare
    serials (placeholders such as "To be filled by O.E.M." and one character repeated never count). Cloned virtual
    machines and devices a connector could not tell apart show up here for a person to review and merge.

    #1009: only a device in the same company counts. Otherwise typing a serial number on one's own asset would tell
    whether another company holds it. The reader's limit by tag applies inside the subquery too (access.py)."""
    other = aliased(Asset)
    key = _serial_key_sql(other.serial_number)
    shared = (select(other.company_id, key)
              .where(other.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
                     other.category.in_(constants.DEVICE_CATEGORIES), key != "",
                     key.not_in(sorted(constants.PLACEHOLDER_SERIALS)), func.ltrim(key, func.left(key, 1)) != "")
              .group_by(other.company_id, key).having(func.count() > 1))
    return (Asset.category.in_(constants.DEVICE_CATEGORIES)
            & tuple_(Asset.company_id, _serial_key_sql(Asset.serial_number)).in_(shared))


def _coverage_gap_clause(today: date) -> ColumnElement[bool]:
    """Active device missing a recent sighting from at least one enabled connector for its company (excluding active policy exceptions)."""
    from datetime import datetime, time, timedelta
    from sqlalchemy import and_, exists, or_
    from app.connectors.services import asset_matching, sightings
    from app.reporting.services import applicability
    from app.models import Integration, SourceRecord, today_utc, utcnow
    from app.platform import extensions

    cutoff = datetime.combine(today - timedelta(days=constants.STALE_DAYS), time.min)
    recent_sighting = exists(
        select(1)
        .where(
            SourceRecord.asset_id == Asset.id,
            SourceRecord.source == Integration.kind,
            sightings.same_company(Asset.company_id),
            sightings.device_record(),
            SourceRecord.retired_in_source.is_(False),
            func.coalesce(SourceRecord.last_seen, SourceRecord.synced_at) >= cutoff,
        )
        .correlate(Asset, Integration)
    )
    exempt_clause_fn = extensions.load().capability("coverage.exempt_asset_exists_clause")
    not_exempted_parts = []
    if callable(exempt_clause_fn):
        is_historical = today < today_utc()
        ref_now = datetime(today.year, today.month, today.day, 23, 59, 59, 999999) if is_historical else utcnow()
        exc_cl = exempt_clause_fn(Integration.kind, ref_now, historical=is_historical)
        if exc_cl is not None:
            not_exempted_parts.append(~exc_cl)
    missing_enabled = exists(
        select(1)
        .where(
            Integration.enabled.is_(True),
            Integration.kind.in_(constants.CONNECTOR_KINDS),
            or_(Integration.company_id == Asset.company_id, Integration.company_id.is_(None)),
            ~recent_sighting,
            *(or_(Integration.kind != kind, ~applicability.endpoint_excluded(kind))
              for kind in asset_matching.ENDPOINT_SOURCES),
            *not_exempted_parts,
        )
        .correlate(Asset)
    )
    return and_(Asset.category.in_(constants.DEVICE_CATEGORIES), missing_enabled)


def filter_clause(name: str, today: date) -> ColumnElement[bool]:
    """SQLAlchemy boolean expression for a named asset list filter (active assets only).

    3.14.0 (#576): every name but ``shared_serial`` and the DDR-029 posture facets is a shared metric definition
    (app/reporting/services/metrics.py), so Home's counts, this filter, the export and the API keep to one rule."""
    if name == "shared_serial":
        return metrics.active_clause() & _shared_serial_clause()
    if name == "critical_vulns":
        from sqlalchemy import exists
        from app.models import DeviceSecurity

        return metrics.active_clause() & exists(
            select(1).where(DeviceSecurity.asset_id == Asset.id, DeviceSecurity.critical > 0)
        )
    if name == "eos_software":
        from sqlalchemy import exists
        from app.models import DeviceSecurity

        return metrics.active_clause() & exists(
            select(1).where(DeviceSecurity.asset_id == Asset.id, DeviceSecurity.eos > 0)
        )
    if name == "unconfirmed_owner":
        from sqlalchemy import exists
        from app.models import AssetConfirmation

        return metrics.active_clause() & (
            metrics.asset_condition("no_owner", today)
            | ~exists(select(1).where(AssetConfirmation.asset_id == Asset.id))
        )
    if name == "coverage_gap":
        return metrics.active_clause() & _coverage_gap_clause(today)
    return metrics.asset_clause(name, today)


# ---------------------------------------------------------------------------
# Form validation (app/register/routes/assets.py)
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# form key -> human label, for date fields
FORM_DATE_FIELDS = (
    ("purchase_date", "Purchase date"),
    ("deployed_date", "Deployed date"),
    ("warranty_start", "Warranty start"),
    ("warranty_end", "Warranty end"),
    ("support_end", "Support end"),
    ("end_of_life", "End of life"),
    ("next_review", "Next review"),
    ("last_reviewed", "Last reviewed"),
    ("disposal_date", "Disposal date"),
)

# form key -> human label, for 1-4 rating fields
FORM_RATING_FIELDS = (
    ("criticality", "Criticality"),
    ("confidentiality", "Confidentiality"),
    ("integrity", "Integrity"),
    ("availability", "Availability"),
)

# free-text fields that are stored blank -> None
FORM_TEXT_FIELDS = (
    "subtype", "description", "owner_group", "department", "purchase_order",
    "disposal_performed_by", "disposal_destination", "disposal_carrier", "disposal_recycler",
    "serial_number", "hostname", "entra_device_id",
    "manufacturer", "model", "os_name", "os_version", "notes",
)


def _parse_date(raw: str) -> date | None:
    """Strict YYYY-MM-DD parse; None when the value is not a valid date."""
    if not _DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _csv_list(raw: object) -> list[str] | None:
    """Comma-separated string to a list of stripped, unique non-empty strings.

    Blank input yields None; a value with only separators yields an empty list.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if text == "":
        return None
    seen: list[str] = []
    for part in text.split(","):
        part = part.strip()
        if part and part not in seen:
            seen.append(part)
    return seen


def form_bool(value: object) -> bool:
    """Checkbox parsing: True only for 'on', '1', 'true' or 'yes' (stripped, case-insensitive).

    bool() of the raw form value would also turn 'false' and 'no' — the strings a CSV
    export writes for a cleared box — into a tick, so every checkbox goes through here.
    """
    return str(value if value is not None else "").strip().lower() in TRUE_VALUES


def like_pattern(needle: str) -> str:
    """ILIKE pattern that contains ``needle`` literally, with backslash as the escape char.

    Every q= search uses this: a bare '%50%%' lets a user's percent and underscore
    characters act as wildcards ('50%' matching '5000'). Always pair it with
    ``escape="\\\\"`` on the comparison.
    """
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _user_fk(
    form: dict, field: str, label: str, db: Session, errors: list[str], current: int | None = None
) -> int | None:
    """Blank -> None; otherwise the value must be an existing, active user id.

    A deactivated user is rejected the same way CSV import and triage reject them —
    unless the asset already points at that user and the form does not change it, so
    editing an unrelated field of an old asset still saves.
    """
    raw = str(form.get(field) or "").strip()
    if raw == "":
        return None
    user_id = parse_id(raw)
    if user_id is None and not (raw.isascii() and raw.isdigit()):
        errors.append(f"{label} must be blank or an existing user.")
        return None
    user = db.get(User, user_id) if user_id is not None else None  # an id past the integer range exists nowhere
    if user is None:
        errors.append(f"{label} must be an existing user.")
        return None
    if not user.is_active and user.id != current:
        errors.append(f"{label} belongs to a deactivated user.")
        return None
    return user.id


def _entity_fk(form: dict, field: str, label: str, db: Session, model, errors: list[str]) -> int | None:
    """Blank -> None; otherwise the value must exist in the referenced table."""
    raw = str(form.get(field) or "").strip()
    if raw == "":
        return None
    if not (raw.isascii() and raw.isdigit()):
        errors.append(f"{label} must be blank or an existing {label.lower()}.")
        return None
    entity_id = parse_id(raw)  # past the integer range: exists nowhere (2.12.0)
    if entity_id is None or db.get(model, entity_id) is None:
        errors.append(f"{label} must be an existing {label.lower()}.")
        return None
    return entity_id


def _form_text(asset: Asset, field: str) -> str:
    """The stored value of ``field`` as the asset form writes it (a date as YYYY-MM-DD, a list comma-separated)."""
    value = getattr(asset, field)
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def untouched_refresh_fields(asset: Asset, form: dict) -> dict:
    """#495: the form with every connector- or maker-refreshed field the person left alone put back to the stored value.

    The edit form posts, with each of those fields, the value it had when the form was drawn (``rendered_<field>``). A
    field whose posted value still equals that render-time value was not edited: a sync or lookup may have refreshed
    it since, so the stored value stays and the field is neither overwritten nor pinned as manual. A field with no
    render-time value (the API, the CSV import, an older page, a tampered form) is left as posted. The hidden value
    only decides whether the person edited the field; the value written is always the posted or the stored one.
    """
    if asset.id is None:
        return form
    out = None
    for field in (*constants.CONNECTOR_MANAGED_FIELDS, *constants.MAKER_REFRESH_FIELDS):
        key = constants.RENDERED_PREFIX + field
        if key not in form or field not in form:
            continue
        if str(form[field] or "").strip() == str(form[key] or "").strip():
            out = dict(form) if out is None else out
            out[field] = _form_text(asset, field)
    return form if out is None else out


def release_manual_override(db: Session, asset: Asset, field: str, actor: User) -> bool:
    """Explicitly release a ``MANUAL_SOURCE`` pin on ``field`` so connectors may update it again (audited)."""
    from app.platform.services import audit

    if field not in constants.RELEASABLE_MANUAL_FIELDS:
        raise ValueError("Unsupported field for releasing manual override.")
    attrs = dict(asset.attributes or {})
    owners = dict(attrs.get("field_sources") or {})
    if owners.get(field) != constants.MANUAL_SOURCE:
        return False
    owners.pop(field, None)
    if owners:
        attrs["field_sources"] = owners
    else:
        attrs.pop("field_sources", None)
    released = sorted(set(attrs.get("released_overrides") or ()) | {field})
    attrs["released_overrides"] = released
    asset.attributes = attrs or None
    audit.record(
        db,
        actor.email,
        "update",
        "asset",
        asset.id,
        f"Released manual override on {field} for {asset.asset_tag}",
        changes={"field_sources." + field: [constants.MANUAL_SOURCE, None]},
    )
    from app.platform import extensions

    invalidate_reliability = extensions.load().capability("reconcile.invalidate_reliability_cache")
    if callable(invalidate_reliability):
        invalidate_reliability(db, asset.id)
    return True


SYNCED_OWNER_MARKS: tuple[str, ...] = (
    "owner_from_sharepoint",
    "owner_from_directory",
    "owner_from_mailboxes",
)


def clear_synced_owner_marks(asset: Asset) -> None:
    """Clear connector-set owner markers when an asset's owner is set or changed manually (#1066)."""
    if not isinstance(asset.attributes, dict):
        return
    if any(mark_key in asset.attributes for mark_key in SYNCED_OWNER_MARKS):
        attrs = dict(asset.attributes)
        for mark_key in SYNCED_OWNER_MARKS:
            attrs.pop(mark_key, None)
        asset.attributes = attrs or None


def apply_asset_form(asset: Asset, form: dict, db: Session, settings: Settings) -> list[str]:
    """Validate an asset form and set every field that parses onto ``asset``.

    Returns a list of human-readable error messages (empty when the form is
    valid). The caller must not commit when the returned list is non-empty:
    roll back, or drop a freshly created asset, and re-render the form with
    the errors and the submitted values. Unknown form keys are ignored.
    """
    errors: list[str] = []
    form = untouched_refresh_fields(asset, form)  # #495: a stale form does not overwrite or pin a refreshed field
    refreshed_before = {f: getattr(asset, f)
                        for f in (*constants.CONNECTOR_MANAGED_FIELDS, *constants.MAKER_REFRESH_FIELDS)}
    stored_months, stored_due = asset.confirm_every_months, asset.next_review  # 2.9.0, see below
    had_owner = bool(asset.owner_id is not None or (asset.owner_group or "").strip())
    stored_category, stored_stage = asset.category, asset.lifecycle_stage  # 2.12.0, see below

    name = str(form.get("name") or "").strip()
    if not name:
        errors.append(FieldError("Name is required.", "name"))
    elif len(name) > 300:
        errors.append(FieldError("Name must be at most 300 characters.", "name"))
    else:
        asset.name = name

    from app.register.services.categories import registry

    reg = registry(db)
    category = str(form.get("category") or "").strip()
    # An available category, or the one the asset already has (it may have been hidden since).
    if reg.is_active(category) or (reg.is_known(category) and category == asset.category):
        asset.category = category
    else:
        errors.append(FieldError("Category must be one of the known categories.", "category"))

    # Fields that do not apply to the category are neither validated nor kept: a value
    # left over from a previous category (or a CSV column) would otherwise sit hidden.
    hidden = set(hidden_fields(category, db))
    if hidden:
        form = {k: v for k, v in form.items() if k not in hidden}

    # 3.13.0 (#201): a person moves an asset only along the allowed transitions, with an optional reason that the
    # stage history keeps (app/register/services/lifecycle.py). A new asset may start in any stage.
    from app.register.services import lifecycle

    stage = str(form.get("lifecycle_stage") or "").strip()
    problem = lifecycle.transition_error(stored_stage if asset.id is not None else None, stage)
    if problem:
        errors.append(FieldError(problem, "lifecycle_stage"))
    else:
        asset.lifecycle_stage = stage
        if asset.id is not None and stage != stored_stage:
            if len(" ".join(str(form.get("stage_reason") or "").split())) > lifecycle.REASON_MAX:
                errors.append(FieldError(f"The reason must be at most {lifecycle.REASON_MAX} characters.",
                                         "stage_reason"))
            lifecycle.reason_for_next_flush(db, form.get("stage_reason"))

    for field, label in FORM_RATING_FIELDS:
        raw = str(form.get(field) or "").strip()
        if raw == "":
            setattr(asset, field, None)
            continue
        try:
            rating = int(raw)
        except ValueError:
            errors.append(FieldError(f"{label} must be a whole number from 1 to 4, or blank.", field))
            continue
        if not 1 <= rating <= 4:
            errors.append(FieldError(f"{label} must be between 1 and 4.", field))
        else:
            setattr(asset, field, rating)

    classification = str(form.get("classification") or "").strip()
    # Active levels only, except that an asset keeps the level it already has (it may have
    # been deactivated since): saving the asset unchanged must not fail or clear it.
    from app.register.services.classification import problem as classification_problem

    message = classification_problem(db, classification, asset.classification)
    if message:
        errors.append(FieldError(message, "classification"))
    else:
        asset.classification = classification or None

    asset.contains_personal_data = form_bool(form.get("contains_personal_data"))

    for field, label in FORM_DATE_FIELDS:
        raw = str(form.get(field) or "").strip()
        if raw == "":
            setattr(asset, field, None)
            continue
        parsed = _parse_date(raw)
        if parsed is None:
            errors.append(FieldError(f"{label} must be a date in YYYY-MM-DD format, or blank.", field))
        else:
            setattr(asset, field, parsed)

    if (
        asset.warranty_start is not None
        and asset.warranty_end is not None
        and asset.warranty_end < asset.warranty_start
    ):
        errors.append(FieldError("Warranty end must be on or after the warranty start.", "warranty_end"))

    # Exact money (2.14.0): app/platform/services/money.py refuses more than two decimal places, never rounds.
    cost, cost_problem = parse_money(form.get("purchase_cost"), "Purchase cost")
    if cost_problem:
        errors.append(FieldError(cost_problem, "purchase_cost"))
    else:
        asset.purchase_cost = cost

    # Currency is case-insensitive input: 'gbp' is stored as 'GBP' so exports and
    # filtering see one form. Anything that is not three ASCII letters is rejected.
    currency = str(form.get("currency") or "").strip().upper()
    if "currency" in hidden:
        pass  # no money fields for this category; keep the column's existing value
    elif len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        errors.append(FieldError("Currency must be exactly three letters, for example GBP.", "currency"))
    else:
        asset.currency = currency

    # Owner confirmation frequency (2.9.0): only when the form has the field, so a CSV import or an
    # older form never clears it. When the effective frequency changes and the editor left Next review
    # as it was, the due date moves to last confirmed plus the new frequency, as a category or
    # organisation change does. From 2.12.0 a change of category that changes the frequency counts too.
    if "confirm_every_months" in form:
        from app.collaboration.services import confirmations

        months, problem = confirmations.parse_months(form.get("confirm_every_months"))
        if problem:
            errors.append(FieldError(problem, "confirm_every_months"))
        else:
            asset.confirm_every_months = months
    if asset.last_reviewed is not None:
        from app.collaboration.services import confirmations

        by_category, config = confirmations.category_months(db), confirmations.load(db)
        after = confirmations.months_for(asset, by_category, config)
        if asset.id is None and asset.next_review is None:
            # #120: a newly added asset with a last review date and blank next review always gets its due date.
            asset.next_review = confirmations.add_months(asset.last_reviewed, after)
        elif asset.id is not None and asset.next_review == stored_due:
            before = stored_months or by_category.get(stored_category) or config.default_months
            if after != before:
                asset.next_review = confirmations.add_months(asset.last_reviewed, after)

    owner_before = asset.owner_id
    start = len(errors)
    asset.owner_id = _user_fk(form, "owner_id", "Owner", db, errors, current=asset.owner_id)
    mark(errors, start, "owner_id")
    start = len(errors)
    asset.custodian_id = _user_fk(form, "custodian_id", "Custodian", db, errors, current=asset.custodian_id)
    mark(errors, start, "custodian_id")
    assigned_before = asset.assigned_user_id
    start = len(errors)
    asset.assigned_user_id = _user_fk(
        form, "assigned_user_id", "Assigned user", db, errors, current=asset.assigned_user_id
    )
    mark(errors, start, "assigned_user_id")
    if asset.id is not None:
        # A device that is checked out keeps its recipient as the assigned user and stays active
        # until the return is recorded (2.12.0 review fix), so the check-out record and the asset
        # never disagree about who holds it.
        from app.collaboration.services.checkouts import open_checkout

        holding = open_checkout(db, asset.id)
        if holding is not None:
            if asset.assigned_user_id != assigned_before and asset.assigned_user_id != holding.user_id:
                errors.append(FieldError(f"This device is checked out to {holding.recipient_name}. Record its "
                                         "return before assigning it to someone else.", "assigned_user_id"))
            if asset.lifecycle_stage in constants.INACTIVE_STAGES and stored_stage not in constants.INACTIVE_STAGES:
                errors.append(FieldError(f"This device is checked out to {holding.recipient_name}. Record its "
                                         "return before retiring or disposing of it.", "lifecycle_stage"))
    start = len(errors)
    asset.location_id = _entity_fk(form, "location_id", "Location", db, Location, errors)
    mark(errors, start, "location_id")
    start = len(errors)
    asset.supplier_id = _entity_fk(form, "supplier_id", "Supplier", db, Supplier, errors)
    mark(errors, start, "supplier_id")

    disposal_method = str(form.get("disposal_method") or "").strip()
    if disposal_method and disposal_method not in constants.DISPOSAL_METHODS:
        errors.append(FieldError("Disposal method must be one of the known methods, or blank.", "disposal_method"))
    else:
        asset.disposal_method = disposal_method or None

    level = str(form.get("sanitisation_level") or "").strip()
    if level and level not in constants.SANITISATION_LEVELS:
        errors.append(FieldError("Sanitisation level must be one of the known levels, or blank.", "sanitisation_level"))
    else:
        asset.sanitisation_level = level or None

    if asset.lifecycle_stage == "disposed":
        if "disposal_method" in hidden:
            if asset.disposal_date is None:
                errors.append(FieldError("Disposed assets need a disposal date.", "disposal_date"))
        elif asset.disposal_date is None or asset.disposal_method is None:
            errors.append(FieldError("Disposed assets need a disposal date and a disposal method.",
                                     "disposal_date" if asset.disposal_date is None else "disposal_method"))
        # 3.13.0 (#204): entering Disposed needs evidence, the asset's own or its batch's. An asset that is already
        # disposed keeps being editable (older records had none).
        if stored_stage != "disposed":
            from app.register.services import disposal

            if disposal.evidence_count(db, asset) < 1:
                errors.append(FieldError(
                    "Disposed assets need at least one piece of disposal evidence. "
                    + ("Save the asset, add its evidence on the asset page, then set the stage to Disposed."
                       if asset.id is None else
                       "Add it on the asset page (Disposal evidence), then set the stage to Disposed."),
                    "lifecycle_stage"))

    for field in FORM_TEXT_FIELDS:
        value = str(form.get(field) or "").strip()
        if field == "owner_group":
            # Spaces inside collapse to one, as team names do (2.12.0 review fix), so "Service  Desk"
            # still belongs to the team "Service Desk".
            value = " ".join(value.split())
        limit = column_limit(field)
        if len(value) > limit:
            errors.append(FieldError(f"{field.replace('_', ' ').capitalize()} must be at most {limit} characters.", field))
            continue
        setattr(asset, field, value or None)

    # #697: newly owned active assets (person or team owner_group) with a blank next_review receive the initial
    # confirmation grace window rather than becoming immediately overdue on Day 1 (placed after FORM_TEXT_FIELDS
    # so owner_group is populated; never overrides an explicit clearing of a stored date).
    has_owner = bool(asset.owner_id is not None or (asset.owner_group or "").strip())
    explicitly_cleared_due = stored_due is not None and asset.next_review is None
    if has_owner and (asset.id is None or not had_owner) and not explicitly_cleared_due:
        from app.collaboration.services import confirmations

        confirmations.apply_initial_grace(db, asset)

    # 2.44.0 (docs/TAG-ACCESS-SPEC.md design calls 7 and 10): tags come from the admin-managed list, as hand tags;
    # app/register/services/tags.py checks the names and a limited person's changes, and writes the rows at flush.
    from app.register.services import tags as tag_service

    errors.extend(FieldError(message, "tags") for message in tag_service.apply_form_tags(db, asset, form.get("tags")))

    for field, label in (("mac_addresses", "MAC addresses"), ("ip_addresses", "IP addresses")):
        values = _csv_list(form.get(field))
        if values and (len(values) > MAX_LIST_ITEMS or any(len(v) > MAX_LIST_ITEM_LENGTH for v in values)):
            errors.append(FieldError(f"{label}: at most {MAX_LIST_ITEMS} entries of up to {MAX_LIST_ITEM_LENGTH} "
                                     "characters each.", field))
            continue
        if field == "mac_addresses" and values:
            # Manual MACs go through the same normaliser as discovered ones, so 'AABB...FF'
            # and 'aa-bb-...' become one comparable form; unparseable values are refused.
            normalised: list[str] = []
            rejected = False
            for value in values:
                mac = normalise_mac(value)
                if mac is None:
                    errors.append(FieldError(f"{label}: '{value}' is not a MAC address; use 12 hex digits, "
                                             "e.g. AA-BB-CC-DD-EE-FF.", field))
                    rejected = True
                elif mac not in normalised:
                    normalised.append(mac)
            if rejected:
                continue
            values = normalised
        setattr(asset, field, values)

    for field in hidden:
        if field != "currency":
            setattr(asset, field, None)

    if reg.is_known(category):
        details = parse_details(category, form, errors, db)
        attributes = dict(asset.attributes or {})  # keep connector keys (field_sources, discovery)
        if details:
            attributes["details"] = details
        else:
            attributes.pop("details", None)
        # Custom fields (1.5.0): form keys custom_<key>, validated per type in services/custom_fields.
        from app.register.services.custom_fields import parse_form as parse_custom, values_of

        # The company the asset will be in: the one the form chooses, else its own.
        company_id = parse_id(str(form.get("company_id") or "")) or asset.company_id
        custom = parse_custom(db, category, form, values_of(asset), errors, company_id)
        if custom:
            attributes["custom"] = custom
        else:
            attributes.pop("custom", None)
        # A person changing a field that connectors refresh takes ownership of it, so the next
        # sync does not undo the edit (app/connectors/reconcile.py). Clearing it hands it back.
        owners = dict(attributes.get("field_sources") or {})
        released = set(attributes.get("released_overrides") or ())
        for field, old in refreshed_before.items():
            new = getattr(asset, field)
            if new == old:
                continue
            released.discard(field)
            if new in (None, "", []):
                owners.pop(field, None)
            else:
                owners[field] = constants.MANUAL_SOURCE
        if owners:
            attributes["field_sources"] = owners
        else:
            attributes.pop("field_sources", None)
        if released:
            attributes["released_overrides"] = sorted(released)
        else:
            attributes.pop("released_overrides", None)
        if asset.owner_id != owner_before:
            for mark_key in SYNCED_OWNER_MARKS:
                attributes.pop(mark_key, None)
        if attributes != (asset.attributes or {}):
            asset.attributes = attributes or None  # new dict so SQLAlchemy sees the JSON change

    return errors


MAX_TEXT = 20000           # Text columns (description, notes)
MAX_LIST_ITEMS = 64        # tags, MAC and IP addresses
MAX_LIST_ITEM_LENGTH = 100


def column_limit(field: str) -> int:
    """Maximum length for a free-text Asset field: the column width, or MAX_TEXT for Text columns."""
    return getattr(Asset.__table__.c[field].type, "length", None) or MAX_TEXT


DETAIL_PREFIX = "detail_"
DETAIL_MAX = 500


def hidden_fields(category: str, db: Session | None = None) -> tuple[str, ...]:
    """Asset fields that do not apply to ``category`` (empty for an unknown category).

    With ``db``, from the categories table (1.4.0). Without it, the built-in seed rules in
    constants (used by tests of those rules; runtime code always passes ``db``).
    """
    if db is not None:
        from app.register.services.categories import registry

        return registry(db).hidden(category)
    return constants.CATEGORY_HIDDEN_FIELDS.get(category, ())


def field_label(category: str, field: str, default: str, db: Session | None = None) -> str:
    """The label for ``field`` on a ``category`` asset (some categories rename fields); see hidden_fields for ``db``."""
    if db is not None:
        from app.register.services.categories import registry

        return registry(db).field_label(category, field, default)
    return constants.CATEGORY_FIELD_LABELS.get(category, {}).get(field, default)


def parse_details(category: str, form: dict, errors: list[str], db: Session | None = None) -> dict[str, str]:
    """Validate the category-specific ``detail_<key>`` form fields; returns only non-blank values."""
    if db is not None:
        from app.register.services.categories import registry

        definitions = registry(db).details(category)
    else:
        definitions = constants.CATEGORY_DETAIL_FIELDS.get(category, [])
    details: dict[str, str] = {}
    for key, label, kind, options, _help in definitions:
        raw = str(form.get(DETAIL_PREFIX + key) or "").strip()
        if raw == "":
            continue
        if len(raw) > DETAIL_MAX:
            errors.append(f"{label} must be at most {DETAIL_MAX} characters.")
        elif kind == "select" and options is not None and raw not in options:
            errors.append(f"{label} must be one of the listed options, or blank.")
        elif kind == "url" and not re.match(r"^https?://[^\s/$.?#][^\s]*$", raw, re.IGNORECASE):
            errors.append(f"{label} must be a web address starting with https:// or http://.")
        else:
            details[key] = raw
    return details
