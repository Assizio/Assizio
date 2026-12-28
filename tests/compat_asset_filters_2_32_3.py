"""The shared asset filter exactly as released in 2.32.3 (app/register/services/asset_filters.py at tag v2.32.3), kept
so tests/test_multi_value_filters_compat.py can prove the 2.33.0 parser gives the same assets for every
filter shape in use before it. Only the imports are changed (absolute instead of relative). Never edit.

Original docstring: Shared asset filters (2.15.0, FINAL): one set of filter rules for the asset list, the CSV export and the API.

Before 2.15.0 each of the three built its own query, and they had drifted: the API had no department or
custom field filters, and the list read the owner id with int(), so an id past PostgreSQL's range was a
database error. Now they all call parse() and apply(), so a link that filters the list filters the
download and the API the same way. The phase 4 report builder is meant to build on the same layer.

Parameters (unchanged from 2.14.0, every one still works):
  q                 text in tag, name, serial, host name, manufacturer or model (% and _ match literally)
  category, stage   a known category key, a lifecycle stage key
  owner             a person's id, or "none" (no person and no team)
  classification    the stored text, matched exactly (levels can be inactive or renamed)
  source            a constants.SOURCES value
  department        the stored text, matched exactly
  filter            a named filter (services/assets.filter_clause: no_owner, warranty_due, stale, ...)
  cf_<key>          a filterable custom field (choice, yes/no/unknown, tick box) and one of its values
  seen_by, not_seen_by  connector kinds, repeatable (services/sightings decides "seen")
Lists and exports ignore an unknown or impossible value, so a stale link never empties the list. The API
parses with strict=True and answers 400 naming the parameter. Every id goes through ids.parse_id.
Every clause uses bound parameters; nothing from the request reaches SQL text.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import or_
from sqlalchemy.orm import Query, Session

from app import constants
from app.ids import parse_id
from app.models import Asset, today_utc
from app.register.services import assets as asset_service
from app.register.services import categories as category_service
from app.register.services import custom_fields
from app.connectors.services import sightings

CUSTOM_PREFIX = "cf_"
SIMPLE_PARAMS = ("q", "category", "stage", "owner", "classification", "source", "department", "filter")


class FilterError(ValueError):
    """A strict parse refused a parameter; the message names it and is safe to show."""


@dataclass(frozen=True)
class AssetFilter:
    q: str = ""
    category: str = ""
    stage: str = ""
    owner: str = ""            # "" (any), "none", or a person's id as text
    classification: str = ""
    source: str = ""
    department: str = ""
    named: str = ""            # the "filter" parameter
    custom: tuple[tuple[custom_fields.FieldInfo, str], ...] = ()
    tools: sightings.ToolFilter = field(default_factory=sightings.ToolFilter)

    def params(self) -> dict[str, str]:
        """The simple parameters by their query-string names (blank ones included), for forms."""
        return {"q": self.q, "category": self.category, "stage": self.stage, "owner": self.owner,
                "classification": self.classification, "source": self.source, "department": self.department,
                "filter": self.named}

    def custom_params(self) -> dict[str, str]:
        return {CUSTOM_PREFIX + f.key: value for f, value in self.custom}

    def query_pairs(self) -> list[tuple[str, str]]:
        """Every chosen filter as query-string pairs (blank ones left out), for pager and export links."""
        pairs = [(k, v) for k, v in self.params().items() if v]
        pairs += list(self.custom_params().items())
        return pairs + self.tools.query_pairs()

    def __bool__(self) -> bool:
        return bool(self.query_pairs())


def _first(params: object, name: str) -> str:
    """The first value of a parameter, trimmed, from Starlette QueryParams or a plain mapping."""
    getter = getattr(params, "get", None)
    raw = getter(name) if callable(getter) else None
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    return str(raw if raw is not None else "").strip()


def custom_options(f: custom_fields.FieldInfo) -> list[tuple[str, str]]:
    """(value, label) a filterable custom field offers."""
    if f.type == "choice":
        return [(choice, choice) for choice in f.choices]
    if f.type == "yes_no_unknown":
        return list(constants.YES_NO_UNKNOWN.items())
    if f.type == "checkbox":
        return [("yes", "Ticked"), ("no", "Not ticked")]
    return []


def parse(db: Session, params: object, strict: bool = False, today: date | None = None) -> AssetFilter:
    """The filter from a request's parameters. ``strict`` (API) raises FilterError naming the parameter."""
    def refuse(name: str, value: str) -> None:
        if strict:
            raise FilterError(f"Unknown {name}: {value[:60]}")

    q = _first(params, "q")
    category = _first(params, "category")
    if category and not category_service.registry(db).is_known(category):
        refuse("category", category)
        category = ""
    stage = _first(params, "stage")
    if stage and stage not in constants.LIFECYCLE_STAGES:
        refuse("stage", stage)
        stage = ""
    owner = _first(params, "owner")
    if owner and owner != "none" and parse_id(owner) is None:
        refuse("owner", owner)
        owner = ""
    source = _first(params, "source")
    if source and source not in constants.SOURCES:
        refuse("source", source)
        source = ""
    named = _first(params, "filter")
    if named:
        try:
            asset_service.filter_clause(named, today or today_utc())
        except ValueError:
            refuse("filter", named)
            named = ""
    custom: list[tuple[custom_fields.FieldInfo, str]] = []
    fields = {f.key: f for f in custom_fields.filterable_fields(db)}
    for name in _keys(params):
        if not name.startswith(CUSTOM_PREFIX):
            continue
        raw = _first(params, name)
        f = fields.get(name[len(CUSTOM_PREFIX):])
        if not raw:
            continue
        if f is None:
            refuse("custom field", name)
            continue
        if raw not in {value for value, _label in custom_options(f)}:
            refuse(name, raw)
            continue
        custom.append((f, raw))
    order = list(fields)
    custom.sort(key=lambda pair: order.index(pair[0].key))
    try:
        tools = sightings.parse_tools(params, strict=strict)
    except ValueError as exc:
        raise FilterError(str(exc)) from None
    return AssetFilter(q=q, category=category, stage=stage, owner=owner, classification=_first(params, "classification"),
                       source=source, department=_first(params, "department"), named=named, custom=tuple(custom),
                       tools=tools)


def _keys(params: object) -> list[str]:
    keys = getattr(params, "keys", None)
    return [str(k) for k in keys()] if callable(keys) else []


def apply(query: Query, flt: AssetFilter, db: Session, today: date | None = None,
          now: datetime | None = None) -> Query:
    """``query`` (over Asset) narrowed by every chosen filter. Order and paging are the caller's."""
    if flt.q:
        pattern = asset_service.like_pattern(flt.q)
        query = query.filter(or_(*(column.ilike(pattern, escape="\\") for column in (
            Asset.asset_tag, Asset.name, Asset.serial_number, Asset.hostname, Asset.manufacturer, Asset.model))))
    if flt.category:
        query = query.filter(Asset.category == flt.category)
    if flt.stage:
        query = query.filter(Asset.lifecycle_stage == flt.stage)
    if flt.owner == "none":
        query = query.filter(Asset.owner_id.is_(None), or_(Asset.owner_group.is_(None), Asset.owner_group == ""))
    elif flt.owner:
        query = query.filter(Asset.owner_id == parse_id(flt.owner))
    if flt.classification:
        query = query.filter(Asset.classification == flt.classification)
    if flt.source:
        query = query.filter(Asset.source == flt.source)
    if flt.department:
        query = query.filter(Asset.department == flt.department)
    if flt.named:
        query = query.filter(asset_service.filter_clause(flt.named, today or today_utc()))
    for f, value in flt.custom:
        query = query.filter(custom_fields.filter_clause(f, value))
    return sightings.apply_tools(query, flt.tools, db, now)


def asset_query(db: Session, flt: AssetFilter, today: date | None = None) -> Query:
    """Every asset matching ``flt``, ordered by tag: what the list, the export and the API start from."""
    return apply(db.query(Asset), flt, db, today).order_by(Asset.asset_tag.asc())


def from_mapping(db: Session, values: Mapping[str, object], strict: bool = False) -> AssetFilter:
    """parse() for a plain dict (the API's declared parameters, tests)."""
    return parse(db, {k: v for k, v in values.items() if v not in (None, "")}, strict=strict)
