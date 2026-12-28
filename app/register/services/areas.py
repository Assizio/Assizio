"""Asset areas (2.51.0, issue #272; docs/PEOPLE-AREAS-SPEC.md design calls 10 to 13): fixed views of All assets.

An area is a set of categories. Its page is All assets with the category filter set to those categories (the route
redirects there), so it runs the same query, filter rules, access clause, tag limit and company filter as All assets
and can never show a person anything All assets would not show them with the same filter (call 10). A custom category
sits in the area an admin chose for it, Other by default (call 12). An area with nothing the reader may see is left
out of the sidebar, worked out from one grouped count (call 11).
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import urlencode

from sqlalchemy.orm import Session

# key -> (label, built-in categories), in sidebar order. Categories that do not exist in a register are skipped.
AREAS: dict[str, tuple[str, tuple[str, ...]]] = {
    "hardware": ("Hardware", ("hardware", "virtual")),
    "software": ("Software", ("software",)),
    "cloud": ("Cloud applications", ("cloud_service", "enterprise_app")),
    "identities": ("Identities", ("service_account", "ai_agent", "certificate", "mailbox")),
    "data": ("Data", ("information", "sharepoint_site", "record")),
    "other": ("Other", ("facility", "personnel", "intangible", "supplier")),
}
DEFAULT_AREA = "other"
BUILT_IN_AREA = {category: key for key, (_label, categories) in AREAS.items() for category in categories}


def area_of(category_key: str, chosen: str | None = None) -> str:
    """The area of a category: the admin's choice when it is a known area, else the built-in one, else Other."""
    if chosen in AREAS:
        return chosen
    return BUILT_IN_AREA.get(category_key, DEFAULT_AREA)


def category_areas(db: Session) -> dict[str, str]:
    """Every active category's key -> its area."""
    from app.models import Category

    rows = db.query(Category.key, Category.area).filter(Category.is_active.is_(True)).all()
    return {key: area_of(key, area) for key, area in rows}


def categories_in(db: Session, area: str) -> list[str]:
    """The active categories in ``area``, in the register's category order."""
    from app.models import Category

    if area not in AREAS:
        return []
    mapping = category_areas(db)
    keys = [k for (k,) in db.query(Category.key).filter(Category.is_active.is_(True))
            .order_by(Category.rank, Category.key).all()]
    return [k for k in keys if mapping.get(k) == area]


def list_url(categories: Iterable[str], area: str) -> str:
    """The All assets address that is the area's page."""
    pairs = [("category", c) for c in categories] + [("area", area)]
    return "/assets?" + urlencode(pairs)


def areas_holding(categories_present: Iterable[str], db: Session) -> list[str]:
    """The areas (in sidebar order) holding any of ``categories_present``, read through the session's cached category
    registry, so it costs no statement of its own."""
    from app.register.services import categories as category_service

    entries = category_service.registry(db).entries
    present = {area_of(c, entries[c].area) if c in entries else DEFAULT_AREA for c in categories_present if c}
    return [key for key in AREAS if key in present]


def visible_areas(db: Session) -> list[str]:
    """The areas holding at least one asset the reader may see, in sidebar order: the categories present in the same
    base query as All assets (the access hook adds the reader's tag limit to it, as it does to the list). The sidebar
    reads the same categories inside the navigation counts statement instead (services/nav.counts)."""
    from app.models import Asset
    from app.register.services import asset_filters
    from app.models import today_utc

    base = asset_filters.apply(db.query(Asset), asset_filters.parse(db, {}), db, today_utc())
    rows: Sequence[Any] = base.with_entities(Asset.category).distinct().all()
    present: list[str] = [c for (c,) in rows]
    return areas_holding(present, db)
