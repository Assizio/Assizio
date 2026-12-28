"""Shared v1 filter validation, SQL compilation and presentation for scoped list queries."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from urllib.parse import urlencode
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, true
from starlette.datastructures import QueryParams

from app.models import today_utc

OPS = {
    "text": ("eq", "ne", "contains", "not_contains", "starts_with", "ends_with", "matches"),
    "choice": ("is", "is_not", "any_of", "none_of"),
    "tags": ("has_any", "has_all", "has_none", "tagged", "untagged"),
    "number": ("eq", "gt", "lt", "between"),
    "date": ("eq", "before", "after", "between", "within"),
    "boolean": ("true", "false"),
}
EMPTY = ("empty", "not_empty")
UNARY = (*EMPTY, "tagged", "untagged", "true", "false")
MULTI = ("any_of", "none_of", "has_any", "has_all", "has_none")


class FilterError(ValueError):
    """A predicate needs repair. Never evaluate a partial expression."""


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str
    column: Any
    choices: Sequence[tuple[str, str]] = ()
    group: str = ""
    search_url: str | None = None
    validate: Callable | None = None
    compile: Callable | None = None
    operators: tuple[str, ...] | None = None
    resolve_labels: Callable | None = None

    @property
    def ops(self):
        return self.operators or (OPS[self.kind] + (() if self.kind == "tags" else EMPTY))

    def metadata(self, chosen=()):
        pairs = dict(self.choices)
        missing = set(chosen) - set(pairs)
        if missing and self.resolve_labels:
            pairs.update(self.resolve_labels(missing))
        return dict(key=self.key, label=self.label, kind=self.kind, group=self.group, ops=list(self.ops),
                    choices=[dict(value=str(k), label=v) for k, v in pairs.items()], search_url=self.search_url)


@dataclass(frozen=True)
class Column:
    key: str
    label: str
    required: bool = False


def _pattern(text: str, wild: bool = False) -> str:
    out = []
    chars = iter(text)
    for ch in chars:
        if wild and ch in "*?":
            out.append("%" if ch == "*" else "_")
            continue
        if wild and ch == "\\":
            ch = next(chars, "")
            if ch not in ("*", "?", "\\"):
                raise FilterError(r"Escape only *, ? or \ in a pattern. Try LON-*.")
        out.append(("\\" if ch in "\\%_" else "") + ch)
    return "".join(out)


def _values(field, op, values):
    if not isinstance(values, list) or any(
        not isinstance(x, str) or not x.strip() or len(x) > 300 or "\0" in x for x in values
    ):
        raise FilterError("Enter non-blank values up to 300 characters each.")
    size = 0 if op in UNARY else 2 if op == "between" else 1
    if not (1 <= len(values) <= 50 if op in MULTI else len(values) == size):
        raise FilterError(f"Check the number of values for {field.label}. Choose up to 50 for a set.")
    if not values:
        return values
    if field.kind in ("choice", "tags"):
        if field.validate is not None:
            valid = field.validate(values)
        else:
            valid = set(values) <= {str(k) for k, _ in field.choices}
        if not valid:
            raise FilterError(f"A {field.label} value is unavailable. Choose another value.")
    if op == "matches":
        _pattern(values[0], True)
    if op == "within":
        if not re.fullmatch("[0-9]{1,4}", values[0]) or not 1 <= int(values[0]) <= 3650:
            raise FilterError("Enter a period of 1 to 3650 days.")
    elif field.kind == "number":
        if not all(re.fullmatch(r"-?[0-9]{1,24}(\.[0-9]{1,12})?", x) for x in values):
            raise FilterError("Enter a decimal number.")
        values = [Decimal(x) for x in values]
    elif field.kind == "date":
        try:
            values = [date.fromisoformat(x) for x in values if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x)]
            if len(values) != size:
                raise ValueError()
        except ValueError:
            raise FilterError("Enter a valid date as YYYY-MM-DD.") from None
    if op == "between" and values[0] > values[1]:
        raise FilterError("Put the lower endpoint first.")
    return values


def _clause(field, op, values, today):
    if field.compile:
        return field.compile(op, values)
    col = field.column
    blank = col.is_(None)
    if field.kind in ("text", "choice"):
        blank = or_(blank, func.btrim(cast(col, String), " \t\r\n") == "")
    if op in EMPTY:
        return blank if op == "empty" else ~blank
    if field.kind == "boolean":
        return col.is_(op == "true")
    value = values[0] if values else None
    if field.kind == "choice":
        found = cast(col, String).in_(values)
        return and_(~blank, ~found if op in ("is_not", "none_of") else found)
    if field.kind == "tags":
        raise FilterError("This list needs a tag membership adapter.")
    if field.kind == "text":
        pattern = _pattern(value, op == "matches")
        if op in ("contains", "not_contains", "ends_with"):
            pattern = "%" + pattern
        if op in ("contains", "not_contains", "starts_with"):
            pattern += "%"
        match = col.ilike(pattern, escape="\\")
        return and_(~blank, ~match if op in ("ne", "not_contains") else match)
    if op == "within":
        return col.between(today - timedelta(days=int(value) - 1), today)
    if op == "between":
        return col.between(*values)
    if op in ("gt", "after"):
        return col > value
    if op in ("lt", "before"):
        return col < value
    return col == value


def _walk(expr, fields, compile_sql, today):
    bad = "Check the grouped filter format and version, or clear the filter."
    if (not isinstance(expr, dict) or set(expr) != {"v", "root"} or type(expr["v"]) is not int
            or expr["v"] != 1 or not isinstance(expr["root"], dict) or "match" not in expr["root"]):
        raise FilterError(bad)
    registry = {f.key: f for f in fields or ()}
    leaves = 0

    def visit(node, depth):
        nonlocal leaves
        if not isinstance(node, dict):
            raise FilterError(bad)
        if set(node) == {"match", "children"}:
            children = node["children"]
            if depth > 4 or not isinstance(children, list) or not 1 <= len(children) <= 24:
                raise FilterError("Use up to four levels of non-empty groups and 24 conditions.")
            if node["match"] not in ("all", "any"):
                raise FilterError("Choose Match all or Match any.")
            clauses = [visit(child, depth + 1) for child in children]
            if compile_sql:
                return (and_ if node["match"] == "all" else or_)(*clauses)
            return None
        if set(node) != {"field", "op", "values"} or not isinstance(node["field"], str):
            raise FilterError(bad)
        leaves += 1
        if leaves > 24:
            raise FilterError("Use at most 24 conditions.")
        if fields is None and not compile_sql:
            # A non-asset adapter owns the field definitions. Reject malformed
            # groups before storage and check the live registry again on open.
            if not node["field"].strip() or len(node["field"]) > 150:
                raise FilterError(bad)
            operators = EMPTY + tuple(op for group in OPS.values() for op in group)
            if node["op"] not in operators:
                raise FilterError(bad)
            _values(Field("", "the filter", "text", None), node["op"], node["values"])
            return None
        field = registry.get(node["field"])
        if field is None:
            raise FilterError("A filter field is unavailable. Remove it or choose a permitted field.")
        op = node["op"]
        if op not in field.ops:
            raise FilterError(f"Choose a supported operator for {field.label}.")
        values = _values(field, op, node["values"])
        return _clause(field, op, values, today) if compile_sql else None

    return visit(expr["root"], 1)


def encode(expr):
    return json.dumps(expr, ensure_ascii=False, separators=(",", ":"))


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise FilterError("Remove duplicate filter keys.")
    return dict(pairs)


def parse(params, fields):
    if "expr" not in params:
        return None
    raw = params.get("expr")
    if (not isinstance(raw, str) or len(raw) > 6000 or
            (hasattr(params, "getlist") and len(params.getlist("expr")) != 1)):
        raise FilterError("Supply one grouped filter of at most 6000 characters.")
    try:
        raw.encode()
        expr = json.loads(raw, object_pairs_hook=_unique)
        encode(expr).encode()
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise FilterError("Repair the grouped filter JSON or clear the filter.") from None
    _walk(expr, fields, False, None)
    return expr


def predicate(expr, fields, today=None):
    return true() if expr is None else _walk(expr, fields, True, today or today_utc())


def selected_columns(params, columns, defaults):
    allowed = {col.key for col in columns}
    keys = params["columns"].split(",") if params.get("columns") else defaults
    chosen = list(dict.fromkeys(k for k in keys if k in allowed))
    if not chosen:
        chosen = [k for k in defaults if k in allowed]
    return [c.key for c in columns if c.required and c.key not in chosen] + chosen


def controls(key, action, params, fields, columns, defaults, count, **extras):
    """Only pass authorised, recognised context pairs. Paging resets on every edit."""
    pairs = params.multi_items() if isinstance(params, QueryParams) else params.items()
    hidden = [(k, v) for k, v in pairs if k not in ("page", "q", "expr", "columns", "all", "fb", "fbq", "fbop")]
    expr = parse(params, fields)
    selected_values = {}

    def collect(node):
        if "field" in node:
            selected_values.setdefault(node["field"], set()).update(node["values"])
        for child in node.get("children", []):
            collect(child)

    if expr:
        collect(expr["root"])
    model = dict(key=key, action=action, fields=[f.metadata(selected_values.get(f.key, ())) for f in fields],
                 columns=[vars(c) for c in columns], defaults=list(defaults),
                 selected=selected_columns(params, columns, defaults), expr=expr,
                 q=params.get("q", ""), count=count, hidden=hidden, **extras)
    model["tree"] = query_tree(model)  # the Query ribbon (list_query) reads this, so every list gets it
    model["quick_filters"] = quick_filters(model)
    return model


# Query ribbon (DDR-009, #673): the applied expression as a tree the server renders. Remove and the
# All/Any switch are plain GET links built from the applied query, so both work without script.
WORDS = {
    "eq": "equals", "ne": "does not equal", "contains": "contains", "not_contains": "does not contain",
    "starts_with": "starts with", "ends_with": "ends with", "matches": "matches pattern",
    "is": "is", "is_not": "is not", "any_of": "is any of", "none_of": "is none of",
    "has_any": "has any", "has_all": "has all", "has_none": "has none", "tagged": "is tagged",
    "untagged": "is untagged", "gt": "is greater than", "lt": "is less than", "between": "is between",
    "before": "is before", "after": "is after", "within": "is within the last",
    "true": "is true", "false": "is false", "empty": "is empty", "not_empty": "is not empty",
}


def _day(value):
    try:
        day = date.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return f"{day.day} {day:%b %Y}"


def _href(action, pairs, expr_root):
    keep = [(k, v) for k, v in pairs if k not in ("expr", "page")]
    if expr_root is not None and expr_root["children"]:
        keep.append(("expr", encode({"v": 1, "root": expr_root})))
    return action + ("?" + urlencode(keep) if keep else "")


def _without(node, target):
    """A copy without `target`, dropping groups that become empty."""
    if "children" not in node:
        return None if node is target else dict(node)
    kept = [c for c in (_without(child, target) for child in node["children"]) if c is not None]
    return {"match": node["match"], "children": kept} if kept or node is not target else None


def _flipped(node, target):
    if "children" not in node:
        return dict(node)
    match = ("any" if node["match"] == "all" else "all") if node is target else node["match"]
    return {"match": match, "children": [_flipped(child, target) for child in node["children"]]}


def query_tree(model):
    """The ribbon and drawer rows: groups with their mode and a plain sentence, conditions with field, operator and
    value words. Group sentences bracket nested groups, so the drawer header reads the whole query."""
    expr = model.get("expr")
    if not expr:
        return None
    labels = {f["key"]: f for f in model.get("fields") or ()}
    pairs = list(model.get("hidden") or ()) + ([("q", model["q"])] if model.get("q") else []) + \
        ([("columns", ",".join(model["selected"]))] if model.get("columns") and model.get("selected") else [])
    action, root = model["action"], expr["root"]

    def leaves(node):
        return sum(leaves(c) for c in node["children"]) if "children" in node else 1

    def build(node, path):
        if "children" in node:
            children = [build(c, path + [i]) for i, c in enumerate(node["children"])]
            joiner = " and " if node["match"] == "all" else " or "
            text = joiner.join(f"({c['sentence']})" if c["kind"] == "group" and len(c["children"]) > 1 else c["sentence"]
                               for c in children)
            return dict(kind="group", match=node["match"], path=path, count=leaves(node), sentence=text,
                        toggle_href=_href(action, pairs, _flipped(root, node)), children=children)
        field = labels.get(node["field"], {})
        names = {c["value"]: c["label"] for c in field.get("choices", ())}
        values = [names.get(str(v), _day(v) if field.get("kind") == "date" else str(v)) for v in node["values"]]
        value = (" and " if node["op"] == "between" else ", ").join(values)
        if node["op"] == "within":
            value += " days"
        label = field.get("label", node["field"])
        words = WORDS.get(node["op"], node["op"])
        return dict(kind="condition", path=path, field=label, op=words, value=value,
                    sentence=" ".join(p for p in (label, words, value) if p),
                    remove_href=_href(action, pairs, _without(root, node) or {"match": "all", "children": []}))

    return build(root, [])


def quick_filters(model, max_fields=3, max_options=6):
    """Compact no-script GET filter links for the anchored + Filter popover (DDR-006, #673)."""
    fields = model.get("fields") or ()
    if not fields:
        return []
    expr = model.get("expr")
    root = expr["root"] if expr else {"match": "all", "children": []}

    def _leaves(node):
        return sum(_leaves(c) for c in node["children"]) if "children" in node else 1

    if _leaves(root) >= 24:
        return []
    pairs = list(model.get("hidden") or ()) + ([("q", model["q"])] if model.get("q") else []) + \
        ([("columns", ",".join(model["selected"]))] if model.get("columns") and model.get("selected") else [])
    action = model["action"]
    groups = []
    for field in fields:
        if len(groups) >= max_fields:
            break
        ops = field.get("ops") or ()
        kind = field.get("kind")
        items = []
        if kind == "choice" and "is" in ops and field.get("choices"):
            for choice in field["choices"]:
                if len(items) >= max_options:
                    break
                label = str(choice.get("label", "")).strip()
                value = str(choice.get("value", ""))
                if not label or label == "All" or not value.strip():
                    continue
                items.append((label, {"field": field["key"], "op": "is", "values": [value]}))
        elif kind == "boolean" and ("true" in ops or "false" in ops):
            for op, label in (("true", "Yes"), ("false", "No")):
                if op in ops:
                    items.append((label, {"field": field["key"], "op": op, "values": []}))
        if not items:
            continue
        options = []
        for label, cond in items:
            if root["children"]:
                if root["match"] == "all":
                    next_root = {"match": "all", "children": [*root["children"], cond]}
                else:
                    next_root = {"match": "all", "children": [root, cond]}
            else:
                next_root = {"match": "all", "children": [cond]}
            if len(encode({"v": 1, "root": next_root})) > 6000:
                continue
            options.append({"label": label, "href": _href(action, pairs, next_root)})
        if options:
            groups.append({"label": field["label"], "options": options})
    return groups
