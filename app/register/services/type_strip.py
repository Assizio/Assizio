"""The type strip above the asset list (2.40.0, FINAL; docs/SIDE-PANELS-SPEC.md, design calls 19 to 21).

- Counts come from the filter the list applied (asset_filters, after filter_values.permitted for the person's scope)
  with Category is and Category is not removed, through SearchScope.restrict("asset", ...): a count never includes an
  asset the person could not open, and access limited by tag (#82) narrows it here with no change.
- One statement: SELECT category, count(*) ... GROUP BY category. All is the sum.
- Items: All, then every category with at least one counted asset in the categories' own order, plus the category
  picked when it has none.
- Each link keeps every current parameter (search, other filters, sort, order, the alert hand-back) except category,
  not_category and page, then adds category=<key>; All drops both Category parameters.
- Current: All when neither Category parameter is set; a category when Category is exactly that key and Category is
  not is empty; otherwise nothing.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Query, Session

from app.models import Asset
from app.register.services import asset_filters, category_icons, list_view
from app.register.services.categories import Registry
from app.register.services.search_scope import SearchScope

PATH = "/assets"
DROPPED = ("category", "not_category", "page")


@dataclass(frozen=True)
class StripItem:
    key: str          # "" for All
    label: str
    count: int
    href: str
    current: bool
    icon: str         # sprite symbol id ("" for All)


def counts(db: Session, flt: asset_filters.AssetFilter, scope: SearchScope, today: date | None = None) -> dict[str, int]:
    """category key -> assets the person may open that match every current filter except Category."""
    rest = dataclasses.replace(flt, category=(), not_category=())
    query: Query[Any] = db.query(Asset.category, func.count(Asset.id))
    query = asset_filters.apply(query, rest, db, today)
    query = scope.restrict("asset", query)
    return {key: int(n) for key, n in query.group_by(Asset.category).all()}


def build(db: Session, flt: asset_filters.AssetFilter, scope: SearchScope, registry: Registry,
          keep_pairs: list[tuple[str, str]], today: date | None = None) -> list[StripItem]:
    """The strip's items. ``keep_pairs`` are the list's other query pairs to keep (sort, order, alert hand-back)."""
    per_category = counts(db, flt, scope, today)
    rest = dataclasses.replace(flt, category=(), not_category=())
    base = [(k, v) for k, v in rest.query_pairs() + list(keep_pairs) if k not in DROPPED]
    picked = flt.category[0] if len(flt.category) == 1 and not flt.not_category else None
    items = [StripItem("", "All", sum(per_category.values()), list_view.list_url(PATH, base),
                       not flt.category and not flt.not_category, "")]
    keys = [key for key in registry.entries if per_category.get(key) or key == picked]
    keys += [key for key in per_category if key not in registry.entries and per_category[key]]  # never expected
    for key in keys:
        items.append(StripItem(key, registry.label(key), per_category.get(key, 0),
                               list_view.list_url(PATH, base + [("category", key)]), key == picked,
                               category_icons.symbol(registry.icon(key))))
    return items
