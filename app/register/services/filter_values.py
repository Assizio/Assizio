"""Values the filter builder offers, and who may filter on what (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design
calls 20 to 23 and 25).

Access: every value list is served by the list's own route at its own level (Viewer and above), and goes through
the person's 2.37.0 search access scope (services/search_scope.scope_for):
- people are offered (and owner parameters accepted) only when the scope allows the "person" kind; suppliers only
  when it allows "supplier" (SCOPE_KINDS);
- values read from assets (subtypes and departments in use) pass through SearchScope.restrict("asset", ...), that is
  SearchScope.asset_clause(), where access limited by tag (#82) adds its limit;
- permitted() drops the parameters of a field the scope refuses before any parse (lists), or refuses them with
  FilterRefused naming the parameter (API).
Today the register level allows every kind, so a Viewer is offered exactly what the 2.38.0 panel showed.

Lists are capped at MAX_OPTIONS values per field, sorted; values already chosen are always listed first and ticked,
and ``search`` (the builder's fbq) narrows the list on the server, so nothing is out of reach. Labels for chips come
from labels(), with the same sources. Every statement uses bound parameters (search text through like_pattern).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy.orm import Session
from starlette.datastructures import QueryParams

from app import constants
from app.ids import parse_id
from app.models import Asset, Supplier, User
from app.register.services import (
    asset_filters,
    categories as category_service,
    classification as classification_service,
)
from app.register.services import filter_ops
from app.register.services.search_scope import SearchScope

MAX_OPTIONS = 300
MAX_SEARCH = 100
LISTS = ("assets", "contracts", "requests")

# Proper names for the builder (2 Dec 2026). The list's tool marks keep sightings.TOOL_LABELS (#168).
TOOL_NAMES = {
    "defender": "Defender", "intune": "Intune", "tenable": "Tenable", "snow": "Snow License Manager",
    "vcenter": "vCenter", "configmgr": "Configuration Manager", "azure": "Azure",
}
SOURCE_LABELS = {"manual": "Added in the register", "import": "CSV import", **TOOL_NAMES,
                 "microsoft365": "Microsoft 365 directory"}  # 2.45.0

# Parameters whose values name records of a search kind: the scope must allow that kind (design call 21).
SCOPE_KINDS: dict[str, dict[str, str]] = {
    "assets": {"owner": "person", "not_owner": "person"},
    "contracts": {"owner": "person", "not_owner": "person", "supplier": "supplier", "not_supplier": "supplier"},
    "requests": {},
}
# Value sources that name records of a search kind.
SOURCE_KINDS = {"owner": "person", "supplier": "supplier"}


class FilterRefused(ValueError):
    """The API named a parameter this person may not filter on; the message names it and is safe to show."""


@dataclass(frozen=True)
class Option:
    value: str
    label: str
    checked: bool = False


@dataclass(frozen=True)
class OptionGroup:
    label: str                       # "" for a flat list
    options: tuple[Option, ...]


@dataclass(frozen=True)
class Values:
    groups: tuple[OptionGroup, ...]
    truncated: bool = False          # more matched than MAX_OPTIONS; the search reaches the rest
    search: str = ""

    @property
    def count(self) -> int:
        return sum(len(g.options) for g in self.groups)


def allows_source(source: str, scope: SearchScope) -> bool:
    kind = SOURCE_KINDS.get(source)
    return kind is None or scope.allows(kind)


class ScopedParams(QueryParams):
    """Retain the actor when the same parameters reach exports and selection."""
    scope: SearchScope


def permitted(list_name: str, params: object, scope: SearchScope, strict: bool = False) -> QueryParams:
    """``params`` without the parameters this scope may not filter on. ``strict`` (API) raises FilterRefused."""
    rules = SCOPE_KINDS[list_name]
    multi_items = getattr(params, "multi_items", None)
    if callable(multi_items):
        items: list[tuple[Any, Any]] = list(multi_items())
    elif isinstance(params, Mapping):
        items = [(k, v) for k, vs in params.items() for v in (vs if isinstance(vs, (list, tuple)) else [vs])]
    elif params is None:
        items = []
    else:
        items = [(k, v) for k, vs in dict(cast(Any, params)).items()
                 for v in (vs if isinstance(vs, (list, tuple)) else [vs])]
    kept = []
    for name, value in items:
        kind = rules.get(name)
        if kind is not None and not scope.allows(kind):
            if strict:
                raise FilterRefused(f"Not allowed: {name}")
            if list_name == "assets":
                kept.append(("expr", "unavailable"))
            continue
        kept.append((name, value))
    result = ScopedParams(kept)
    result.scope = scope
    return result


def clean_search(text: object) -> str:
    return " ".join(str(text or "").split())[:MAX_SEARCH]


def _matches(label: str, search: str) -> bool:
    return not search or search.casefold() in label.casefold()


def _flat(pairs: Iterable[tuple[str, str]], chosen: tuple[str, ...], search: str,
          missing_label=None) -> Values:
    """A fixed list of (value, label): chosen values first (ticked, even when the search would hide them)."""
    pairs = list(pairs)
    known = dict(pairs)
    first = [Option(v, known.get(v) or (missing_label(v) if missing_label else v), True) for v in chosen]
    rest = [Option(v, label) for v, label in pairs if v not in chosen and _matches(label, search)]
    return Values((OptionGroup("", tuple(first + rest)),), False, search)


def _people(db: Session, scope: SearchScope, chosen: tuple[str, ...], search: str, with_none: bool) -> Values:
    """Active people of the reader's own company (#1008)."""
    query = db.query(User.id, User.display_name).filter(User.is_active.is_(True), scope.company_clause(User.company_id))
    if search:
        query = query.filter(User.display_name.ilike(filter_ops.like_pattern(search), escape="\\"))
    rows = query.order_by(User.display_name, User.id).limit(MAX_OPTIONS + 1).all()
    truncated = len(rows) > MAX_OPTIONS
    pairs = [(str(uid), name) for uid, name in rows[:MAX_OPTIONS]]
    if with_none and _matches("No owner", search):
        pairs.insert(0, ("none", "No owner"))
    names = person_names(db, chosen, scope)
    first = [Option(v, "No owner" if v == "none" else names.get(str(parse_id(v)), "Unknown person"), True)
             for v in chosen]
    rest = [Option(v, label) for v, label in pairs if v not in chosen]
    return Values((OptionGroup("", tuple(first + rest)),), truncated, search)


def _suppliers(db: Session, chosen: tuple[str, ...], search: str) -> Values:
    query = db.query(Supplier.id, Supplier.name)
    if search:
        query = query.filter(Supplier.name.ilike(filter_ops.like_pattern(search), escape="\\"))
    rows = query.order_by(Supplier.name, Supplier.id).limit(MAX_OPTIONS + 1).all()
    names = supplier_names(db, chosen)
    first = [Option(v, names.get(str(parse_id(v)), "Unknown supplier"), True) for v in chosen]
    rest = [Option(str(sid), name) for sid, name in rows[:MAX_OPTIONS] if str(sid) not in chosen]
    return Values((OptionGroup("", tuple(first + rest)),), len(rows) > MAX_OPTIONS, search)


def _in_use(db: Session, scope: SearchScope, column, chosen: tuple[str, ...], search: str) -> Values:
    """Distinct values of a free-text asset column in use, on assets this scope may see."""
    query = scope.restrict("asset", db.query(column).filter(column.isnot(None), column != ""))
    if search:
        query = query.filter(column.ilike(filter_ops.like_pattern(search), escape="\\"))
    rows = query.distinct().order_by(column).limit(MAX_OPTIONS + 1).all()
    values = sorted({v for (v,) in rows[:MAX_OPTIONS] if v.strip()}, key=lambda v: (v.casefold(), v))
    first = [Option(v, v, True) for v in chosen]
    rest = [Option(v, v) for v in values if v not in chosen]
    return Values((OptionGroup("", tuple(first + rest)),), len(rows) > MAX_OPTIONS, search)


def _subtypes(db: Session, scope: SearchScope, chosen: tuple[str, ...], search: str,
              categories: tuple[str, ...]) -> Values:
    """Subtypes grouped by category (decision 4, design call 30): only the chosen categories' when any are
    chosen under "Category is", else every category's. Suggested subtypes plus those in use on assets the scope
    may see. Chosen subtypes outside the groups shown come first, ticked."""
    registry = category_service.registry(db)
    query = scope.restrict("asset", db.query(Asset.category, Asset.subtype)
                           .filter(Asset.subtype.isnot(None), Asset.subtype != ""))
    if categories:
        query = query.filter(Asset.category.in_(categories))
    if search:
        query = query.filter(Asset.subtype.ilike(filter_ops.like_pattern(search), escape="\\"))
    rows = query.distinct().order_by(Asset.category, Asset.subtype).limit(MAX_OPTIONS + 1).all()
    per: dict[str, set[str]] = {}
    for cat, sub in rows[:MAX_OPTIONS]:
        if sub.strip():
            per.setdefault(cat, set()).add(sub)
    shown_cats = [k for k in registry.entries if not categories or k in categories]
    for key in shown_cats:
        for sub in registry.entries[key].subtypes:
            if _matches(sub, search):
                per.setdefault(key, set()).add(sub)
    order = shown_cats + sorted(k for k in per if k not in registry.entries)
    groups: list[OptionGroup] = []
    shown: set[str] = set()
    for key in order:
        subs = sorted(per.get(key, ()), key=lambda v: (v.casefold(), v))
        if subs:
            groups.append(OptionGroup(registry.label(key), tuple(Option(v, v, v in chosen) for v in subs)))
            shown.update(subs)
    outside = [v for v in chosen if v not in shown]
    if outside:
        groups.insert(0, OptionGroup("Chosen", tuple(Option(v, v, True) for v in outside)))
    return Values(tuple(groups), len(rows) > MAX_OPTIONS, search)


def _ticked(values: Values, chosen: tuple[str, ...]) -> Values:
    return Values(tuple(OptionGroup(g.label, tuple(Option(o.value, o.label, o.value in chosen) for o in g.options))
                        for g in values.groups), values.truncated, values.search)


def static_pairs(db: Session, list_name: str, source: str, context: Mapping[str, Any]) -> list[tuple[str, str]] | None:
    """(value, label) for a fixed vocabulary, or None for a source read from records."""
    if list_name == "assets":
        if source == "category":
            return category_service.registry(db).filter_choices()
        if source == "classification":
            return classification_service.filter_choices(db)
        if source == "seen_by":
            return [(k, TOOL_NAMES[k]) for k in constants.CONNECTOR_KINDS]
        if source == "source":
            return [(k, SOURCE_LABELS.get(k, k)) for k in constants.SOURCES]
        if source == "stage":
            return list(constants.LIFECYCLE_STAGES.items())
        if source == "filter":
            return list(context.get("filter_options") or ())
        if source == "company":  # 2.47.0: every company, by name (a short list kept by admins)
            from app.platform.services.companies import all_companies

            return [(str(c.id), c.name) for c in all_companies(db)]
        if source.startswith(asset_filters.CUSTOM_PREFIX):
            f = next((f for f in context.get("custom_fields") or () if asset_filters.CUSTOM_PREFIX + f.key == source),
                     None)
            return asset_filters.custom_options(f) if f is not None else []
    if list_name == "contracts":
        if source == "kind":
            return list(constants.CONTRACT_KINDS.items())
        if source == "status":
            return list(constants.RENEWAL_STATUSES.items())
        if source == "due":
            return list(context.get("due_options") or ())
    if list_name == "requests":
        if source == "decision":
            return list(constants.REQUEST_DECISIONS.items())
        if source == "application_type":
            return list(constants.APPLICATION_TYPES.items())
    return None


def options(db: Session, list_name: str, source: str, scope: SearchScope, chosen: tuple[str, ...] = (),
            search: str = "", context: Mapping[str, Any] | None = None) -> Values:
    """The values one field offers this person, chosen ones first and ticked."""
    context = context or {}
    search = clean_search(search)
    if not allows_source(source, scope):
        return Values((), False, search)
    if list_name == "assets" and source == "owner":
        return _people(db, scope, chosen, search, with_none=True)
    if list_name == "contracts" and source == "owner":
        return _people(db, scope, chosen, search, with_none=False)
    if list_name == "contracts" and source == "supplier":
        return _suppliers(db, chosen, search)
    if list_name == "assets" and source == "department":
        return _in_use(db, scope, Asset.department, chosen, search)
    if list_name == "assets" and source == "subtype":
        return _subtypes(db, scope, chosen, search, tuple(context.get("categories") or ()))
    pairs = static_pairs(db, list_name, source, context)
    if pairs is None:
        return Values((), False, search)
    return _ticked(_flat(pairs, chosen, search), chosen)


def person_names(db: Session, values: Iterable[str], scope: SearchScope) -> dict[str, str]:
    """Display names for people's ids (deactivated people included), one statement. Someone of another company is left
    out, as an id nobody has is (#1008)."""
    ids = sorted({uid for v in values if (uid := parse_id(v)) is not None})
    if not ids:
        return {}
    return {str(uid): name for uid, name in db.query(User.id, User.display_name)
            .filter(User.id.in_(ids), scope.company_clause(User.company_id)).all()}


def supplier_names(db: Session, values: Iterable[str]) -> dict[str, str]:
    ids = sorted({sid for v in values if (sid := parse_id(v)) is not None})
    if not ids:
        return {}
    return {str(sid): name for sid, name in db.query(Supplier.id, Supplier.name).filter(Supplier.id.in_(ids)).all()}


def labels(db: Session, list_name: str, source: str, values: tuple[str, ...],
           context: Mapping[str, Any] | None = None, *, scope: SearchScope) -> dict[str, str]:
    """value -> words for the chips of one field (the same vocabularies as options())."""
    context = context or {}
    if source == "owner":
        names = person_names(db, values, scope)
        return {v: ("No owner" if v == "none" else names.get(str(parse_id(v)), "Unknown person")) for v in values}
    if source == "supplier":
        names = supplier_names(db, values)
        return {v: names.get(str(parse_id(v)), "Unknown supplier") for v in values}
    if list_name == "assets" and source == "category":
        registry = category_service.registry(db)
        return {v: registry.label(v) for v in values}
    pairs = static_pairs(db, list_name, source, context)
    known = dict(pairs or ())
    return {v: known.get(v, v) for v in values}
