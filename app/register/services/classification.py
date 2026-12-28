"""Classification levels: the admin-managed list behind Asset.classification (FINAL, 1.3.0).

Rules
- Names are 1 to 60 characters, unique regardless of capitals, with no control characters.
- rank orders the list, least sensitive first. New levels go to the end.
- Renaming a level rewrites Asset.classification on every asset that carries the old name,
  in the same transaction, with an audit entry per asset and one for the level.
- An inactive level stays on the assets that have it and is still accepted when such an
  asset is saved unchanged, but it is not offered for new choices.
- A level can be deleted only while no asset carries it. The last active level cannot be
  deactivated or deleted, so the asset form always has something to offer.

All functions flush and leave the commit to the caller. Errors raise ClassificationError
with a message for the admin.
"""

from __future__ import annotations

import re

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Asset, ClassificationLevel
from app.platform.services import audit

NAME_MAX = 60
DESCRIPTION_MAX = 500
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ClassificationError(ValueError):
    """A change to the classification list that cannot be made; the message is shown to the admin."""


# ------------------------------------------------------------------------------- reads
def all_levels(db: Session) -> list[ClassificationLevel]:
    """Every level, least sensitive first."""
    return db.query(ClassificationLevel).order_by(ClassificationLevel.rank, ClassificationLevel.id).all()


def active_levels(db: Session) -> list[ClassificationLevel]:
    """Active levels, least sensitive first: what forms offer."""
    return [level for level in all_levels(db) if level.is_active]


def active_names(db: Session) -> list[str]:
    return [level.name for level in active_levels(db)]


def all_names(db: Session) -> list[str]:
    return [level.name for level in all_levels(db)]


def rank_order(db: Session) -> dict[str, int]:
    """name -> position (0 = least sensitive) for sorting breakdowns; unknown names are absent."""
    return {name: i for i, name in enumerate(all_names(db))}


def choices(db: Session, current: str | None = None) -> list[tuple[str, str]]:
    """(value, label) pairs for a form: the active levels, plus `current` if it is set and not active.

    The extra entry keeps an asset's inactive or unknown level selectable so saving the
    asset without touching the field does not clear it.
    """
    out = [(name, name) for name in active_names(db)]
    if current and current not in {value for value, _ in out}:
        known = {level.name for level in all_levels(db)}
        suffix = "no longer offered" if current in known else "not in the list"
        out.append((current, f"{current} ({suffix})"))
    return out


def filter_choices(db: Session) -> list[tuple[str, str]]:
    """(value, label) for list filters: every level, inactive ones marked, in rank order."""
    return [(level.name, level.name if level.is_active else f"{level.name} (inactive)") for level in all_levels(db)]


def is_allowed(db: Session, name: str, current: str | None = None) -> bool:
    """True for an active level, or for the value the asset already has (unchanged)."""
    if not name:
        return True
    if current is not None and name == current:
        return True
    return name in active_names(db)


def problem(db: Session, name: str, current: str | None = None) -> str | None:
    """The validation message for a submitted classification, or None if it is acceptable."""
    if is_allowed(db, name, current):
        return None
    names = active_names(db)
    return "Classification must be one of: " + ", ".join(names) + ", or blank." if names else "Classification must be blank."


def usage_counts(db: Session) -> dict[str, int]:
    """name -> number of assets (any stage) that carry it."""
    rows = (
        db.query(Asset.classification, func.count(Asset.id))
        .filter(Asset.classification.is_not(None), Asset.classification != "")
        .group_by(Asset.classification)
        .all()
    )
    return {name: count for name, count in rows if name is not None}


# ------------------------------------------------------------------------------- writes
def _clean_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise ClassificationError("Name is required.")
    if len(name) > NAME_MAX:
        raise ClassificationError(f"Name must be at most {NAME_MAX} characters.")
    if _CONTROL_RE.search(name):
        raise ClassificationError("Name contains characters that are not allowed.")
    return name


def _clean_description(raw: str) -> str:
    text = (raw or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > DESCRIPTION_MAX:
        raise ClassificationError(f"Description must be at most {DESCRIPTION_MAX} characters.")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text):
        raise ClassificationError("Description contains characters that are not allowed.")
    return text


def _check_unique(db: Session, name: str, exclude_id: int | None = None) -> None:
    query = db.query(ClassificationLevel).filter(func.lower(ClassificationLevel.name) == name.lower())
    if exclude_id is not None:
        query = query.filter(ClassificationLevel.id != exclude_id)
    if query.first() is not None:
        raise ClassificationError(f"A level called {name!r} already exists.")


def get_level(db: Session, level_id: int) -> ClassificationLevel:
    level = db.get(ClassificationLevel, level_id)
    if level is None:
        raise ClassificationError("No such classification level.")
    return level


def _snapshot(level: ClassificationLevel) -> dict:
    return {"name": level.name, "rank": level.rank, "description": level.description, "is_active": level.is_active}


def add(db: Session, name: str, description: str, actor: str) -> ClassificationLevel:
    """A new active level at the end of the list."""
    clean = _clean_name(name)
    desc = _clean_description(description)
    _check_unique(db, clean)
    top = db.query(func.max(ClassificationLevel.rank)).scalar() or 0
    level = ClassificationLevel(name=clean, rank=top + 10, description=desc, is_active=True)
    db.add(level)
    db.flush()
    audit.record(db, actor, "create", "classification", level.id, f"Added classification level {clean}",
                 audit.diff({}, _snapshot(level)))
    return level


def update(db: Session, level_id: int, name: str, description: str, actor: str) -> int:
    """Rename and/or redescribe a level. Returns how many assets were relabelled."""
    level = get_level(db, level_id)
    clean = _clean_name(name)
    desc = _clean_description(description)
    if clean != level.name:
        _check_unique(db, clean, exclude_id=level.id)
    old_name = level.name
    before = _snapshot(level)
    moved = 0
    if clean != old_name:
        assets = db.query(Asset).filter(Asset.classification == old_name).order_by(Asset.id).all()
        for asset in assets:
            asset.classification = clean
            audit.record(db, actor, "update", "asset", asset.id,
                         f"Classification level renamed: {asset.asset_tag}",
                         {"classification": [old_name, clean]})
        moved = len(assets)
    level.name = clean
    level.description = desc
    changes = audit.diff(before, _snapshot(level))
    if changes:
        summary = f"Renamed classification level {old_name} to {clean}" if clean != old_name else f"Edited classification level {clean}"
        if moved:
            summary += f" ({moved} asset{'s' if moved != 1 else ''} relabelled)"
        audit.record(db, actor, "update", "classification", level.id, summary[:500], changes)
    db.flush()
    return moved


def move(db: Session, level_id: int, direction: str, actor: str) -> bool:
    """Swap a level with its neighbour ("up" = less sensitive, "down" = more). False at either end."""
    if direction not in {"up", "down"}:
        raise ClassificationError("Direction must be up or down.")
    levels = all_levels(db)
    index = next((i for i, lvl in enumerate(levels) if lvl.id == level_id), None)
    if index is None:
        raise ClassificationError("No such classification level.")
    other = index - 1 if direction == "up" else index + 1
    if not 0 <= other < len(levels):
        return False
    # Re-number first so equal or gapped ranks from older data cannot make the swap a no-op.
    for i, lvl in enumerate(levels):
        lvl.rank = (i + 1) * 10
    levels[index].rank, levels[other].rank = levels[other].rank, levels[index].rank
    audit.record(db, actor, "update", "classification", level_id,
                 f"Moved classification level {levels[index].name} {direction}",
                 {"order": [[lvl.name for lvl in levels], [lvl.name for lvl in sorted(levels, key=lambda x: x.rank)]]})
    db.flush()
    return True


def set_active(db: Session, level_id: int, active: bool, actor: str) -> bool:
    """Activate or deactivate a level. False when it was already in that state."""
    level = get_level(db, level_id)
    if level.is_active == active:
        return False
    if not active and len(active_levels(db)) <= 1:
        raise ClassificationError("At least one level must stay active.")
    level.is_active = active
    audit.record(db, actor, "update", "classification", level.id,
                 f"{'Activated' if active else 'Deactivated'} classification level {level.name}",
                 {"is_active": [not active, active]})
    db.flush()
    return True


def delete(db: Session, level_id: int, actor: str) -> None:
    """Delete a level that no asset carries."""
    level = get_level(db, level_id)
    used = db.query(func.count(Asset.id)).filter(Asset.classification == level.name).scalar() or 0
    if used:
        raise ClassificationError(
            f"{level.name} is on {used} asset{'s' if used != 1 else ''}. Reclassify them or deactivate the level instead."
        )
    if level.is_active and len(active_levels(db)) <= 1:
        raise ClassificationError("At least one level must stay active.")
    audit.record(db, actor, "delete", "classification", level.id, f"Deleted classification level {level.name}",
                 audit.diff(_snapshot(level), {}))
    db.delete(level)
    db.flush()
