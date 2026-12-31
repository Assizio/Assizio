"""Unified Core SQL query and aggregation engine (Wave 18, Item 13).

Assizio Core (``app/``, Apache 2.0) owns the single SQL query compiler and executor for
register lists, exports, saved filters/views, reports, API, and AI assistants.
Commercial packages under ``ee/`` register additional entities, fields, virtual roots, and
dynamic JSONB resolvers through ``Extension.query_entities`` and ``Extension.query_fields``.

Rules:
- ``parse_spec`` validates the entire spec against ``field_registry.get_entities()`` before
  anything executes and raises ``QueryError`` (code, message, path, HTTP 400).
- Access (HTTP 403): register readers (Viewer and up, custom roles with the areas); entity area
  at view, every join's area at view, every predicate field's required area/module, and edit on
  each restricted field through ``permissions.can``. Asset rows and asset counts enforce
  ``SearchScope.asset_clause`` (company + tag limit).
- Uniform NULL / blank-string handling across every surface via ``field_registry.apply_scalar_op``.
- Every SQL statement runs inside a PostgreSQL ``SAVEPOINT`` under ``STATEMENT_TIMEOUT_MS`` so
  a timeout or bad regex never poisons the caller's session. This module only reads.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Union

from sqlalchemy import Integer, Numeric, and_, any_, bindparam, case, cast, false, func, not_, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DataError, OperationalError
from sqlalchemy.orm import Session

from app.models import today_utc, utcnow
from app.platform.services import entity_registry, permissions
from app.platform.services.signals import GovernanceSignalRegistry
from app.register.services.search_scope import LEVEL_REGISTER, scope_for
from app.reporting.services.field_registry import (
    AGGREGATIONS,
    OPERATORS,
    UNARY_OPS,
    QueryContext,
    QueryEntity,
    QueryField,
    apply_scalar_op,
    get_entities,
    resolve_dynamic_field,
)

MAX_DETAIL_ROWS = 500
MAX_GROUP_BUCKETS = 1000
DEFAULT_DETAIL_LIMIT = 100
MAX_OFFSET = 100_000
MAX_FILTERS = 20
MAX_ANY = 10
MAX_GROUP_CHILDREN = 20
MAX_AST_DEPTH = 6
MAX_PREDICATES = 50
MAX_GROUP_BY = 3
MAX_AGGREGATIONS = 10
MAX_SORT = 3
MAX_COLUMNS = 30
MAX_IN_VALUES = 100
MAX_TEXT = 200
MAX_REGEX_LENGTH = 200
MAX_REGEX_REPEAT = 255
MAX_RELATIVE_DAYS = 3650
MAX_SPEC_BYTES = 32_000
MAX_SIGNAL_CANDIDATES = 20_000
STATEMENT_TIMEOUT_MS = 15_000
ALIAS_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
RELATIVE_DURATION_RE = re.compile(r"^([1-9][0-9]{0,3})([dwmy])$")
LOOKAROUND_RE = re.compile(r"\(\?[=!<]")
BRACE_QUANT_RE = re.compile(r"^\{(\d+)(?:,(\d*))?\}")
SPEC_KEYS = frozenset({
    "entity", "filters", "group_by", "aggregations", "sort", "limit", "offset", "fields", "include_signals",
})


class QueryError(ValueError):
    """A spec refused, with a machine code, a message for people and the part of the spec at fault."""

    def __init__(self, code: str, message: str, path: str | None = None, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.path, self.status = code, message, path, status

    def as_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, "path": self.path}}


@dataclass(frozen=True)
class Filter:
    field: str
    op: str
    value: Any = None


@dataclass(frozen=True)
class AnyOf:
    filters: tuple[FilterNode, ...]


@dataclass(frozen=True)
class AllOf:
    filters: tuple[FilterNode, ...]


@dataclass(frozen=True)
class Not:
    node: FilterNode


FilterNode = Union[Filter, AnyOf, AllOf, Not]


@dataclass(frozen=True)
class Aggregation:
    fn: str
    alias: str
    field: str | None = None


@dataclass(frozen=True)
class Sort:
    field: str
    dir: str = "asc"


@dataclass(frozen=True)
class QuerySpec:
    entity: str
    filters: tuple[FilterNode, ...] = ()
    group_by: tuple[str, ...] = ()
    aggregations: tuple[Aggregation, ...] = ()
    sort: tuple[Sort, ...] = ()
    limit: int = DEFAULT_DETAIL_LIMIT
    offset: int = 0
    fields: tuple[str, ...] = ()
    include_signals: bool = False

    @property
    def grouped(self) -> bool:
        return bool(self.group_by or self.aggregations)

    def all_filters(self) -> list[tuple[str, Filter]]:
        out: list[tuple[str, Filter]] = []

        def walk(node: FilterNode, path: str) -> None:
            if isinstance(node, Filter):
                out.append((path, node))
            elif isinstance(node, AnyOf):
                for j, child in enumerate(node.filters):
                    walk(child, f"{path}.any[{j}]")
            elif isinstance(node, AllOf):
                for j, child in enumerate(node.filters):
                    walk(child, f"{path}.all[{j}]")
            elif isinstance(node, Not):
                walk(node.node, f"{path}.not")

        for i, item in enumerate(self.filters):
            walk(item, f"filters[{i}]")
        return out


# ------------------------------------------------------------------ regex & relative date validation
def validate_regex(pattern: Any, path: str) -> str:
    """Reject ReDoS-prone regex constructs and invalid syntax."""
    if not isinstance(pattern, str) or not pattern:
        raise QueryError("invalid_regex", "Regular expression must be a non-empty string.", path)
    if len(pattern) > MAX_REGEX_LENGTH:
        raise QueryError("invalid_regex", f"Regular expression must be at most {MAX_REGEX_LENGTH} characters.", path)
    if LOOKAROUND_RE.search(pattern):
        raise QueryError("invalid_regex", "Lookaround assertions are not allowed in regular expressions.", path)
    stack: list[list[bool]] = [[False, False]]
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                raise QueryError("invalid_regex", "Regular expression syntax is not valid.", path)
            nxt = pattern[i + 1]
            if not in_class and (nxt in "123456789" or (nxt == "k" and i + 2 < n and pattern[i + 2] == "<")):
                raise QueryError("invalid_regex", "Backreferences are not allowed in regular expressions.", path)
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if ch == "(":
            stack.append([False, False])
            i += 1
            continue
        if ch == "|":
            stack[-1][1] = True
            i += 1
            continue
        if ch == ")":
            has_q, has_alt = stack.pop() if len(stack) > 1 else [False, False]
            nxt = pattern[i + 1] if i + 1 < n else ""
            if nxt in ("+", "*", "{"):
                if has_q or has_alt:
                    raise QueryError(
                        "invalid_regex",
                        "Nested quantifiers and quantified alternations are not allowed in regular expressions.",
                        path,
                    )
                stack[-1][0] = True
            else:
                if has_q:
                    stack[-1][0] = True
                if has_alt:
                    stack[-1][1] = True
            i += 1
            continue
        if ch == "{":
            m = BRACE_QUANT_RE.match(pattern[i:])
            if m:
                lo_n = int(m.group(1))
                hi_s = m.group(2)
                if lo_n > MAX_REGEX_REPEAT or (hi_s and int(hi_s) > MAX_REGEX_REPEAT):
                    raise QueryError(
                        "invalid_regex",
                        f"Quantifier bounds must be at most {MAX_REGEX_REPEAT}.",
                        path,
                    )
                if i > 0 and pattern[i - 1] in ("+", "*", "?", "}"):
                    raise QueryError("invalid_regex", "Nested quantifiers are not allowed in regular expressions.", path)
                stack[-1][0] = True
                i += m.end()
                continue
        if ch in ("+", "*", "?"):
            if ch == "?" and i > 0 and pattern[i - 1] == "(":
                i += 1
                continue
            if i > 0 and pattern[i - 1] in ("+", "*", "}"):
                if ch != "?":
                    raise QueryError("invalid_regex", "Nested quantifiers are not allowed in regular expressions.", path)
            stack[-1][0] = True
        i += 1
    try:
        re.compile(pattern)
    except re.error:
        raise QueryError("invalid_regex", "Regular expression syntax is not valid.", path) from None
    return pattern


def _parse_relative_days(value: Any, path: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if 1 <= value <= MAX_RELATIVE_DAYS:
            return value
        raise QueryError("bad_value", f"Relative window must be between 1 and {MAX_RELATIVE_DAYS} days.", path)
    if isinstance(value, str):
        m = RELATIVE_DURATION_RE.match(value.strip().lower())
        if m:
            amount = int(m.group(1))
            unit = m.group(2)
            days = amount * {"d": 1, "w": 7, "m": 30, "y": 365}[unit]
            if 1 <= days <= MAX_RELATIVE_DAYS:
                return days
            raise QueryError("bad_value", f"Relative window must be at most {MAX_RELATIVE_DAYS} days.", path)
    raise QueryError("bad_value", "Relative window must be like '30d', '12w', '6m', '1y', or a day count.", path)


# ------------------------------------------------------------------ parsing and validation
def resolve_field(entity: QueryEntity, key: Any, path: str, *, db: Session | None = None) -> QueryField:
    if not isinstance(key, str) or not key or len(key) > MAX_TEXT:
        raise QueryError("unknown_field", "A field must be named.", path)
    fld = entity.fields.get(key)
    if fld is not None:
        return fld
    dynamic = resolve_dynamic_field(entity, key, db=db)
    if dynamic is not None:
        return dynamic
    if entity.key == "asset" and key.startswith("source."):
        from app import constants

        parts = key.split(".", 2)
        if len(parts) == 3 and parts[1] in constants.CONNECTOR_KINDS:
            raise QueryError("unknown_field", f"Adapter field '{key}' is not available.", path)
    if entity.key == "asset" and key.startswith("custom."):
        raise QueryError("unknown_field", f"Custom field '{key}' is not available.", path)
    namespace = key.rpartition(".")[0]
    if namespace and namespace not in entity.namespaces:
        raise QueryError("unknown_join", f"{entity.label} records have no link called '{namespace}'.", path)
    raise QueryError("unknown_field", f"{entity.label} records have no field called '{key}'.", path)


def _coerce_dynamic_scalar(value: Any, path: str) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise QueryError("bad_value", "Number must be finite.", path)
        return value
    if isinstance(value, str) and len(value) <= MAX_TEXT:
        return value
    raise QueryError("bad_value", "Adapter payload value must be text, a number, or true/false.", path)


def _coerce_one(fld: QueryField, value: Any, path: str) -> Any:
    if fld.dynamic_source is not None:
        return _coerce_dynamic_scalar(value, path)
    t = fld.value_type
    bad = QueryError("bad_value", f"'{fld.key}' takes a {t} value.", path)
    if t == "boolean":
        if not isinstance(value, bool):
            raise bad
        return value
    if t == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise bad
        return value
    if t == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise bad
        fval = float(value)
        if not math.isfinite(fval):
            raise QueryError("bad_value", f"'{fld.key}' must be a finite number.", path)
        return fval
    if t in ("date", "datetime"):
        if not isinstance(value, str) or len(value) > 40:
            raise bad
        try:
            if t == "date":
                return date.fromisoformat(value)
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except ValueError:
            raise bad from None
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise bad
    if t == "enum" and fld.choices and value not in fld.choices:
        raise QueryError("bad_value", f"'{fld.key}' is one of: {', '.join(fld.choices)}.", path)
    return value


def _parse_filter(entity: QueryEntity, raw: Any, path: str, *, db: Session | None = None) -> Filter:
    if not isinstance(raw, dict) or set(raw) - {"field", "op", "value"}:
        raise QueryError("bad_filter", "A filter is {field, op, value}.", path)
    fld = resolve_field(entity, raw.get("field"), path + ".field", db=db)
    op = raw.get("op")
    if op not in OPERATORS:
        raise QueryError("unsupported_operator", f"'{op}' is not an operator.", path + ".op")
    if op not in fld.allowed_operators:
        raise QueryError(
            "unsupported_operator",
            f"'{fld.key}' takes {', '.join(fld.allowed_operators)}, not '{op}'.",
            path + ".op",
        )
    value = raw.get("value")
    if op in UNARY_OPS:
        if value is not None:
            raise QueryError("bad_value", f"'{op}' takes no value.", path + ".value")
        return Filter(fld.key, op)
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not value or len(value) > MAX_IN_VALUES:
            raise QueryError("bad_value", f"'{op}' takes a list of 1 to {MAX_IN_VALUES} values.", path + ".value")
        return Filter(fld.key, op, tuple(_coerce_one(fld, v, f"{path}.value[{i}]") for i, v in enumerate(value)))
    if op == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise QueryError("bad_value", "'between' takes a [low, high] list of 2 values.", path + ".value")
        lo = _coerce_one(fld, value[0], f"{path}.value[0]")
        hi = _coerce_one(fld, value[1], f"{path}.value[1]")
        if isinstance(lo, bool) or isinstance(hi, bool):
            raise QueryError("bad_value", "'between' does not take boolean values.", path + ".value")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            if type(lo) is not type(hi):
                lo, hi = float(lo), float(hi)
        elif type(lo) is not type(hi):
            raise QueryError("bad_value", "'between' bounds must have the same type.", path + ".value")
        if lo > hi:
            raise QueryError("bad_value", "'between' lower bound must not exceed upper bound.", path + ".value")
        return Filter(fld.key, op, (lo, hi))
    if op == "regex":
        return Filter(fld.key, op, validate_regex(value, path + ".value"))
    if op in ("older_than", "within", "next"):
        return Filter(fld.key, op, _parse_relative_days(value, path + ".value"))
    if op in ("gt", "gte", "lt", "lte") and fld.dynamic_source is not None:
        v = _coerce_dynamic_scalar(value, path + ".value")
        if isinstance(v, bool):
            raise QueryError("bad_value", f"'{op}' does not take a boolean value.", path + ".value")
        return Filter(fld.key, op, v)
    return Filter(fld.key, op, _coerce_one(fld, value, path + ".value"))


def _parse_node(entity: QueryEntity, raw: Any, path: str, depth: int, budget: list[int], *, db: Session | None = None) -> FilterNode:
    if depth > MAX_AST_DEPTH:
        raise QueryError("limit_exceeded", f"Filter nesting cannot exceed depth {MAX_AST_DEPTH}.", path)
    if not isinstance(raw, dict):
        raise QueryError("bad_filter", "A filter must be an object.", path)
    keys = set(raw)
    if "any" in keys:
        if keys != {"any"}:
            raise QueryError("bad_filter", "'any' cannot be combined with other keys.", path)
        members = raw["any"]
        cap = MAX_ANY if depth == 1 else MAX_GROUP_CHILDREN
        if not isinstance(members, list) or not 2 <= len(members) <= cap:
            raise QueryError("bad_filter", f"'any' takes a list of 2 to {cap} filters.", path)
        return AnyOf(tuple(_parse_node(entity, m, f"{path}.any[{j}]", depth + 1, budget, db=db) for j, m in enumerate(members)))
    if "all" in keys:
        if keys != {"all"}:
            raise QueryError("bad_filter", "'all' cannot be combined with other keys.", path)
        members = raw["all"]
        if not isinstance(members, list) or not 1 <= len(members) <= MAX_GROUP_CHILDREN:
            raise QueryError("bad_filter", f"'all' takes a list of 1 to {MAX_GROUP_CHILDREN} filters.", path)
        return AllOf(tuple(_parse_node(entity, m, f"{path}.all[{j}]", depth + 1, budget, db=db) for j, m in enumerate(members)))
    if "not" in keys:
        if keys != {"not"}:
            raise QueryError("bad_filter", "'not' cannot be combined with other keys.", path)
        child = raw["not"]
        if not isinstance(child, dict):
            raise QueryError("bad_filter", "'not' takes a single filter or group object.", path)
        return Not(_parse_node(entity, child, f"{path}.not", depth + 1, budget, db=db))
    budget[0] += 1
    if budget[0] > MAX_PREDICATES:
        raise QueryError("limit_exceeded", f"A query may have at most {MAX_PREDICATES} filter rules.", path)
    return _parse_filter(entity, raw, path, db=db)


def _int(raw: dict, key: str, default: int, low: int, high: int, code: str) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryError("bad_value", f"'{key}' must be a whole number.", key)
    if value < low or value > high:
        raise QueryError(code, f"'{key}' must be between {low} and {high}.", key)
    return value


def _list(raw: dict, key: str, cap: int) -> list:
    value = raw.get(key) or []
    if not isinstance(value, list):
        raise QueryError("bad_spec", f"'{key}' must be a list.", key)
    if len(value) > cap:
        raise QueryError("limit_exceeded", f"'{key}' takes at most {cap} items.", key)
    return value


def parse_spec(raw: Any, *, db: Session | None = None) -> QuerySpec:
    """A validated QuerySpec from a dict or JSON text; QueryError (400) on anything the registry disallows."""
    entities = get_entities()
    if isinstance(raw, (str, bytes)):
        if len(raw) > MAX_SPEC_BYTES:
            raise QueryError("limit_exceeded", "The query is too long.")
        try:
            raw = json.loads(raw)
        except ValueError:
            raise QueryError("bad_spec", "The query is not valid JSON.") from None
    if not isinstance(raw, dict):
        raise QueryError("bad_spec", "The query must be a JSON object.")
    unknown = sorted(set(raw) - SPEC_KEYS)
    if unknown:
        raise QueryError("bad_spec", f"Unknown key '{unknown[0]}'.", unknown[0])
    entity_key = raw.get("entity")
    if not isinstance(entity_key, str) or entity_key not in entities:
        raise QueryError("unknown_entity", f"Choose an entity: {', '.join(entities)}.", "entity")
    entity = entities[entity_key]

    filters: list[FilterNode] = []
    budget = [0]
    for i, item in enumerate(_list(raw, "filters", MAX_FILTERS)):
        filters.append(_parse_node(entity, item, f"filters[{i}]", 1, budget, db=db))

    group_by = []
    for i, key in enumerate(_list(raw, "group_by", MAX_GROUP_BY)):
        fld = resolve_field(entity, key, f"group_by[{i}]", db=db)
        if not fld.groupable:
            raise QueryError("not_groupable", f"'{fld.key}' cannot be grouped on.", f"group_by[{i}]")
        if fld.key in group_by:
            raise QueryError("bad_spec", f"'{fld.key}' is grouped on twice.", f"group_by[{i}]")
        group_by.append(fld.key)

    aggregations: list[Aggregation] = []
    for i, item in enumerate(_list(raw, "aggregations", MAX_AGGREGATIONS)):
        path = f"aggregations[{i}]"
        if not isinstance(item, dict) or set(item) - {"fn", "field", "alias"}:
            raise QueryError("bad_aggregation", "An aggregation is {fn, field, alias}.", path)
        fn, alias, key = item.get("fn"), item.get("alias"), item.get("field")
        if fn not in AGGREGATIONS:
            raise QueryError("unsupported_aggregation", f"'{fn}' is not one of {', '.join(AGGREGATIONS)}.", path + ".fn")
        if not isinstance(alias, str) or not ALIAS_RE.match(alias) or alias in entity.fields:
            raise QueryError(
                "bad_alias",
                "An alias is lower case letters, digits and _, starting with a letter, and not a field name.",
                path + ".alias",
            )
        if alias in {a.alias for a in aggregations}:
            raise QueryError("bad_alias", f"The alias '{alias}' is used twice.", path + ".alias")
        if key is None:
            if fn != "count":
                raise QueryError("bad_aggregation", f"'{fn}' needs a field.", path + ".field")
        else:
            fld = resolve_field(entity, key, path + ".field", db=db)
            if fn not in fld.allowed_aggregations:
                raise QueryError("unsupported_aggregation", f"'{fld.key}' cannot be aggregated with '{fn}'.", path + ".fn")
            key = fld.key
        aggregations.append(Aggregation(fn, alias, key))

    columns = []
    for i, key in enumerate(_list(raw, "fields", MAX_COLUMNS)):
        fld = resolve_field(entity, key, f"fields[{i}]", db=db)
        if fld.signal is not None:
            raise QueryError("not_selectable", f"'{fld.key}' is a check; ask for include_signals to see it.", f"fields[{i}]")
        if fld.column is None:
            raise QueryError("not_selectable", f"'{fld.key}' can be used in filters only, not as a display column.", f"fields[{i}]")
        if fld.key not in columns:
            columns.append(fld.key)

    grouped = bool(group_by or aggregations)
    if grouped and columns:
        raise QueryError("bad_spec", "'fields' is for detail queries; a grouped query returns its groups.", "fields")
    grouped_sortable = set(group_by) | {a.alias for a in aggregations}
    sort = []
    for i, item in enumerate(_list(raw, "sort", MAX_SORT)):
        path = f"sort[{i}]"
        if not isinstance(item, dict) or set(item) - {"field", "dir"}:
            raise QueryError("bad_sort", "A sort is {field, dir}.", path)
        key, direction = item.get("field"), item.get("dir", "asc")
        if direction not in ("asc", "desc"):
            raise QueryError("bad_sort", "'dir' is 'asc' or 'desc'.", path + ".dir")
        if grouped:
            if key not in grouped_sortable:
                raise QueryError("bad_sort", "A grouped query sorts on a grouped field or an aggregation alias.", path + ".field")
        else:
            fld = resolve_field(entity, key, path + ".field", db=db)
            if fld.signal is not None or fld.column is None or fld.dynamic_source is not None:
                raise QueryError("bad_sort", f"'{key}' cannot be sorted on.", path + ".field")
        sort.append(Sort(key, direction))

    cap = MAX_GROUP_BUCKETS if grouped else MAX_DETAIL_ROWS
    limit = _int(raw, "limit", cap if grouped else DEFAULT_DETAIL_LIMIT, 1, cap, "limit_exceeded")
    offset = _int(raw, "offset", 0, 0, MAX_OFFSET, "limit_exceeded")
    include = raw.get("include_signals", False)
    if not isinstance(include, bool):
        raise QueryError("bad_value", "'include_signals' is true or false.", "include_signals")
    if include and grouped:
        raise QueryError("bad_spec", "'include_signals' is for detail queries.", "include_signals")
    return QuerySpec(
        entity_key, tuple(filters), tuple(group_by), tuple(aggregations), tuple(sort), limit, offset, tuple(columns), include
    )


def node_to_dict(node: FilterNode) -> dict[str, Any]:
    if isinstance(node, AllOf):
        return {"all": [node_to_dict(c) for c in node.filters]}
    if isinstance(node, AnyOf):
        return {"any": [node_to_dict(c) for c in node.filters]}
    if isinstance(node, Not):
        return {"not": node_to_dict(node.node)}
    out: dict[str, Any] = {"field": node.field, "op": node.op}
    if node.op in UNARY_OPS:
        return out
    val = node.value
    if node.op in ("in", "not_in", "between"):
        out["value"] = [_plain(v) for v in val]
    elif node.op in ("older_than", "within", "next"):
        out["value"] = f"{int(val)}d"
    else:
        out["value"] = _plain(val)
    return out


def spec_to_dict(spec: QuerySpec) -> dict[str, Any]:
    out: dict[str, Any] = {"entity": spec.entity}
    if spec.filters:
        out["filters"] = [node_to_dict(n) for n in spec.filters]
    if spec.group_by:
        out["group_by"] = list(spec.group_by)
    if spec.aggregations:
        out["aggregations"] = [
            {"fn": a.fn, "alias": a.alias, **({"field": a.field} if a.field is not None else {})}
            for a in spec.aggregations
        ]
    if spec.sort:
        out["sort"] = [{"field": s.field, "dir": s.dir} for s in spec.sort]
    if spec.fields:
        out["fields"] = list(spec.fields)
    if spec.include_signals:
        out["include_signals"] = True
    out["limit"] = spec.limit
    if spec.offset:
        out["offset"] = spec.offset
    return out


def _field_for(entity: QueryEntity, key: str, *, db: Session | None = None) -> QueryField:
    fld = entity.fields.get(key)
    if fld is not None:
        return fld
    dynamic = resolve_dynamic_field(entity, key, db=db)
    if dynamic is not None:
        return dynamic
    raise KeyError(key)


def spec_fields(spec: QuerySpec, *, include_defaults: bool = True, db: Session | None = None) -> list[tuple[str, str]]:
    entities = get_entities()
    entity = entities[spec.entity]
    used = [(f"{p}.field", f.field) for p, f in spec.all_filters()]
    used += [(f"group_by[{i}]", k) for i, k in enumerate(spec.group_by)]
    used += [(f"aggregations[{i}].field", a.field) for i, a in enumerate(spec.aggregations) if a.field]
    agg_aliases = {a.alias for a in spec.aggregations}
    used += [(f"sort[{i}].field", s.field) for i, s in enumerate(spec.sort) if s.field not in agg_aliases]
    cols = spec.fields if spec.fields else (() if spec.grouped or not include_defaults else entity.default_columns)
    used += [(f"fields[{i}]", k) for i, k in enumerate(cols)]
    return used


# ------------------------------------------------------------------ access
@dataclass
class Reader:
    db: Session
    user: Any
    _cache: dict = field(default_factory=dict)

    def can(self, area: str, level: str = "view") -> bool:
        key = (area, level)
        if key not in self._cache:
            self._cache[key] = permissions.can(self.db, self.user, area, level)
        return self._cache[key]

    def module_enabled(self, module_key: str) -> bool:
        key = ("module", module_key)
        if key not in self._cache:
            from app.platform.services import modules

            self._cache[key] = modules.enabled(self.db, module_key)
        return self._cache[key]


def field_problem(reader: Reader, entity: QueryEntity, fld: QueryField) -> str | None:
    if fld.entitlement:
        from app.platform.services import entitlements

        if not entitlements.active_can_read(fld.entitlement):
            return f"'{fld.key}' is not enabled on this licence."
    if fld.requires_module and not reader.module_enabled(fld.requires_module):
        return f"'{fld.key}' is unavailable while {fld.requires_module.replace('_', ' ')} is turned off."
    areas: list[str] = [entity.area]
    for j in fld.join_path:
        j_area = entity.joins[j].area
        if j_area:
            areas.append(j_area)
    if fld.required_area:
        areas.append(fld.required_area)
    for area in areas:
        if not reader.can(area):
            return f"'{fld.key}' needs view access to {permissions.AREAS.get(area, area).lower()}."
    if fld.restricted:
        area = fld.restricted_area or areas[-1]
        if not reader.can(area, "edit"):
            return f"'{fld.key}' is shown only to people who can change {permissions.AREAS.get(area, area).lower()}."
    return None


def check_access(reader: Reader, spec: QuerySpec) -> None:
    scope = scope_for(reader.user)
    if scope.level != LEVEL_REGISTER or getattr(reader.user, "role", None) == "staff" or scope.tag_limit == frozenset():
        raise QueryError("forbidden", "Queries are not available to you.", status=403)
    entity = get_entities()[spec.entity]
    if entity.entitlement:
        from app.platform.services import entitlements

        if not entitlements.active_can_read(entity.entitlement):
            raise QueryError("forbidden", f"{entity.plural.capitalize()} are not enabled on this licence.", "entity", 403)
    if entity.requires_module and not reader.module_enabled(entity.requires_module):
        raise QueryError("forbidden", f"{entity.plural.capitalize()} are unavailable.", "entity", 403)
    if not reader.can(entity.area):
        raise QueryError("forbidden", f"{entity.plural.capitalize()} are not available to you.", "entity", 403)
    if entity.requires_action and getattr(reader.user, "role", None) == "custom":
        grants = permissions.grants_of(reader.db, reader.user)
        if grants is None or entity.requires_action not in grants.actions:
            raise QueryError(
                "forbidden",
                f"{entity.plural.capitalize()} require permission to {entity.requires_action.replace('_', ' ')}.",
                "entity",
                403,
            )
    for path, key in spec_fields(spec, include_defaults=False, db=reader.db):
        try:
            fld = _field_for(entity, key, db=reader.db)
        except KeyError:
            raise QueryError("unknown_field", f"{entity.label} records have no field called '{key}'.", path, 400) from None
        problem = field_problem(reader, entity, fld)
        if problem:
            raise QueryError("field_not_allowed", problem, path, 403)


# ------------------------------------------------------------------ SQL builder
class _Builder:
    def __init__(self, entity: QueryEntity, ctx: QueryContext, *, root: Any = None):
        self.entity, self.ctx = entity, ctx
        root_obj: Any = root if root is not None else entity.model
        self.root: Any = root_obj
        self.root_id: Any = root_obj.c.id if entity.model is None else root_obj.id
        self.aliases: dict[str, Any] = {"": self.root}
        self.steps: list[tuple[Any, Any, bool]] = []
        for key in entity.always_join:
            self.ensure(key, inner=True)

    def ensure(self, key: str, inner: bool = False) -> None:
        for join in self.entity.join_chain(key):
            if join.key in self.aliases:
                continue
            alias, steps = join.build(self.ctx, self.aliases)
            self.aliases[join.key] = alias
            self.steps += [(target, onclause, inner) for target, onclause in steps]

    def field(self, key: str) -> QueryField:
        return _field_for(self.entity, key, db=self.ctx.db)

    def column(self, key: str):
        fld = self.field(key)
        if fld.join_path:
            self.ensure(fld.join_path[-1])
        assert fld.column is not None
        return fld.column(self.aliases, self.ctx)

    def filter_clause(self, f: Filter):
        fld = self.field(f.field)
        if fld.join_path:
            self.ensure(fld.join_path[-1])
        if fld.predicate is not None:
            return fld.predicate(self.aliases, self.ctx, f.op, f.value)
        assert fld.column is not None
        return apply_scalar_op(fld.column(self.aliases, self.ctx), f.op, f.value, self.ctx, fld.value_type)

    def compile_node(self, node: FilterNode):
        if isinstance(node, Filter):
            return self.filter_clause(node)
        if isinstance(node, AllOf):
            return and_(*(self.compile_node(c) for c in node.filters))
        if isinstance(node, AnyOf):
            return or_(*(self.compile_node(c) for c in node.filters))
        if isinstance(node, Not):
            return not_(func.coalesce(self.compile_node(node.node), False))
        raise ValueError(f"Unknown AST node: {node!r}")

    def criteria(self) -> list:
        return self.entity.criteria(self.ctx, self.aliases)

    def select(self, *columns):
        stmt = select(*columns).select_from(self.root)
        for target, onclause, inner in self.steps:
            stmt = stmt.join(target, onclause, isouter=not inner)
        return stmt


def _aggregate(builder: _Builder, agg: Aggregation):
    if agg.fn == "count":
        return func.count() if agg.field is None else func.count(func.distinct(builder.column(agg.field)))
    assert agg.field is not None
    col = builder.column(agg.field)
    if agg.fn == "pct_true":
        return func.round(cast(func.avg(case((col, 100.0), else_=0.0)), Numeric), 1)
    if agg.fn == "avg":
        return func.round(cast(func.avg(col), Numeric), 2)
    if agg.fn == "sum":
        return func.sum(col)
    if agg.fn == "min":
        return func.min(col)
    return func.max(col)


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() and abs(value) < 2 ** 53 else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _ids_param(ids: list[int]):
    return any_(bindparam("q_ids", sorted(ids), type_=ARRAY(Integer)))


def explorer_seed(center_type: str, center_id: int | None) -> dict | None:
    if center_id is None:
        return None
    if not entity_registry.is_entity_type(center_type):
        return None
    return {
        "center_type": center_type,
        "center_id": int(center_id),
        "graph_url": f"/api/explorer/graph?center_type={center_type}&center_id={int(center_id)}",
        "url": entity_registry.detail_url(center_type, int(center_id)),
    }


def _node_has_signal(entity: QueryEntity, node: FilterNode, *, db: Session | None = None) -> bool:
    if isinstance(node, Filter):
        return _field_for(entity, node.field, db=db).signal is not None
    if isinstance(node, Not):
        return _node_has_signal(entity, node.node, db=db)
    return any(_node_has_signal(entity, c, db=db) for c in node.filters)


def _has_signal(spec: QuerySpec, *, db: Session | None = None) -> bool:
    entity = get_entities()[spec.entity]
    return any(_field_for(entity, f.field, db=db).signal is not None for _, f in spec.all_filters())


def _signal_ids(db: Session, entity: QueryEntity, spec: QuerySpec, ctx: QueryContext, *, root: Any = None) -> list[int]:
    builder = _Builder(entity, ctx, root=root)
    where = builder.criteria()
    mixed_nodes: list[FilterNode] = []
    leaf_cols: list[tuple[int, Any]] = []
    leaf_index: dict[int, int] = {}

    def collect_non_signal(node: FilterNode) -> None:
        if isinstance(node, Filter):
            if _field_for(entity, node.field, db=db).signal is None and id(node) not in leaf_index:
                leaf_index[id(node)] = len(leaf_cols)
                leaf_cols.append((id(node), builder.filter_clause(node)))
        elif isinstance(node, Not):
            collect_non_signal(node.node)
        else:
            for c in node.filters:
                collect_non_signal(c)

    def _flatten_all(nodes) -> list[FilterNode]:
        flat: list[FilterNode] = []
        for node in nodes:
            if isinstance(node, AllOf):
                flat.extend(_flatten_all(node.filters))
            else:
                flat.append(node)
        return flat

    for item in _flatten_all(spec.filters):
        if _node_has_signal(entity, item, db=db):
            mixed_nodes.append(item)
            collect_non_signal(item)
        else:
            where.append(builder.compile_node(item))

    labelled = [col.label(f"m{i}") for i, (_, col) in enumerate(leaf_cols)]
    root_id = builder.root_id
    rows = db.execute(
        builder.select(root_id.label("id"), *labelled).where(*where).order_by(root_id).limit(MAX_SIGNAL_CANDIDATES + 1)
    ).all()
    if len(rows) > MAX_SIGNAL_CANDIDATES:
        raise QueryError(
            "too_broad",
            f"More than {MAX_SIGNAL_CANDIDATES:,} records to check. Add filters that narrow the query first.",
        )
    keys: list[str] = sorted({
        sig_k
        for _, f in spec.all_filters()
        if (sig_k := _field_for(entity, f.field, db=db).signal) is not None
    })
    hits: dict[str, set[int]] = {k: set() for k in keys}
    if rows and entity.registry_key is not None:
        reg_key = entity.registry_key
        for sig in GovernanceSignalRegistry(keys).evaluate(db, [(reg_key, r.id) for r in rows], ctx.today):
            hits[sig.signal_key].add(sig.entity_id)

    def eval_node(node: FilterNode, row) -> bool:
        if isinstance(node, Filter):
            sig_key = _field_for(entity, node.field, db=db).signal
            if sig_key is not None:
                return (row.id in hits[sig_key]) == node.value
            return bool(row[1 + leaf_index[id(node)]])
        if isinstance(node, AllOf):
            return all(eval_node(c, row) for c in node.filters)
        if isinstance(node, AnyOf):
            return any(eval_node(c, row) for c in node.filters)
        if isinstance(node, Not):
            return not eval_node(node.node, row)
        return False

    return [row.id for row in rows if all(eval_node(n, row) for n in mixed_nodes)]


def _prepare_context(
    db: Session,
    user: Any,
    spec: QuerySpec,
    *,
    company_id: int | None = None,
    today: date | None = None,
    asset_subset=None,
) -> tuple[Reader, QueryEntity, int | None, QueryContext]:
    reader = Reader(db, user)
    check_access(reader, spec)
    entity = get_entities()[spec.entity]
    from fastapi import HTTPException
    from app.platform.services import companies
    from app.register.services.evidence_lists import company_reader

    company = company_id if company_id is not None else companies.own_company(db, user)
    if company is None:
        raise QueryError("company_not_allowed", "Choose an available company.", "company_id", 403)
    try:
        scope = company_reader(db, user, company)
    except HTTPException as exc:
        raise QueryError("company_not_allowed", "Choose an available company.", "company_id", exc.status_code) from None
    ctx = QueryContext(today or today_utc(), company, scope.asset_clause(), scope=scope, db=db)
    if asset_subset is not None:
        if spec.entity != "asset":
            raise QueryError("invalid_filter", "Choose assets for an asset filter.", "expr", 400)
        subset_list = list(asset_subset)
        model: Any = entity.model
        subset_clause = model.id == _ids_param(subset_list) if subset_list else false()
        ctx = replace(ctx, asset_clause=and_(ctx.asset_clause, subset_clause))
    return reader, entity, company, ctx


def _build_where(
    db: Session,
    entity: QueryEntity,
    spec: QuerySpec,
    ctx: QueryContext,
    *,
    reader: Reader | None = None,
) -> tuple[_Builder, list]:
    root = entity.root_builder(db, reader.user, ctx.company_id) if entity.root_builder and reader is not None else None
    builder = _Builder(entity, ctx, root=root)
    where = builder.criteria()
    if _has_signal(spec, db=db):
        ids = _signal_ids(db, entity, spec, ctx, root=root)
        where.append(builder.root_id == _ids_param(ids) if ids else false())
    else:
        for item in spec.filters:
            where.append(builder.compile_node(item))
    return builder, where


def _is_query_canceled(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) == "57014"


_PG_TIMEOUT_RE = re.compile(r"^[0-9]+(?:ms|s|min|h|d)?$")


def run_in_savepoint(db: Session, fn):
    """Run ``fn()`` inside a PostgreSQL SAVEPOINT with bounded statement_timeout restored on exit."""
    nested = db.begin_nested()
    try:
        prev_timeout = db.execute(text("SELECT current_setting('statement_timeout')")).scalar()
        db.execute(text("SET LOCAL statement_timeout = %d" % STATEMENT_TIMEOUT_MS))
        out = fn()
        prev_str = str(prev_timeout or "0").strip()
        if _PG_TIMEOUT_RE.fullmatch(prev_str):
            db.execute(text(f"SET LOCAL statement_timeout = '{prev_str}'"))
        else:
            db.execute(text("SET LOCAL statement_timeout = DEFAULT"))
    except DataError:
        nested.rollback()
        raise QueryError("invalid_regex", "A filter value or regular expression could not be evaluated.", status=400) from None
    except OperationalError as exc:
        if nested.is_active:
            try:
                nested.rollback()
            except Exception:  # noqa: BLE001
                pass
        if _is_query_canceled(exc):
            raise QueryError("timeout", "The query took too long. Add filters that narrow it.", status=503) from None
        raise
    except BaseException:
        if nested.is_active:
            nested.rollback()
        raise
    nested.commit()
    return out


def execute_matching_ids(
    db: Session,
    user: Any,
    spec: QuerySpec | dict | str,
    *,
    company_id: int | None = None,
    today: date | None = None,
    asset_subset=None,
    limit: int | None = None,
) -> list[int]:
    """Return all matching root entity IDs under the reader's SearchScope and company."""
    spec = spec if isinstance(spec, QuerySpec) else parse_spec(spec, db=db)
    reader, entity, _, ctx = _prepare_context(db, user, spec, company_id=company_id, today=today, asset_subset=asset_subset)

    def _run():
        builder, where = _build_where(db, entity, spec, ctx, reader=reader)
        stmt = builder.select(builder.root_id).where(*where).order_by(builder.root_id.asc())
        if limit is not None:
            stmt = stmt.limit(limit)
        return [int(i) for i in db.scalars(stmt).all()]

    return run_in_savepoint(db, _run)


def execute_register_query(
    db: Session,
    user: Any,
    spec: QuerySpec | dict | str,
    *,
    company_id: int | None = None,
    today: date | None = None,
    asset_subset=None,
) -> dict:
    """Run ``spec`` as ``user``: ``{"meta": {...}, "rows": [...], "groups": [...]}``."""
    spec = spec if isinstance(spec, QuerySpec) else parse_spec(spec, db=db)
    reader, entity, company, ctx = _prepare_context(
        db, user, spec, company_id=company_id, today=today, asset_subset=asset_subset,
    )

    def _run():
        builder, where = _build_where(db, entity, spec, ctx, reader=reader)
        meta = {
            "entity": entity.key,
            "label": entity.label,
            "plural": entity.plural,
            "company_id": company,
            "limit": spec.limit,
            "offset": spec.offset,
        }
        if spec.grouped:
            return _grouped(db, builder, spec, where, meta)
        return _detail(db, builder, entity, spec, where, meta, reader, ctx)

    body = run_in_savepoint(db, _run)
    body["meta"]["executed_at"] = utcnow().replace(microsecond=0).isoformat() + "Z"
    return body


def _columns_meta(entity: QueryEntity, keys, *, db: Session | None = None) -> list[dict]:
    out = []
    for k in keys:
        fld = _field_for(entity, k, db=db)
        out.append({"key": k, "label": fld.label, "value_type": fld.value_type, "choices": list(fld.choices)})
    return out


def _detail(
    db,
    builder: _Builder,
    entity: QueryEntity,
    spec: QuerySpec,
    where: list,
    meta: dict,
    reader: Reader,
    ctx: QueryContext,
) -> dict:
    root_id = builder.root_id
    count_stmt = builder.select(root_id).where(*where).subquery("q_count")
    total = db.execute(select(func.count()).select_from(count_stmt)).scalar_one()
    keys = (
        list(spec.fields)
        if spec.fields
        else [k for k in entity.default_columns if field_problem(reader, entity, _field_for(entity, k, db=db)) is None]
    )
    cols = [builder.column(k).label(f"c{i}") for i, k in enumerate(keys)]
    sort_cols = [(builder.column(s.field), s.dir) for s in spec.sort]
    seed_type, seed_col = entity.seed(builder.aliases)
    order = [c.desc().nulls_last() if d == "desc" else c.asc().nulls_last() for c, d in sort_cols] + [root_id.asc()]
    stmt = (
        builder.select(root_id.label("id"), seed_col.label("seed"), *cols)
        .where(*where)
        .order_by(*order)
        .limit(spec.limit)
        .offset(spec.offset)
    )
    result = db.execute(stmt).all()
    rows = []
    for r in result:
        row = {"id": r.id, **{k: _plain(r[2 + i]) for i, k in enumerate(keys)}}
        row["explorer_seed"] = explorer_seed(seed_type, r.seed)
        rows.append(row)
    if spec.include_signals and rows:
        _attach_signals(db, entity, rows, reader, ctx)
    meta.update(
        total_count=int(total),
        returned=len(rows),
        columns=_columns_meta(entity, keys, db=db),
        truncated=spec.offset + len(rows) < total,
    )
    return {"meta": meta, "rows": rows, "groups": []}


def _attach_signals(db, entity: QueryEntity, rows: list[dict], reader: Reader, ctx: QueryContext) -> None:
    entities = get_entities()
    seed_entity = entities.get(rows[0]["explorer_seed"]["center_type"]) if rows[0]["explorer_seed"] else None
    allowed = []
    for key in GovernanceSignalRegistry().defs:
        fld = (seed_entity or entity).fields.get(f"signals.{key.key}")
        if fld is None or field_problem(reader, seed_entity or entity, fld) is None:
            allowed.append(key.key)
    refs = [(r["explorer_seed"]["center_type"], r["explorer_seed"]["center_id"]) for r in rows if r["explorer_seed"]]
    found = GovernanceSignalRegistry(allowed).by_entity(db, refs, ctx.today) if refs else {}
    for r in rows:
        seed = r["explorer_seed"]
        r["signals"] = [s.as_dict() for s in found.get((seed["center_type"], seed["center_id"]), [])] if seed else []


def _grouped(db, builder: _Builder, spec: QuerySpec, where: list, meta: dict) -> dict:
    aggs = list(spec.aggregations) or [Aggregation("count", "count")]
    group_cols = [builder.column(k).label(f"g{i}") for i, k in enumerate(spec.group_by)]
    agg_cols = [_aggregate(builder, a).label(f"a{i}") for i, a in enumerate(aggs)]
    entity = builder.entity
    root_id = builder.root_id
    total = db.execute(select(func.count()).select_from(builder.select(root_id).where(*where).subquery("q_count"))).scalar_one()
    stmt = builder.select(*group_cols, *agg_cols).where(*where)
    if group_cols:
        stmt = stmt.group_by(*(c.element for c in group_cols))
    by_name = {k: group_cols[i] for i, k in enumerate(spec.group_by)} | {a.alias: agg_cols[i] for i, a in enumerate(aggs)}
    order = []
    for s in spec.sort:
        col = by_name[s.field]
        order.append(col.desc().nulls_last() if s.dir == "desc" else col.asc().nulls_last())
    order += [c.asc().nulls_last() for c in group_cols]
    buckets = db.execute(select(func.count()).select_from(stmt.subquery("q_buckets"))).scalar_one()
    if order:
        stmt = stmt.order_by(*order)
    result = db.execute(stmt.limit(spec.limit).offset(spec.offset)).all()
    groups = []
    for r in result:
        row = {k: _plain(r[i]) for i, k in enumerate(spec.group_by)}
        row.update({a.alias: _plain(r[len(group_cols) + i]) for i, a in enumerate(aggs)})
        groups.append(row)
    meta.update(
        total_count=int(total),
        group_count=int(buckets),
        returned=len(groups),
        columns=_columns_meta(entity, spec.group_by, db=db)
        + [
            {
                "key": a.alias,
                "label": _agg_label(entity, a, db=db),
                "value_type": "float" if a.fn in ("avg", "pct_true") else "integer",
                "choices": [],
            }
            for a in aggs
        ],
        truncated=spec.offset + len(groups) < buckets,
    )
    return {"meta": meta, "rows": [], "groups": groups}


def _agg_label(entity: QueryEntity, agg: Aggregation, *, db: Session | None = None) -> str:
    if agg.field is None:
        return f"Number of {entity.plural}"
    name = _field_for(entity, agg.field, db=db).label
    return {
        "count": f"Distinct {name.lower()}",
        "sum": f"Total {name.lower()}",
        "avg": f"Average {name.lower()}",
        "min": f"Lowest {name.lower()}",
        "max": f"Highest {name.lower()}",
        "pct_true": f"{name} (% yes)",
    }[agg.fn]
