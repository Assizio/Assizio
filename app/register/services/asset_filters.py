"""Shared asset filters (2.15.0; several values per filter from 2.33.0; operators from 2.39.0, FINAL): one set of
filter rules for the asset list, the CSV export, the API, saved filters, email alert lists and coverage gap alerts.

Before 2.15.0 each surface built its own query, and they had drifted. Now they all call parse() and apply(), so a
link that filters the list filters the download, the API and anything stored the same way.
docs/SHARED-FILTERS-SPEC.md, docs/MULTI-VALUE-FILTERS-SPEC.md and docs/FILTER-BUILDER-SPEC.md hold the decisions.

Parameters (every one from 2.14.0 still works; each but q may be repeated from 2.33.0):
  q                 text in tag, name, serial, host name, manufacturer or model (% and _ match literally); one value
  category, stage   known category keys, lifecycle stage keys
  subtype           the stored text, matched exactly (2.33.0)
  owner             people's ids, or "none" (no person and no team)
  classification    the stored text, matched exactly (levels can be inactive or renamed)
  source            constants.SOURCES values
  department        the stored text, matched exactly
  filter            named filters (services/assets.filter_clause: no_owner, warranty_due, stale, ...)
  cf_<key>          a filterable custom field (choice, yes/no/unknown, tick box) and its values
  seen_by, not_seen_by  connector kinds (services/sightings decides "seen")
From 2.39.0 (the filter builder; FILTER-BUILDER-SPEC.md design calls 7 to 19):
  seen_by_any       connector kinds, any one of which sees the asset ("Seen by is")
  not_<name>        "is not" for category, subtype, stage, owner, classification, source, department, filter and
                    each cf_<key> (not_cf_<key>): the exact complement of the "is" filter, empty values included
  <field>_contains  name, hostname, serial_number, manufacturer, model, os_name: part of the field, ignoring case
  <field>_before, <field>_after, <field>_within   warranty_end, support_end, end_of_life, next_review,
                    purchase_date: earlier than a day, later than a day, within the last N days (services/filter_ops)

How they combine (1 Dec 2026): several values of one filter widen the list (any of them); different
filters narrow it (all of them). The exception is seen_by and not_seen_by, repeatable before 2.33.0, which keep
their meaning so old links and saved filters show the same assets: every tool under seen_by sees the asset and
no tool under not_seen_by does.

Scoped lists and exports pause on an invalid predicate. Unscoped legacy parsing retains its original behaviour.
The API parses with strict=True and answers 400 naming the parameter; strict parsing also refuses more than
MAX_VALUES different values of one parameter (lenient parsing keeps the first MAX_VALUES). Every id goes through
ids.parse_id. Every clause uses bound parameters; nothing from the request reaches SQL text. query_pairs() gives
one canonical order: the 2.38.0 parameters in their 2.38.0 order, then the 2.39.0 ones, so a filter stored before
2.39.0 is stored the same way after it.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any

from sqlalchemy import and_, or_, false
from sqlalchemy.orm import Query, Session

from app import constants
from app.ids import parse_id
from app.models import Asset, today_utc
from app.register.services import assets as asset_service
from app.register.services import categories as category_service
from app.register.services import custom_fields, filter_ops, list_filters
from app.connectors.services import sightings

CUSTOM_PREFIX = "cf_"
# 2.47.0: "company" (company ids) last, so every earlier canonical order is unchanged (docs/TENANTS-ROLES-SPEC.md 6).
SIMPLE_PARAMS = ("q", "category", "subtype", "stage", "owner", "classification", "source", "department", "filter",
                 "company")
MULTI_PARAMS = SIMPLE_PARAMS[1:]
TOOL_PARAMS = (sightings.SEEN_PARAM, sightings.NOT_SEEN_PARAM)
MAX_VALUES = 50          # different values of one parameter
MAX_TEXT_CHOICES = 300   # values in use offered for subtype and department on the list page

# 2.39.0: the builder's operators (docs/FILTER-BUILDER-SPEC.md).
NOT_PREFIX = "not_"
NOT_PARAMS = tuple(NOT_PREFIX + name for name in MULTI_PARAMS)   # not_category ... not_filter
NOT_CUSTOM_PREFIX = NOT_PREFIX + CUSTOM_PREFIX                   # not_cf_<key>
# Text fields with "contains": query parameter stem -> Asset column (a fixed table; never from the request).
TEXT_FIELDS: dict[str, object] = {
    "name": Asset.name, "hostname": Asset.hostname, "serial_number": Asset.serial_number,
    "manufacturer": Asset.manufacturer, "model": Asset.model, "os_name": Asset.os_name,
}
CONTAINS_PARAMS = tuple(f"{stem}_contains" for stem in TEXT_FIELDS)
# Date fields with before, after and within the last N days.
DATE_FIELDS: dict[str, object] = {
    "warranty_end": Asset.warranty_end, "support_end": Asset.support_end, "end_of_life": Asset.end_of_life,
    "next_review": Asset.next_review, "purchase_date": Asset.purchase_date,
}
DATE_PARAMS = filter_ops.date_param_names(DATE_FIELDS)
NEW_PARAMS = (sightings.SEEN_ANY_PARAM, sightings.EXPECTED_PARAM, *NOT_PARAMS, *CONTAINS_PARAMS, *DATE_PARAMS)
# Parameters the API takes besides the filter (anything else is refused there, design call 17).
API_PAGING_PARAMS = ("page", "limit", "cursor")

# The AssetFilter attribute behind each repeatable parameter ("filter" is held as ``named``).
_ATTR = {"category": "category", "subtype": "subtype", "stage": "stage", "owner": "owner",
         "classification": "classification", "source": "source", "department": "department", "filter": "named",
         "company": "company"}


class FilterError(ValueError):
    """A strict parse refused a parameter; the message names it and is safe to show."""


def is_filter_param(name: str) -> bool:
    """True for every parameter the shared filter reads (what saved filters and alert lists may store)."""
    return (name in SIMPLE_PARAMS or name in TOOL_PARAMS or name == "expr" or name.startswith(CUSTOM_PREFIX)
            or name in NEW_PARAMS or name.startswith(NOT_CUSTOM_PREFIX))


def unknown_params(
    params: object,
    extra: tuple[str, ...] = API_PAGING_PARAMS + ("comparison_at", "saved_query_id", "coverage_policy_id", "policy_bucket"),
) -> list[str]:
    """Parameter names the shared filter does not read and ``extra`` does not allow, in the order given (API)."""
    return [name for name in filter_ops.keys(params) if not is_filter_param(name) and name not in extra]


@dataclass(frozen=True)
class AssetFilter:
    q: str = ""
    category: tuple[str, ...] = ()
    subtype: tuple[str, ...] = ()
    stage: tuple[str, ...] = ()
    owner: tuple[str, ...] = ()            # "none" and/or people's ids as text
    classification: tuple[str, ...] = ()
    source: tuple[str, ...] = ()
    department: tuple[str, ...] = ()
    named: tuple[str, ...] = ()            # the "filter" parameter
    company: tuple[str, ...] = ()          # 2.47.0: company ids as text
    custom: tuple[tuple[custom_fields.FieldInfo, tuple[str, ...]], ...] = ()
    tools: sightings.ToolFilter = field(default_factory=sightings.ToolFilter)
    # 2.39.0
    not_category: tuple[str, ...] = ()
    not_subtype: tuple[str, ...] = ()
    not_stage: tuple[str, ...] = ()
    not_owner: tuple[str, ...] = ()
    not_classification: tuple[str, ...] = ()
    not_source: tuple[str, ...] = ()
    not_department: tuple[str, ...] = ()
    not_named: tuple[str, ...] = ()        # the "not_filter" parameter
    not_company: tuple[str, ...] = ()
    not_custom: tuple[tuple[custom_fields.FieldInfo, tuple[str, ...]], ...] = ()
    contains: tuple[tuple[str, tuple[str, ...]], ...] = ()       # (stem, values) in TEXT_FIELDS order
    dates: tuple[tuple[str, filter_ops.DateRange], ...] = ()      # (stem, range) in DATE_FIELDS order

    expr: str = ""
    problem: str = ""
    scope: Any = field(default=None, compare=False, repr=False)
    condition: Any = field(default=None, compare=False, repr=False)

    def selected(self, name: str) -> tuple[str, ...]:
        """The chosen values of a repeatable parameter by its query-string name (not_<name> too)."""
        if name.startswith(NOT_PREFIX) and name[len(NOT_PREFIX):] in _ATTR:
            return getattr(self, NOT_PREFIX + _ATTR[name[len(NOT_PREFIX):]])
        return getattr(self, _ATTR[name])

    def params(self) -> dict[str, object]:
        """Every simple parameter by its query-string name: q as text, the rest as tuples, for templates."""
        return {"q": self.q, **{name: self.selected(name) for name in MULTI_PARAMS}}

    def custom_params(self) -> dict[str, tuple[str, ...]]:
        return {CUSTOM_PREFIX + f.key: values for f, values in self.custom}

    def query_pairs(self) -> list[tuple[str, str]]:
        """Every chosen filter as query-string pairs in canonical order, for links and for storing."""
        pairs = [("q", self.q)] if self.q else []
        for name in MULTI_PARAMS:
            pairs += [(name, value) for value in self.selected(name)]
        for name, values in self.custom_params().items():
            pairs += [(name, value) for value in values]
        pairs += self.tools.query_pairs()   # seen_by, not_seen_by, then seen_by_any (2.39.0)
        for name in NOT_PARAMS:
            pairs += [(name, value) for value in self.selected(name)]
        for f, values in self.not_custom:
            pairs += [(NOT_CUSTOM_PREFIX + f.key, value) for value in values]
        for stem, values in self.contains:
            pairs += [(f"{stem}_contains", value) for value in values]
        for stem, rng in self.dates:
            pairs += rng.pairs(stem)
        if self.expr or self.problem:
            pairs.append(("expr", self.expr or "unavailable"))
        return pairs

    def __bool__(self) -> bool:
        return bool(self.query_pairs())


def _raw(params: object, name: str) -> list:
    return filter_ops.raw(params, name)


def _values(params: object, name: str) -> list[str]:
    """Every non-blank value of a parameter, trimmed, duplicates dropped, order kept."""
    return filter_ops.values(params, name)


def _last(params: object, name: str) -> str:
    """The last value of a parameter, trimmed: the search text takes one value, and 2.32.3 read every parameter
    with QueryParams.get(), which returns the last one."""
    return filter_ops.last(params, name)


def _keys(params: object) -> list[str]:
    return filter_ops.keys(params)


def custom_options(f: custom_fields.FieldInfo) -> list[tuple[str, str]]:
    """(value, label) a filterable custom field offers."""
    if f.type == "choice":
        return [(choice, choice) for choice in f.choices]
    if f.type == "yes_no_unknown":
        return list(constants.YES_NO_UNKNOWN.items())
    if f.type == "checkbox":
        return [("yes", "Ticked"), ("no", "Not ticked")]
    return []


def _owner_order(value: str) -> tuple[int, int]:
    return (0, 0) if value == "none" else (1, parse_id(value) or 0)


def parse(db: Session, params: object, strict: bool = False, today: date | None = None) -> AssetFilter:
    """Fail closed on stale bookmarks, including a removed value within a repeated parameter."""
    scope = getattr(params, "scope", None)
    try:
        base = _legacy(db, params, strict or scope is not None, today)
        if "expr" not in _keys(params):
            return replace(base, scope=scope)
        from app.register.services.asset_fields import fields_for

        fields = fields_for(db, scope, options=False)
        expr = list_filters.parse(params, fields)
        return replace(base, scope=scope, expr=list_filters.encode(expr),
                       condition=list_filters.predicate(expr, fields, today))
    except (FilterError, list_filters.FilterError) as exc:
        if strict:
            raise FilterError(str(exc)) from None
        return AssetFilter(problem=str(exc), scope=scope)


def _legacy(db: Session, params: object, strict: bool = False, today: date | None = None) -> AssetFilter:
    """The filter from a request's parameters. ``strict`` (API, saving) raises FilterError naming the parameter."""
    day = today or today_utc()

    def pick(name: str, known: Callable[[str], bool], order: Callable[[str], Any]) -> tuple[str, ...]:
        kept: list[str] = []
        for value in _values(params, name):
            if not known(value):
                if strict:
                    raise FilterError(f"Unknown {name}: {value[:60]}")
                continue
            kept.append(value)
        if len(kept) > MAX_VALUES:
            if strict:
                raise FilterError(f"Too many values for {name} (at most {MAX_VALUES})")
            kept = kept[:MAX_VALUES]
        return tuple(sorted(kept, key=order))

    def named_known(value: str) -> bool:
        try:
            asset_service.filter_clause(value, day)
        except ValueError:
            return False
        return True

    registry = category_service.registry(db)
    stage_rank = {key: i for i, key in enumerate(constants.LIFECYCLE_STAGES)}
    source_rank = {key: i for i, key in enumerate(constants.SOURCES)}
    anything = lambda value: True  # noqa: E731 - free text, matched exactly, never refused
    text = lambda value: value  # noqa: E731
    rules: dict[str, tuple[Callable[[str], bool], Callable[[str], Any]]] = {
        "category": (registry.is_known, text),
        "subtype": (anything, text),
        "stage": (lambda value: value in constants.LIFECYCLE_STAGES, stage_rank.__getitem__),
        "owner": (lambda value: value == "none" or parse_id(value) is not None, _owner_order),
        "classification": (anything, text),
        "source": (lambda value: value in constants.SOURCES, source_rank.__getitem__),
        "department": (anything, text),
        "filter": (named_known, text),
        "company": (lambda value: parse_id(value) is not None, lambda value: int(value)),
    }

    # Strict parsing names the first bad parameter in the order 2.32.3 checked them: category, stage, owner,
    # source, filter, then custom fields, then the tools.
    category = pick("category", *rules["category"])
    stage = pick("stage", *rules["stage"])
    owner = pick("owner", *rules["owner"])
    source = pick("source", *rules["source"])
    named = pick("filter", *rules["filter"])
    fields = {f.key: f for f in custom_fields.filterable_fields(db)}
    order = list(fields)

    def pick_custom(prefix: str) -> tuple[tuple[custom_fields.FieldInfo, tuple[str, ...]], ...]:
        chosen: list[tuple[custom_fields.FieldInfo, tuple[str, ...]]] = []
        for name in _keys(params):
            if not name.startswith(prefix) or not _values(params, name):
                continue
            f = fields.get(name[len(prefix):])
            if f is None:
                if strict:
                    raise FilterError(f"Unknown custom field: {name[:60]}")
                continue
            options = [value for value, _label in custom_options(f)]
            values = pick(name, frozenset(options).__contains__, text)
            if values:
                chosen.append((f, values))
        chosen.sort(key=lambda pair: order.index(pair[0].key))
        return tuple(chosen)

    custom = pick_custom(CUSTOM_PREFIX)
    try:
        tools = sightings.parse_tools(params, strict=strict)
    except ValueError as exc:
        raise FilterError(str(exc)) from None
    subtype = pick("subtype", *rules["subtype"])
    classification = pick("classification", *rules["classification"])
    department = pick("department", *rules["department"])
    company = pick("company", *rules["company"])  # 2.47.0, after every earlier parameter

    # 2.39.0: the new parameters, after every 2.38.0 one, in canonical order (design call 14).
    negated = {name: pick(NOT_PREFIX + name, *rules[name]) for name in MULTI_PARAMS}
    not_custom = pick_custom(NOT_CUSTOM_PREFIX)
    try:
        contains = tuple((stem, values) for stem in TEXT_FIELDS
                         if (values := filter_ops.pick_text(params, f"{stem}_contains", strict, MAX_VALUES)))
        dates = tuple((stem, rng) for stem in DATE_FIELDS if (rng := filter_ops.pick_dates(params, stem, strict)))
    except filter_ops.FilterValueError as exc:
        raise FilterError(str(exc)) from None
    return AssetFilter(q=_last(params, "q"), category=category, subtype=subtype, stage=stage, owner=owner,
                       classification=classification, source=source, department=department, named=named,
                       company=company, custom=custom, tools=tools,
                       not_category=negated["category"], not_subtype=negated["subtype"], not_stage=negated["stage"],
                       not_owner=negated["owner"], not_classification=negated["classification"],
                       not_source=negated["source"], not_department=negated["department"],
                       not_named=negated["filter"], not_company=negated["company"], not_custom=not_custom,
                       contains=contains, dates=dates)


_COLUMNS = {"category": Asset.category, "subtype": Asset.subtype, "stage": Asset.lifecycle_stage,
            "classification": Asset.classification, "source": Asset.source, "department": Asset.department}


def _is_clause(name: str, values: tuple[str, ...], day: date):
    """The "is" clause of one repeatable parameter: the row matches any of ``values``. "Is not" negates it."""
    if name in _COLUMNS:
        return _COLUMNS[name].in_(values)
    if name == "owner":
        either = []
        if "none" in values:
            either.append(and_(Asset.owner_id.is_(None), or_(Asset.owner_group.is_(None), Asset.owner_group == "")))
        ids = [parse_id(value) for value in values if value != "none"]
        if ids:
            either.append(Asset.owner_id.in_(ids))
        return or_(*either)
    if name == "filter":
        return or_(*(asset_service.filter_clause(value, day) for value in values))
    if name == "company":  # 2.47.0: a filter, never an access limit (design call 6)
        return Asset.company_id.in_([parse_id(value) for value in values])
    raise KeyError(name)


def _custom_clause(f: custom_fields.FieldInfo, values: tuple[str, ...]):
    return or_(*(custom_fields.filter_clause(f, value) for value in values))


def apply(query: Query, flt: AssetFilter, db: Session, today: date | None = None,
          now: datetime | None = None) -> Query:
    """``query`` (over Asset) narrowed by every chosen filter. Order and paging are the caller's."""
    if flt.problem:
        return query.filter(false())
    if flt.scope is not None:
        query = flt.scope.restrict("asset", query)
    if flt.condition is not None:
        query = query.filter(flt.condition)
    day = today or today_utc()
    if flt.q:
        pattern = asset_service.like_pattern(flt.q)
        query = query.filter(or_(*(column.ilike(pattern, escape="\\") for column in (
            Asset.asset_tag, Asset.name, Asset.serial_number, Asset.hostname, Asset.manufacturer, Asset.model))))
    for name in MULTI_PARAMS:
        values = flt.selected(name)
        if values:
            query = query.filter(_is_clause(name, values, day))
    for f, values in flt.custom:
        query = query.filter(_custom_clause(f, values))
    query = sightings.apply_tools(query, flt.tools, db, now)
    # 2.39.0
    for name in MULTI_PARAMS:
        values = flt.selected(NOT_PREFIX + name)
        if values:
            query = query.filter(filter_ops.negate(_is_clause(name, values, day)))
    for f, values in flt.not_custom:
        query = query.filter(filter_ops.negate(_custom_clause(f, values)))
    for stem, values in flt.contains:
        query = query.filter(filter_ops.contains_clause(TEXT_FIELDS[stem], values))
    for stem, rng in flt.dates:
        for clause in rng.clauses(DATE_FIELDS[stem], day):
            query = query.filter(clause)
    return query


def asset_query(db: Session, flt: AssetFilter, today: date | None = None) -> Query:
    """Every asset matching ``flt``, ordered by tag then id: what the list, the export and the API start from."""
    return apply(db.query(Asset), flt, db, today).order_by(Asset.asset_tag.asc(), Asset.id.asc())


def from_mapping(db: Session, values: Mapping[str, object], strict: bool = False) -> AssetFilter:
    """parse() for a plain dict (the API's declared parameters, tests); a value may be a list."""
    return parse(db, {k: v for k, v in values.items() if v not in (None, "")}, strict=strict)


def text_choices(db: Session, column, chosen: tuple[str, ...] = (), extra: tuple[str, ...] = ()) -> list[str]:
    """Values offered for a free-text filter on the list page: those in use (at most MAX_TEXT_CHOICES), any
    ``extra`` suggestions and every chosen value, sorted, one statement."""
    rows = db.query(column).filter(column.isnot(None)).distinct().order_by(column).limit(MAX_TEXT_CHOICES).all()
    values = {value for (value,) in rows if value.strip()} | {v for v in extra if v} | set(chosen)
    return sorted(values, key=lambda value: (value.casefold(), value))
