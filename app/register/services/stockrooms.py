"""Stockrooms (3.13.0, #203 Stockroom and inventory management; docs/LIFECYCLE-SPEC.md "Stockrooms").

A stockroom is a location with ``Location.is_stockroom`` set. What it holds is counted, never typed in: the assets at the
location whose lifecycle stage is In stock. A ``StockLevel`` names the minimum to keep of one category (and, optionally,
one model; the model text matches without regard to case or surrounding spaces). A level whose count is below its minimum
is "Below minimum", on the Stock page and as the ``stock_below_minimum`` suggestion
(app/collaboration/services/lifecycle_checks.py).

Reads are two statements however many stockrooms there are: every level of a stockroom, and the In stock counts grouped
by location, category, model and company. Changing a level audits it; the caller commits.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import func, literal_column, select
from sqlalchemy.orm import Session

from app.models import Asset, Location, StockLevel
from app.platform.services import audit

STAGE = "in_stock"
MAX_MINIMUM = 100_000
MAX_MODEL = 200
ANY_MODEL = "Any model"


class StockError(ValueError):
    """A refused change to a stock level; the message is safe to show."""


@dataclass
class Row:
    """One line of a stockroom: a category (and model) with what is in stock and, when set, its minimum."""

    category: str
    model: str  # "" for any model
    on_hand: int
    level_id: int | None = None
    minimum: int | None = None

    @property
    def below(self) -> bool:
        return self.minimum is not None and self.on_hand < self.minimum

    @property
    def short_by(self) -> int:
        return max((self.minimum or 0) - self.on_hand, 0)


@dataclass
class Stockroom:
    location: Location
    rows: list[Row] = field(default_factory=list)
    in_stock: int = 0
    company_id: int | None = None  # the company with most assets here (where a suggestion is filed)

    @property
    def below(self) -> list[Row]:
        return [r for r in self.rows if r.below]


def _key(model: str | None) -> str:
    return (model or "").strip().lower()


def clean_model(raw: object) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) > MAX_MODEL:
        raise StockError(f"The model must be at most {MAX_MODEL} characters.")
    return text


def clean_minimum(raw: object) -> int:
    text = str(raw if raw is not None else "").strip()
    if not text.isascii() or not text.isdigit() or int(text) > MAX_MINIMUM:
        raise StockError(f"The minimum must be a whole number from 0 to {MAX_MINIMUM}.")
    return int(text)


# ------------------------------------------------------------------ reading
def overview(db: Session, location_ids=None, *, scope=None) -> list[Stockroom]:
    """Every stockroom (or the given ones) with its lines, by name. Counts In stock assets the session may see.
    Two statements: the levels, and the counts."""
    query = select(Location).where(Location.is_stockroom.is_(True)).order_by(Location.name, Location.id)
    if location_ids is not None:
        query = query.where(Location.id.in_(sorted(location_ids)))
    rooms = {loc.id: Stockroom(loc) for loc in db.execute(query).scalars()}
    if not rooms:
        return []
    levels = db.execute(select(StockLevel).where(StockLevel.location_id.in_(sorted(rooms)))
                        .order_by(StockLevel.category, StockLevel.model, StockLevel.id)).scalars().all()
    model_key = func.lower(func.trim(func.coalesce(Asset.model, literal_column("''"))))
    counts = db.execute(select(Asset.location_id, Asset.category, model_key, Asset.company_id, func.count(Asset.id))
                        .where(Asset.location_id.in_(sorted(rooms)), Asset.lifecycle_stage == STAGE,
                               scope.asset_clause() if scope else True)
                        .group_by(Asset.location_id, Asset.category, model_key, Asset.company_id)).all()
    by_category: dict[tuple[int, str], int] = defaultdict(int)
    by_model: dict[tuple[int, str, str], int] = defaultdict(int)
    by_company: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for location_id, category, model, company_id, n in counts:
        by_category[(location_id, category)] += n
        by_model[(location_id, category, model or "")] += n
        by_company[location_id][company_id] += n
        rooms[location_id].in_stock += n
    named: dict[int, set[str]] = defaultdict(set)  # categories with an any-model level
    for level in levels:
        room = rooms[level.location_id]
        model = level.model or ""
        on_hand = (by_model[(level.location_id, level.category, _key(model))] if model
                   else by_category[(level.location_id, level.category)])
        room.rows.append(Row(level.category, model, on_hand, level.id, level.minimum))
        if not model:
            named[level.location_id].add(level.category)
    for (location_id, category), n in sorted(by_category.items()):
        if category not in named[location_id]:
            rooms[location_id].rows.append(Row(category, "", n))
    for location_id, room in rooms.items():
        room.rows.sort(key=lambda r: (r.category, r.model.lower()))
        owners = by_company.get(location_id)
        if owners:
            room.company_id = sorted(owners.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    return list(rooms.values())


# ------------------------------------------------------------------ changing
def _snapshot(level: StockLevel) -> dict:
    return {"location_id": level.location_id, "category": level.category, "model": level.model,
            "minimum": level.minimum}


def _stockroom(db: Session, location_id: int) -> Location:
    location = db.get(Location, location_id)
    if location is None or not location.is_stockroom:
        raise StockError("Choose a stockroom from the list.")
    return location


def save_level(db: Session, actor: str, location_id: int, category: str, model: object, minimum: object) -> StockLevel:
    """Add the level, or change the minimum when this stockroom already has one for the category and model."""
    from app.register.services import categories

    location = _stockroom(db, location_id)
    category = (category or "").strip()
    if not categories.registry(db).is_active(category):
        raise StockError("Choose a category from the list.")
    model_text, number = clean_model(model), clean_minimum(minimum)
    existing = db.execute(select(StockLevel).where(
        StockLevel.location_id == location.id, StockLevel.category == category,
        func.lower(StockLevel.model) == model_text.lower())).scalars().first()
    if existing is None:
        level = StockLevel(location_id=location.id, category=category, model=model_text, minimum=number)
        db.add(level)
        db.flush()
        audit.record(db, actor, "create", "stock_level", level.id,
                     f"Set the minimum stock at {location.name}: {_describe(db, level)}",
                     changes=audit.diff({}, _snapshot(level)))
        return level
    before = _snapshot(existing)
    existing.minimum = number
    db.flush()
    changes = audit.diff(before, _snapshot(existing))
    if changes:
        audit.record(db, actor, "update", "stock_level", existing.id,
                     f"Changed the minimum stock at {location.name}: {_describe(db, existing)}", changes=changes)
    return existing


def set_minimum(db: Session, actor: str, level_id: int, minimum: object) -> StockLevel:
    level = db.get(StockLevel, level_id)
    if level is None:
        raise StockError("That stock level no longer exists.")
    return save_level(db, actor, level.location_id, level.category, level.model, minimum)


def remove_level(db: Session, actor: str, level_id: int) -> None:
    level = db.get(StockLevel, level_id)
    if level is None:
        raise StockError("That stock level no longer exists.")
    location = db.get(Location, level.location_id)
    audit.record(db, actor, "delete", "stock_level", level.id,
                 f"Removed the minimum stock at {location.name if location else level.location_id}: "
                 f"{_describe(db, level)}", changes=audit.diff(_snapshot(level), {}))
    db.delete(level)
    db.flush()


def _describe(db: Session, level: StockLevel) -> str:
    from app.register.services import categories

    label = categories.registry(db).label(level.category)
    return f"{label}{' ' + level.model if level.model else ''}, minimum {level.minimum}"


__all__ = ["ANY_MODEL", "Row", "StockError", "Stockroom", "clean_minimum", "clean_model", "overview", "remove_level",
           "save_level", "set_minimum"]
