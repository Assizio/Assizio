"""Custom asset fields: definitions, validation and value conversion (FINAL, 1.5.0).

Values live in Asset.attributes["custom"][key], one JSON value per field:
  text, long_text, url, date (ISO), yes_no_unknown, choice -> string
  number -> int or float (finite)       person -> int user id       checkbox -> true
A blank value (or an unticked box) is not stored.

Rules
- key and type never change once created, because stored values depend on both.
- A field applies to the categories it lists, or to every category when it lists none.
  On save, values of fields that do not apply to the asset's category are dropped, like
  hidden standard fields. Values of inactive fields are kept untouched and not shown on
  the form.
- A removed choice, or a person since deactivated, is still accepted when the asset already
  has it (saving unchanged must not fail), but cannot be newly chosen.
- A field can be deleted only while no asset holds a value for it; otherwise deactivate it.
- Required fields must be filled when an asset in an applicable category is saved through
  the form or a CSV import. Connectors do not go through the form.

Definitions are cached on the session like app/register/services/categories.py. Writes flush, audit
(entity_type "custom_field") and raise CustomFieldError; the caller commits.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import ColumnElement, event, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.platform.services.form_errors import FieldError
from app.ids import parse_id
from app.models import Asset, CustomField, User
from app.platform.services import audit

TYPES: dict[str, str] = {
    "text": "Text",
    "long_text": "Long text",
    "number": "Number",
    "date": "Date",
    "yes_no_unknown": "Yes, no or unknown",
    "checkbox": "Tick box",
    "choice": "Choice list",
    "person": "Person",
    "url": "Web address (URL)",
}
FILTERABLE_TYPES = ("choice", "yes_no_unknown", "checkbox")
FORM_PREFIX = "custom_"
CSV_PREFIX = "custom."
CACHE_KEY = "custom_field_definitions"
KEY_RE = re.compile(r"[a-z][a-z0-9_]{1,39}")
TEXT_MAX = 500
LONG_TEXT_MAX = 5000
URL_MAX = 500
NUMBER_LIMIT = 1e15
LABEL_MAX = 100
HELP_MAX = 300
CHOICE_MAX = 100
CHOICES_MAX_ITEMS = 50
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class CustomFieldError(ValueError):
    """A change to the custom fields that cannot be made; the message is shown to the admin."""


@dataclass(frozen=True)
class FieldInfo:
    """One field definition as plain data (safe to cache)."""

    key: str
    label: str
    type: str
    categories: tuple[str, ...]
    required: bool
    help_text: str
    choices: tuple[str, ...]
    rank: int
    is_active: bool

    @property
    def form_key(self) -> str:
        return FORM_PREFIX + self.key

    @property
    def csv_column(self) -> str:
        return CSV_PREFIX + self.key

    @property
    def type_label(self) -> str:
        return TYPES.get(self.type, self.type)

    def applies_to(self, category: str) -> bool:
        return not self.categories or category in self.categories


def form_key(key: str) -> str:
    return FORM_PREFIX + key


def csv_column(key: str) -> str:
    return CSV_PREFIX + key


# ------------------------------------------------------------------------------- reads
def _info(row: CustomField) -> FieldInfo:
    return FieldInfo(
        key=row.key, label=row.label, type=row.type,
        categories=tuple(str(c) for c in (row.categories or [])),
        required=bool(row.required), help_text=row.help_text or "",
        choices=tuple(str(c) for c in (row.choices or [])),
        rank=row.rank, is_active=bool(row.is_active),
    )


def definitions(db: Session) -> list[FieldInfo]:
    """Every field definition in rank order, cached on the session until a write or rollback."""
    cached = db.info.get(CACHE_KEY)
    if isinstance(cached, list):
        return cached
    fields = [_info(row) for row in db.query(CustomField).order_by(CustomField.rank, CustomField.key).all()]
    db.info[CACHE_KEY] = fields
    return fields


def invalidate(db: Session) -> None:
    db.info.pop(CACHE_KEY, None)


@event.listens_for(Session, "after_rollback")
def _drop_cache_on_rollback(session: Session) -> None:
    session.info.pop(CACHE_KEY, None)


def get(db: Session, key: str) -> FieldInfo | None:
    return next((f for f in definitions(db) if f.key == key), None)


def active_fields(db: Session) -> list[FieldInfo]:
    return [f for f in definitions(db) if f.is_active]


def active_for(db: Session, category: str) -> list[FieldInfo]:
    """Active fields that apply to `category`, in rank order: what the asset form shows."""
    return [f for f in active_fields(db) if f.applies_to(category)]


def filterable_fields(db: Session) -> list[FieldInfo]:
    """Active choice, yes/no/unknown and tick-box fields: the ones the asset list can filter on."""
    return [f for f in active_fields(db) if f.type in FILTERABLE_TYPES]


def values_of(asset: Asset) -> dict[str, Any]:
    """The asset's stored custom values (a copy)."""
    custom = (asset.attributes or {}).get("custom")
    return dict(custom) if isinstance(custom, dict) else {}


def choice_options(field: FieldInfo, current: Any = None) -> list[tuple[str, str]]:
    """(value, label) for a choice field's select: its choices, plus a retired current value."""
    out = [(c, c) for c in field.choices]
    if isinstance(current, str) and current and current not in field.choices:
        out.append((current, f"{current} (no longer offered)"))
    return out


# ------------------------------------------------------------------------------- conversion
def to_form_value(field: FieldInfo, value: Any) -> str:
    """A stored value as the string the form (and _asset_to_form) uses."""
    if value is None:
        return ""
    if field.type == "checkbox":
        return "on" if value is True else ""
    if field.type == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number_text(value)
    return str(value)


def _number_text(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    return str(int(value)) if value.is_integer() else repr(value)


def display_value(db: Session, field: FieldInfo, value: Any) -> str:
    """A stored value as text for the detail page and the register ("" when unset)."""
    if value is None or value == "":
        return ""
    if field.type == "checkbox":
        return "Yes" if value is True else ""
    if field.type == "yes_no_unknown":
        return constants.YES_NO_UNKNOWN.get(str(value), str(value))
    if field.type == "date":
        try:
            parsed = date.fromisoformat(str(value))
        except ValueError:
            return str(value)
        return parsed.strftime("%d %b %Y").lstrip("0")
    if field.type == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number_text(value)
    if field.type == "person":
        user = db.get(User, value) if isinstance(value, int) else None
        return user.display_name if user else f"Unknown person (#{value})"
    return str(value)


def to_csv_value(db: Session, field: FieldInfo, value: Any) -> str:
    """A stored value for the CSV export: people as email addresses, tick boxes as yes or blank."""
    if value is None:
        return ""
    if field.type == "person":
        user = db.get(User, value) if isinstance(value, int) else None
        return user.email if user else ""
    if field.type == "checkbox":
        return "yes" if value is True else ""
    return to_form_value(field, value)


def from_csv_value(db: Session, field: FieldInfo, raw: str) -> tuple[str, str | None]:
    """A CSV cell as the form string apply_asset_form expects, or an error message.

    People are given by email address; everything else is the same text the form takes.
    """
    text = (raw or "").strip()
    if field.type != "person" or not text:
        return text, None
    user = db.query(User).filter(func.lower(User.email) == text.lower()).first()
    if user is None:
        return "", f"{field.label}: '{text[:100]}' is not a known user."
    return str(user.id), None


# ------------------------------------------------------------------------------- validation
def _parse_one(db: Session, field: FieldInfo, raw: Any, current: Any,
               company_id: int | None = None) -> tuple[Any, str | None]:
    """(value to store or None for blank, error message or None). A newly chosen person must belong to ``company_id``."""
    label = field.label
    if field.type == "checkbox":
        from app.register.services.assets import form_bool

        return (True if form_bool(raw) else None), None
    text = str(raw if raw is not None else "").strip()
    if text == "":
        return None, None
    if field.type == "text":
        if len(text) > TEXT_MAX:
            return None, f"{label} must be at most {TEXT_MAX} characters."
        if _CONTROL_RE.search(text):
            return None, f"{label} contains characters that are not allowed."
        return text, None
    if field.type == "long_text":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if len(text) > LONG_TEXT_MAX:
            return None, f"{label} must be at most {LONG_TEXT_MAX} characters."
        if _CONTROL_KEEP_NEWLINE_RE.search(text):
            return None, f"{label} contains characters that are not allowed."
        return text, None
    if field.type == "number":
        try:
            number = float(text)
        except ValueError:
            return None, f"{label} must be a number."
        if not math.isfinite(number) or abs(number) > NUMBER_LIMIT:
            return None, f"{label} must be a number between -1,000,000,000,000,000 and 1,000,000,000,000,000."
        return (int(number) if number.is_integer() and re.fullmatch(r"[+-]?[0-9]+(\.0*)?", text) else number), None
    if field.type == "date":
        if not _DATE_RE.fullmatch(text):
            return None, f"{label} must be a date in the form YYYY-MM-DD."
        try:
            return date.fromisoformat(text).isoformat(), None
        except ValueError:
            return None, f"{label} must be a real date."
    if field.type == "yes_no_unknown":
        if text not in constants.YES_NO_UNKNOWN:
            return None, f"{label} must be yes, no or unknown."
        return text, None
    if field.type == "choice":
        if text in field.choices or text == current:
            return text, None
        return None, f"{label} must be one of the listed options."
    if field.type == "person":
        if not (text.isascii() and text.isdigit()):
            return None, f"{label} must be an existing person."
        user_id = parse_id(text)
        user = db.get(User, user_id) if user_id is not None else None
        if user is None:
            return None, f"{label} must be an existing person."
        if not user.is_active and user_id != current:
            return None, f"{label} must be an active person."
        if user_id != current and company_id is not None and user.company_id != company_id:  # #851, as for the owner
            return None, f"{label} must belong to the selected company."
        return user_id, None
    if field.type == "url":
        if len(text) > URL_MAX:
            return None, f"{label} must be at most {URL_MAX} characters."
        parts = urlsplit(text)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc or re.search(r"\s", text) or _CONTROL_RE.search(text):
            return None, f"{label} must be a web address starting with http:// or https://."
        return text, None
    return None, f"{label} has an unknown type."


def parse_form(db: Session, category: str, form: dict, current: dict, errors: list[str],
               company_id: int | None = None) -> dict[str, Any]:
    """The new custom values for an asset in `category` from form keys custom_<key>.

    Appends messages to `errors`. Inactive fields keep their current values; fields that do
    not apply to the category are dropped; keys with no definition are kept (none expected).
    `company_id` is the asset's company, which a newly chosen person must belong to (#851).
    """
    defined = {f.key: f for f in definitions(db)}
    result: dict[str, Any] = {}
    for key, value in current.items():
        field = defined.get(key)
        if field is None or not field.is_active:
            result[key] = value
    for field in active_for(db, category):
        value, problem = _parse_one(db, field, form.get(field.form_key), current.get(field.key), company_id)
        if problem:
            errors.append(FieldError(problem, f"custom-{field.key}"))
            if field.key in current:
                result[field.key] = current[field.key]
            continue
        if value is None:
            if field.required:
                errors.append(FieldError(f"{field.label} is required." if field.type != "checkbox"
                                         else f"{field.label} must be ticked.", f"custom-{field.key}"))
            continue
        result[field.key] = value
    return result


def snapshot_values(asset: Asset) -> dict[str, Any]:
    """custom.<key> -> value, for audit diffs (asset_snapshot)."""
    return {CSV_PREFIX + key: value for key, value in values_of(asset).items()}


# ------------------------------------------------------------------------------- queries
def filter_clause(field: FieldInfo, value: str) -> ColumnElement[bool]:
    """Asset list filter for a choice, yes/no/unknown or tick-box field.

    For a tick box, value "yes" means ticked and anything else means not ticked (absent).
    """
    path = Asset.attributes[("custom", field.key)]
    if field.type == "checkbox":
        ticked = path.as_boolean() == True  # noqa: E712 - SQL comparison, not Python truthiness
        return ticked if value == "yes" else or_(path.as_string().is_(None), ~ticked)
    return path.as_string() == value


def usage_count(db: Session, key: str) -> int:
    """How many assets hold a value for the field."""
    return db.query(func.count(Asset.id)).filter(Asset.attributes[("custom", key)].as_string().isnot(None)).scalar() or 0


def usage_counts(db: Session) -> dict[str, int]:
    return {f.key: usage_count(db, f.key) for f in definitions(db)}


def person_is_referenced(db: Session, user_id: int) -> bool:
    """True when any asset names the user in a person field (active or not)."""
    for field in definitions(db):
        if field.type != "person":
            continue
        hit = db.query(Asset.id).filter(Asset.attributes[("custom", field.key)].as_integer() == user_id).first()
        if hit is not None:
            return True
    return False


# ------------------------------------------------------------------------------- writes
def slug_for(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = "field_" + slug
    return slug[:40].rstrip("_")


def _clean_label(db: Session, raw: str, exclude_key: str | None = None) -> str:
    label = (raw or "").strip()
    if not label:
        raise CustomFieldError("Label is required.")
    if len(label) > LABEL_MAX:
        raise CustomFieldError(f"Label must be at most {LABEL_MAX} characters.")
    if _CONTROL_RE.search(label):
        raise CustomFieldError("Label contains characters that are not allowed.")
    query = db.query(CustomField).filter(func.lower(CustomField.label) == label.lower())
    if exclude_key is not None:
        query = query.filter(CustomField.key != exclude_key)
    if query.first() is not None:
        raise CustomFieldError(f"A field called {label!r} already exists.")
    return label


def _clean_help(raw: str) -> str:
    text = (raw or "").strip()
    if len(text) > HELP_MAX:
        raise CustomFieldError(f"Help text must be at most {HELP_MAX} characters.")
    if _CONTROL_RE.search(text):
        raise CustomFieldError("Help text contains characters that are not allowed.")
    return text


def _clean_categories(db: Session, raw: list[str] | None) -> list[str]:
    from app.register.services.categories import registry

    reg = registry(db)
    chosen = list(dict.fromkeys(c for c in (raw or []) if c))
    unknown = [c for c in chosen if not reg.is_known(c)]
    if unknown:
        raise CustomFieldError("Unknown category: " + ", ".join(unknown[:3]) + ".")
    return [k for k in reg.categories if k in chosen]


def parse_choices(raw: str | list[str] | None) -> list[str]:
    items = raw if isinstance(raw, list) else (raw or "").replace("\r", "\n").split("\n")
    out: list[str] = []
    for item in items:
        value = str(item).strip()
        if not value or value in out:
            continue
        if len(value) > CHOICE_MAX:
            raise CustomFieldError(f"Each choice must be at most {CHOICE_MAX} characters.")
        if _CONTROL_RE.search(value):
            raise CustomFieldError("A choice contains characters that are not allowed.")
        out.append(value)
    if len(out) > CHOICES_MAX_ITEMS:
        raise CustomFieldError(f"At most {CHOICES_MAX_ITEMS} choices.")
    return out


def _snapshot(row: CustomField) -> dict:
    return {
        "label": row.label, "type": row.type, "categories": list(row.categories or []), "required": row.required,
        "help_text": row.help_text, "choices": list(row.choices or []), "rank": row.rank, "is_active": row.is_active,
    }


def _get_row(db: Session, key: str) -> CustomField:
    row = db.get(CustomField, key)
    if row is None:
        raise CustomFieldError("No such field.")
    return row


def _audit(db: Session, actor: str, action: str, key: str, summary: str, changes: dict | None) -> None:
    audit.record(db, actor, action, "custom_field", None, f"{summary} ({key})"[:500], changes)


def add(db: Session, label: str, field_type: str, categories: list[str] | None, required: bool,
        help_text: str, choices: str | list[str] | None, actor: str, key: str | None = None) -> CustomField:
    """A new active field at the end of the list."""
    clean_label = _clean_label(db, label)
    if field_type not in TYPES:
        raise CustomFieldError("Choose a field type from the list.")
    clean_key = (key or slug_for(clean_label)).strip()
    if not KEY_RE.fullmatch(clean_key):
        raise CustomFieldError("Key must be 2 to 40 characters: a lower-case letter, then lower-case letters, digits or underscores.")
    if db.get(CustomField, clean_key) is not None:
        raise CustomFieldError(f"A field with the key {clean_key} already exists; change the label or give a key.")
    clean_choices = parse_choices(choices) if field_type == "choice" else []
    if field_type == "choice" and not clean_choices:
        raise CustomFieldError("A choice list needs at least one choice.")
    top = db.query(func.max(CustomField.rank)).scalar() or 0
    row = CustomField(
        key=clean_key, label=clean_label, type=field_type, categories=_clean_categories(db, categories),
        required=bool(required), help_text=_clean_help(help_text), choices=clean_choices, rank=top + 10, is_active=True,
    )
    try:
        with db.begin_nested():  # the same key added twice at once (a double click)
            db.add(row)
            db.flush()
    except IntegrityError:
        raise CustomFieldError(f"A field with the key {clean_key} already exists; change the label or give a key.") from None
    _audit(db, actor, "create", clean_key, f"Added custom field {clean_label}", audit.diff({}, _snapshot(row)))
    invalidate(db)
    return row


def update(db: Session, key: str, label: str, categories: list[str] | None, required: bool,
           help_text: str, choices: str | list[str] | None, actor: str) -> bool:
    """Edit a field (never its key or type). False when nothing changed."""
    row = _get_row(db, key)
    before = _snapshot(row)
    row.label = _clean_label(db, label, exclude_key=key)
    row.categories = _clean_categories(db, categories)
    row.required = bool(required)
    row.help_text = _clean_help(help_text)
    if row.type == "choice":
        clean_choices = parse_choices(choices)
        if not clean_choices:
            raise CustomFieldError("A choice list needs at least one choice.")
        dropped = [choice for choice in (row.choices or []) if choice not in clean_choices]
        if dropped:
            _refuse_if_rules_use(db, row, dropped)
        row.choices = clean_choices
    changes = audit.diff(before, _snapshot(row))
    if not changes:
        return False
    db.flush()
    _audit(db, actor, "update", key, f"Edited custom field {row.label}", changes)
    invalidate(db)
    return True


def move(db: Session, key: str, direction: str, actor: str) -> bool:
    if direction not in {"up", "down"}:
        raise CustomFieldError("Direction must be up or down.")
    rows = db.query(CustomField).order_by(CustomField.rank, CustomField.key).all()
    index = next((i for i, r in enumerate(rows) if r.key == key), None)
    if index is None:
        raise CustomFieldError("No such field.")
    other = index - 1 if direction == "up" else index + 1
    if not 0 <= other < len(rows):
        return False
    for i, r in enumerate(rows):
        r.rank = (i + 1) * 10
    rows[index].rank, rows[other].rank = rows[other].rank, rows[index].rank
    db.flush()
    _audit(db, actor, "update", key, f"Moved custom field {rows[index].label} {direction}", None)
    invalidate(db)
    return True


def _refuse_if_rules_use(db: Session, row: CustomField, choices: list[str] | None = None) -> None:
    """3.6.0 (#481): refuse a change that would break a tag rule filtering on this field (or on these choices)."""
    from app.register.services import tags  # here, not at the top: tags imports this module

    rules = tags.rules_using(db, field=row.key, choices=choices)
    if not rules:
        return
    if choices is None:
        what = row.label
    else:
        used = [choice for choice in choices if tags.rules_using(db, field=row.key, choices=[choice])]
        what = f"The choice {used[0]}" if len(used) == 1 else "The choices " + ", ".join(used)
    raise CustomFieldError(tags.used_by_rules(what, rules))


def set_active(db: Session, key: str, active: bool, actor: str) -> bool:
    row = _get_row(db, key)
    if row.is_active == active:
        return False
    if not active:
        _refuse_if_rules_use(db, row)
    row.is_active = active
    db.flush()
    _audit(db, actor, "update", key, f"{'Activated' if active else 'Deactivated'} custom field {row.label}",
           {"is_active": [not active, active]})
    invalidate(db)
    return True


def delete(db: Session, key: str, actor: str) -> None:
    """Delete a field no asset holds a value for."""
    row = _get_row(db, key)
    used = usage_count(db, key)
    if used:
        raise CustomFieldError(f"{row.label} has a value on {used} asset{'s' if used != 1 else ''}. Deactivate it instead.")
    _refuse_if_rules_use(db, row)
    _audit(db, actor, "delete", key, f"Deleted custom field {row.label}", audit.diff(_snapshot(row), {}))
    db.delete(row)
    db.flush()
    invalidate(db)
