"""Asset categories: the admin-editable table behind Asset.category (FINAL, 1.4.0).

Reading: `registry(db)` returns a snapshot with the same shapes the 1.3 constants had
(`categories` like constants.CATEGORIES, `hidden_fields`, `field_labels`, `detail_fields`),
cached on the session (`db.info`) and dropped on any write here or any rollback. A
request uses one session, so a page sees one consistent registry.

Rules
- Keys never change. Built-in categories cannot be deleted (connectors and the ISO 27002
  5.9 register depend on them) and keep their field rules (hidden fields, relabels and
  detail fields), so a connector-written field can never be hidden. Admins can relabel
  them, change their tag prefix and subtype suggestions, reorder and hide them.
- Custom categories choose their hidden fields from constants.OPTIONAL_ASSET_FIELDS and can
  be deleted while no asset uses them.
- A tag prefix is 2 to 6 characters (a capital letter, then capitals or digits), unique,
  and not already used in the tags of another category's assets. A change applies to new
  tags only; tag_counters is per prefix, so numbering carries on correctly.
- A hidden (inactive) category stays on its assets and can still be saved unchanged, but
  is not offered for new choices. At least one category stays active.
- constants.DEVICE_CATEGORIES stays code: connectors only create hardware and virtual assets.

Writes flush and raise CategoryError with a message for the admin; the caller commits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy import event, func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, Category, CustomField
from app.platform.services import audit
from app.platform.services.lock_ids import CATEGORY_CHANGE_LOCK_ID
from app.register.services import category_icons

CACHE_KEY = "category_registry"
LABEL_MAX = 100
SUBTYPE_MAX = 100
SUBTYPES_MAX_ITEMS = 50
PREFIX_RE = re.compile(r"[A-Z][A-Z0-9]{1,5}")
KEY_RE = re.compile(r"[a-z][a-z0-9_]{1,29}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class CategoryError(ValueError):
    """A change to the categories that cannot be made; the message is shown to the admin."""


@dataclass(frozen=True)
class CategoryInfo:
    """One category as plain data (safe to cache: no ORM object)."""

    key: str
    label: str
    tag_prefix: str
    subtypes: tuple[str, ...]
    hidden_fields: tuple[str, ...]
    field_labels: dict[str, str]
    detail_fields: tuple[tuple[str, str, str, dict[str, str] | None, str], ...]
    built_in: bool
    is_active: bool
    rank: int
    icon: str = category_icons.DEFAULT  # 2.40.0: a key from category_icons.ICONS, checked on read
    area: str | None = None  # #272: an admin's area for a custom category (services/areas.area_of reads it)


@dataclass(frozen=True)
class Registry:
    """Every category in rank order, with lookups shaped like the 1.3 constants."""

    entries: dict[str, CategoryInfo] = field(default_factory=dict)

    # ---- the 1.3 shapes
    @property
    def categories(self) -> dict[str, tuple[str, str, list[str]]]:
        """key -> (label, tag prefix, subtypes) for every category, like constants.CATEGORIES."""
        return {k: (c.label, c.tag_prefix, list(c.subtypes)) for k, c in self.entries.items()}

    @property
    def active_categories(self) -> dict[str, tuple[str, str, list[str]]]:
        return {k: (c.label, c.tag_prefix, list(c.subtypes)) for k, c in self.entries.items() if c.is_active}

    @property
    def hidden_fields(self) -> dict[str, tuple[str, ...]]:
        return {k: c.hidden_fields for k, c in self.entries.items()}

    @property
    def field_labels(self) -> dict[str, dict[str, str]]:
        return {k: dict(c.field_labels) for k, c in self.entries.items() if c.field_labels}

    @property
    def detail_fields(self) -> dict[str, list[tuple[str, str, str, dict[str, str] | None, str]]]:
        return {k: list(c.detail_fields) for k, c in self.entries.items()}

    # ---- lookups
    def is_known(self, key: str) -> bool:
        return key in self.entries

    def is_active(self, key: str) -> bool:
        return key in self.entries and self.entries[key].is_active

    def label(self, key: str) -> str:
        """The category's label; the key itself for an unknown key (never raises in a template)."""
        return self.entries[key].label if key in self.entries else (key or "")

    def prefix(self, key: str) -> str:
        if key not in self.entries:
            raise KeyError(key)
        return self.entries[key].tag_prefix

    def hidden(self, key: str) -> tuple[str, ...]:
        """Fields that do not apply to the category (empty for an unknown key)."""
        return self.entries[key].hidden_fields if key in self.entries else ()

    def field_label(self, key: str, field_name: str, default: str) -> str:
        if key not in self.entries:
            return default
        return self.entries[key].field_labels.get(field_name, default)

    def icon(self, key: str) -> str:
        """The category's icon key (2.40.0); the default for an unknown category."""
        return self.entries[key].icon if key in self.entries else category_icons.DEFAULT

    def details(self, key: str) -> list[tuple[str, str, str, dict[str, str] | None, str]]:
        return list(self.entries[key].detail_fields) if key in self.entries else []

    def choices(self, current: str | None = None) -> list[tuple[str, str]]:
        """(key, label) for a form: active categories, plus `current` if it is hidden or unknown."""
        out = [(k, c.label) for k, c in self.entries.items() if c.is_active]
        if current and current not in {k for k, _ in out}:
            suffix = "hidden" if current in self.entries else "unknown"
            out.append((current, f"{self.label(current)} ({suffix})"))
        return out

    def filter_choices(self) -> list[tuple[str, str]]:
        """(key, label) for list filters: every category, hidden ones marked."""
        return [(k, c.label if c.is_active else f"{c.label} (hidden)") for k, c in self.entries.items()]


def _with_disposal_details(hidden: tuple[str, ...]) -> tuple[str, ...]:
    """3.13.0 (#204): a category that hides the disposal method also hides the disposal details that go with it, so a
    category stored before 3.13.0 needs no change."""
    if "disposal_method" not in hidden:
        return hidden
    missing = tuple(f for f in constants.DISPOSAL_DETAIL_FIELDS if f not in hidden)
    if not missing:
        return hidden
    at = max(hidden.index(f) for f in ("disposal_method", "disposal_evidence") if f in hidden) + 1  # keep seed order
    return hidden[:at] + missing + hidden[at:]


def _info(row: Category) -> CategoryInfo:
    details = []
    for item in row.detail_fields or []:
        key, label, kind, options, help_text = (list(item) + [None, None, None, None, ""])[:5]
        details.append((str(key), str(label), str(kind), dict(options) if isinstance(options, dict) else None, str(help_text or "")))
    labels = row.field_labels if isinstance(row.field_labels, dict) else {}
    return CategoryInfo(
        key=row.key,
        label=row.label,
        tag_prefix=row.tag_prefix,
        subtypes=tuple(str(s) for s in (row.subtypes or [])),
        hidden_fields=_with_disposal_details(
            tuple(f for f in (row.hidden_fields or []) if f in constants.OPTIONAL_ASSET_FIELDS)),
        field_labels={str(k): str(v) for k, v in labels.items()},
        detail_fields=tuple(details),
        built_in=bool(row.built_in),
        is_active=bool(row.is_active),
        rank=row.rank,
        icon=category_icons.stored(row.icon),
        area=row.area,
    )


def registry(db: Session) -> Registry:
    """The categories for this session, loaded once and cached until a write or rollback."""
    cached = db.info.get(CACHE_KEY)
    if isinstance(cached, Registry):
        return cached
    rows = db.query(Category).order_by(Category.rank, Category.key).all()
    reg = Registry({row.key: _info(row) for row in rows})
    db.info[CACHE_KEY] = reg
    return reg


def invalidate(db: Session) -> None:
    db.info.pop(CACHE_KEY, None)


@event.listens_for(Session, "after_rollback")
def _drop_cache_on_rollback(session: Session) -> None:
    """A rolled-back write must not leave its registry behind."""
    session.info.pop(CACHE_KEY, None)


# ------------------------------------------------------------------------------- helpers
def _get(db: Session, key: str) -> Category:
    row = db.get(Category, key)
    if row is None:
        raise CategoryError("No such category.")
    return row


def _snapshot(row: Category) -> dict:
    return {
        "label": row.label, "tag_prefix": row.tag_prefix, "subtypes": list(row.subtypes or []),
        "hidden_fields": list(row.hidden_fields or []), "is_active": row.is_active, "rank": row.rank,
        "icon": row.icon,
    }


def _clean_label(db: Session, raw: str, exclude_key: str | None = None) -> str:
    label = (raw or "").strip()
    if not label:
        raise CategoryError("Label is required.")
    if len(label) > LABEL_MAX:
        raise CategoryError(f"Label must be at most {LABEL_MAX} characters.")
    if _CONTROL_RE.search(label):
        raise CategoryError("Label contains characters that are not allowed.")
    query = db.query(Category).filter(func.lower(Category.label) == label.lower())
    if exclude_key is not None:
        query = query.filter(Category.key != exclude_key)
    if query.first() is not None:
        raise CategoryError(f"A category called {label!r} already exists.")
    return label


def _clean_prefix(db: Session, raw: str, key: str | None) -> str:
    prefix = (raw or "").strip().upper()
    if not PREFIX_RE.fullmatch(prefix):
        raise CategoryError("Tag prefix must be 2 to 6 characters: a capital letter, then capitals or digits (for example HW or LAB2).")
    clash = db.query(Category).filter(Category.tag_prefix == prefix)
    if key is not None:
        clash = clash.filter(Category.key != key)
    if clash.first() is not None:
        raise CategoryError(f"The tag prefix {prefix} is already used by another category.")
    pattern = f"{prefix}-%"
    others = db.query(func.count(Asset.id)).filter(Asset.asset_tag.like(pattern))
    if key is not None:
        others = others.filter(Asset.category != key)
    if others.scalar():
        raise CategoryError(f"Assets in another category already have {prefix}- tags; choose a different prefix.")
    return prefix


def parse_subtypes(raw: str | list[str] | None) -> list[str]:
    """Subtype suggestions from one-per-line text (or a list): trimmed, blanks and repeats dropped."""
    items = raw if isinstance(raw, list) else (raw or "").replace("\r", "\n").split("\n")
    out: list[str] = []
    for item in items:
        value = str(item).strip()
        if not value or value.lower() in {s.lower() for s in out}:
            continue
        if len(value) > SUBTYPE_MAX:
            raise CategoryError(f"Each subtype must be at most {SUBTYPE_MAX} characters.")
        if _CONTROL_RE.search(value):
            raise CategoryError("A subtype contains characters that are not allowed.")
        out.append(value)
    if len(out) > SUBTYPES_MAX_ITEMS:
        raise CategoryError(f"At most {SUBTYPES_MAX_ITEMS} subtypes.")
    return out


def _clean_icon(raw: str | None) -> str:
    """2.40.0: the submitted icon, a key from category_icons.ICONS (blank means the tag icon)."""
    try:
        return category_icons.clean_icon(raw)
    except category_icons.IconError as exc:
        raise CategoryError(str(exc)) from None


def _clean_hidden(raw: list[str] | None) -> list[str]:
    chosen = list(dict.fromkeys(raw or []))
    unknown = [f for f in chosen if f not in constants.OPTIONAL_ASSET_FIELDS]
    if unknown:
        raise CategoryError("Unknown field: " + ", ".join(unknown[:3]) + ".")
    return [f for f in constants.OPTIONAL_ASSET_FIELDS if f in chosen]


def slug_for(label: str) -> str:
    """A key from a label: lower case, a-z, 0-9 and underscores, at most 30 characters."""
    slug = re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = "custom_" + slug
    return slug[:30].rstrip("_")


def _audit(db: Session, actor: str, action: str, key: str, summary: str, changes: dict | None) -> None:
    audit.record(db, actor, action, "category", None, f"{summary} ({key})"[:500], changes)


# ------------------------------------------------------------------------------- writes
def add(db: Session, label: str, tag_prefix: str, subtypes: str | list[str] | None,
        hidden_fields: list[str] | None, actor: str, key: str | None = None, icon: str | None = None) -> Category:
    """A new active custom category at the end of the list."""
    clean_label = _clean_label(db, label)
    clean_key = (key or slug_for(clean_label)).strip()
    if not KEY_RE.fullmatch(clean_key):
        raise CategoryError("Key must be 2 to 30 characters: a lower-case letter, then lower-case letters, digits or underscores.")
    if db.get(Category, clean_key) is not None:
        raise CategoryError(f"A category with the key {clean_key} already exists; change the label or give a key.")
    prefix = _clean_prefix(db, tag_prefix, None)
    subs = parse_subtypes(subtypes)
    hidden = _clean_hidden(hidden_fields)
    clean_icon = _clean_icon(icon)
    top = db.query(func.max(Category.rank)).scalar() or 0
    row = Category(key=clean_key, label=clean_label, tag_prefix=prefix, subtypes=subs, hidden_fields=hidden,
                   field_labels={}, detail_fields=[], built_in=False, is_active=True, rank=top + 10,
                   icon=clean_icon)
    try:
        with db.begin_nested():  # the same key added twice at once (a double click)
            db.add(row)
            db.flush()
    except IntegrityError:
        raise CategoryError(f"A category with the key {clean_key} already exists; change the label or give a key.") from None
    _audit(db, actor, "create", clean_key, f"Added category {clean_label}", audit.diff({}, _snapshot(row)))
    invalidate(db)
    return row


def update(db: Session, key: str, label: str, tag_prefix: str, subtypes: str | list[str] | None,
           actor: str, hidden_fields: list[str] | None = None, icon: str | None = None,
           extra_changes: dict | None = None) -> bool:
    """Edit a category. hidden_fields is only accepted for custom categories. False when nothing changed.
    icon (2.40.0) None leaves the icon as it is; any other value must be a key from category_icons.ICONS.
    extra_changes (3.13.0, #541): changes the caller made to the row itself (its area), written into the same audit
    entry, because an audit entry can no longer be edited once written."""
    row = _get(db, key)
    before = _snapshot(row)
    clean_label = _clean_label(db, label, exclude_key=key)
    prefix = row.tag_prefix if (tag_prefix or "").strip().upper() == row.tag_prefix else _clean_prefix(db, tag_prefix, key)
    subs = parse_subtypes(subtypes)
    clean_icon = None if icon is None else _clean_icon(icon)
    if hidden_fields is not None:
        hidden = _clean_hidden(hidden_fields)
        if row.built_in and tuple(hidden) != _with_disposal_details(tuple(row.hidden_fields or [])):
            raise CategoryError("Built-in categories keep their field rules, so connectors and the register keep working.")
        row.hidden_fields = hidden
    row.label = clean_label
    row.tag_prefix = prefix
    row.subtypes = subs
    if clean_icon is not None:
        row.icon = clean_icon
    changes = {**audit.diff(before, _snapshot(row)), **(extra_changes or {})}
    if not changes:
        return False
    db.flush()
    _audit(db, actor, "update", key, f"Edited category {clean_label}", changes)
    invalidate(db)
    return True


def move(db: Session, key: str, direction: str, actor: str) -> bool:
    """Swap a category with its neighbour in the list. False at either end."""
    if direction not in {"up", "down"}:
        raise CategoryError("Direction must be up or down.")
    rows = db.query(Category).order_by(Category.rank, Category.key).all()
    index = next((i for i, r in enumerate(rows) if r.key == key), None)
    if index is None:
        raise CategoryError("No such category.")
    other = index - 1 if direction == "up" else index + 1
    if not 0 <= other < len(rows):
        return False
    for i, r in enumerate(rows):
        r.rank = (i + 1) * 10
    rows[index].rank, rows[other].rank = rows[other].rank, rows[index].rank
    db.flush()
    _audit(db, actor, "update", key, f"Moved category {rows[index].label} {direction}", None)
    invalidate(db)
    return True


def _lock(db: Session) -> None:
    """#139: one hide or delete at a time, until the caller commits, so the checks below cannot both pass for two
    admins acting at once (each would see the other's category still available, or no asset moved in yet)."""
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": CATEGORY_CHANGE_LOCK_ID})


def set_active(db: Session, key: str, active: bool, actor: str) -> bool:
    """Show or hide a category. False when it was already in that state."""
    if not active:
        _lock(db)
    row = _get(db, key)
    if row.is_active == active:
        return False
    if not active and db.query(func.count(Category.key)).filter(Category.is_active.is_(True)).scalar() <= 1:
        raise CategoryError("At least one category must stay available.")
    row.is_active = active
    db.flush()
    _audit(db, actor, "update", key, f"{'Restored' if active else 'Hid'} category {row.label}", {"is_active": [not active, active]})
    invalidate(db)
    return True


def delete(db: Session, key: str, actor: str) -> None:
    """Delete a custom category that no asset uses."""
    _lock(db)
    row = _get(db, key)
    if row.built_in:
        raise CategoryError("Built-in categories cannot be deleted. Hide it instead.")
    used = db.query(func.count(Asset.id)).filter(Asset.category == key).scalar() or 0
    if used:
        raise CategoryError(f"{row.label} is used by {used} asset{'s' if used != 1 else ''}. Move them to another category or hide it instead.")
    if row.is_active and db.query(func.count(Category.key)).filter(Category.is_active.is_(True)).scalar() <= 1:
        raise CategoryError("At least one category must stay available.")
    # A custom field limited to this category would otherwise keep a key no form can show, and saving the
    # field again would widen it to every category (2.23.1).
    fields = sorted(f.label for f in db.query(CustomField).all() if key in (f.categories or []))
    if fields:
        raise CategoryError(f"{row.label} is used by the custom field{'s' if len(fields) != 1 else ''} "
                            f"{', '.join(fields)}. Remove it from them under Admin, Custom fields first.")
    # 3.6.0 (#481): a tag rule filtering on this category would break and lose its tags.
    from app.register.services import tags  # here, not at the top: tags imports this module

    rules = tags.rules_using(db, category=key)
    if rules:
        raise CategoryError(tags.used_by_rules(row.label, rules))
    _audit(db, actor, "delete", key, f"Deleted category {row.label}", audit.diff(_snapshot(row), {}))
    db.delete(row)
    db.flush()
    invalidate(db)


def usage_counts(db: Session) -> dict[str, int]:
    """key -> number of assets (any stage) in the category."""
    return dict(db.query(Asset.category, func.count(Asset.id)).group_by(Asset.category).all())
