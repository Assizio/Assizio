"""The filter builder's fields, chips and steps (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 24 to 30).

Display only: each list's route has already parsed and applied its filter (services/asset_filters,
contract_filters, request_filters). build() takes that filter's canonical pairs, so a chip is shown only for a value
the route applied, and turns them into:
- the field list, grouped by topic, each field a link that opens its step (``fb=<field>``);
- a chip per filter, reading as a sentence, with a link that opens it for editing and one that removes it;
- the open step, if any: the operators of the chosen field as links (``fbop=<op>``), or the values form, whose
  inputs carry the real parameter name, with every other filter, the sort and the alert hand-back as hidden fields;
  a long value list has a search form (``fbq``).
Every link is the list's own path with the pairs urlencoded (services/list_view.list_url); nothing from the
request is echoed unescaped (the templates autoescape). Values come from services/filter_values, through the
person's access scope.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.register.services import asset_filters, filter_ops, filter_values, list_view
from app.connectors.services import sightings
from app.register.services.search_scope import SearchScope
from app.templating import fmt_date

BUILDER_PARAMS = ("fb", "fbop", "fbq")
FIELD_LIST = "list"   # fb=list: Add filter open on the field list (no field is called that)
OP_WORDS = {"is": "is", "is_not": "is not", "contains": "contains", "before": "before", "after": "after",
            "within": "within the last", "all": "is all of"}
CHOICE_OPS = ("is", "is_not")
MAX_SHOWN = 3   # values named in a chip before "and N more"


@dataclass(frozen=True)
class Field:
    key: str                               # the builder's id for the field (fb=)
    label: str
    group: str
    kind: str                              # choice, text or date
    ops: tuple[tuple[str, str], ...]       # (operator, query parameter)
    source: str = ""                       # filter_values source of a choice field's values

    def param(self, op: str) -> str | None:
        return dict(self.ops).get(op)


def _choice(key: str, label: str, group: str, param: str | None = None, not_param: str | None = None,
            source: str | None = None) -> Field:
    param = param or key
    return Field(key, label, group, "choice", (("is", param), ("is_not", not_param or "not_" + param)),
                 source or key)


def _text(stem: str, label: str, group: str) -> Field:
    return Field(stem, label, group, "text", (("contains", f"{stem}_contains"),))


def _date(stem: str, label: str, group: str) -> Field:
    return Field(stem, label, group, "date", tuple((op, f"{stem}_{op}") for op in filter_ops.DATE_OPS))


ASSET_FIELDS: tuple[Field, ...] = (
    _choice("category", "Category", "The asset"),
    _choice("subtype", "Subtype", "The asset"),
    _choice("classification", "Classification", "The asset"),
    Field("seen_by", "Seen by", "Tools", "choice",
          (("is", sightings.SEEN_ANY_PARAM), ("is_not", sightings.NOT_SEEN_PARAM)), "seen_by"),
    _choice("source", "Source", "Tools"),
    _choice("owner", "Owner", "People and ownership"),
    _choice("department", "Department", "People and ownership"),
    _choice("stage", "Lifecycle stage", "Lifecycle and dates"),
    _choice("filter", "Quick filter", "Lifecycle and dates"),
    _date("warranty_end", "Warranty end", "Lifecycle and dates"),
    _date("support_end", "Support end", "Lifecycle and dates"),
    _date("end_of_life", "End of life", "Lifecycle and dates"),
    _date("next_review", "Next review", "Lifecycle and dates"),
    _date("purchase_date", "Purchase date", "Lifecycle and dates"),
    _text("name", "Name", "Names and numbers"),
    _text("hostname", "Host name", "Names and numbers"),
    _text("serial_number", "Serial number", "Names and numbers"),
    _text("manufacturer", "Manufacturer", "Names and numbers"),
    _text("model", "Model", "Names and numbers"),
    _text("os_name", "Operating system", "Names and numbers"),
    _choice("company", "Company", "People and ownership"),  # 2.47.0: offered only when there is more than one
)
CUSTOM_GROUP = "Custom fields"
CONTRACT_FIELDS: tuple[Field, ...] = (
    _choice("kind", "Kind", "The contract"),
    _choice("status", "Renewal status", "The contract"),
    _choice("supplier", "Supplier", "The contract"),
    _choice("due", "Due", "The contract"),
    _choice("owner", "Owner", "People"),
    _date("end_date", "End date", "Dates"),
    _date("start_date", "Start date", "Dates"),
    _text("name", "Name", "Names and numbers"),
    _text("reference", "Reference", "Names and numbers"),
)
REQUEST_FIELDS: tuple[Field, ...] = (
    _choice("decision", "Decision", "The request"),
    _choice("application_type", "Application type", "The request"),
    _date("decision_date", "Decision date", "Dates"),
    _text("application_name", "Application name", "Names"),
    _text("requester_email", "Requester", "Names"),
)


def fields_for(list_name: str, scope: SearchScope, context: Mapping[str, Any] | None = None) -> tuple[Field, ...]:
    """The fields this person may use on the list, in order (a field the scope refuses is left out)."""
    context = context or {}
    if list_name == "assets":
        asset_fields = ASSET_FIELDS if context.get("several_companies") else \
            tuple(f for f in ASSET_FIELDS if f.key != "company")
        raw_cf = context.get("custom_fields")
        cf_items: Iterable[Any] = raw_cf if isinstance(raw_cf, Iterable) else ()
        base = asset_fields + tuple(
            _choice(asset_filters.CUSTOM_PREFIX + f.key, f.label, CUSTOM_GROUP)
            for f in cf_items)
    elif list_name == "contracts":
        base = CONTRACT_FIELDS
    elif list_name == "requests":
        base = REQUEST_FIELDS
    else:
        raise KeyError(list_name)
    return tuple(f for f in base if f.kind != "choice" or filter_values.allows_source(f.source, scope))


@dataclass(frozen=True)
class FieldLink:
    key: str
    label: str
    href: str
    used: bool


@dataclass(frozen=True)
class FieldGroup:
    label: str
    fields: tuple[FieldLink, ...]


@dataclass(frozen=True)
class Chip:
    field_label: str
    op_words: str
    value_words: str
    edit_href: str | None
    remove_href: str

    @property
    def sentence(self) -> str:
        return f"{self.field_label} {self.op_words} {self.value_words}"


@dataclass(frozen=True)
class OpLink:
    op: str
    words: str
    href: str


@dataclass(frozen=True)
class Step:
    field: Field
    op: str | None                         # None: the operator is still to choose
    op_words: str
    ops: tuple[OpLink, ...]
    param: str                             # the inputs' name ("" while choosing the operator)
    input: str                             # choice, text, date, days ("" while choosing the operator)
    values: filter_values.Values | None    # choice fields
    current: tuple[str, ...]               # the filter's current values for this parameter
    hidden: tuple[tuple[str, str], ...]    # the values form: every other pair
    search_hidden: tuple[tuple[str, str], ...]   # the value search form: every pair, fb and fbop
    search: str
    back_href: str                         # one step back (the operators, or the field list)
    cancel_href: str                       # the list without the step


@dataclass(frozen=True)
class Builder:
    path: str
    groups: tuple[FieldGroup, ...]
    chips: tuple[Chip, ...]
    step: Step | None
    hidden: tuple[tuple[str, str], ...]    # the search form: every filter pair but q, plus sort, direction, hand-back
    clear_href: str
    filtered: bool
    adding: bool = field(default=False)    # Add filter open on the field list (fb=list)


def _join(words: Sequence[str], conj: str) -> str:
    words = list(words)
    if len(words) > MAX_SHOWN:
        return ", ".join(words[:MAX_SHOWN]) + f" and {len(words) - MAX_SHOWN} more"
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + f" {conj} " + words[-1]


def _date_words(op: str, value: str) -> str:
    if op == "within":
        n = filter_ops.parse_days(value) or 0
        return "1 day" if n == 1 else f"{n} days"
    day = filter_ops.parse_day(value)
    return fmt_date(day) if day else value


def build(db: Session, list_name: str, path: str, flt_pairs: Sequence[tuple[str, str]], raw_params: object,
          scope: SearchScope, keep: Sequence[tuple[str, str]] = (),
          context: Mapping[str, Any] | None = None) -> Builder:
    """The builder for one list page. ``flt_pairs`` is the parsed filter's query_pairs(); ``keep`` the sort,
    direction and hand-back pairs every link carries; ``raw_params`` the request's parameters (fb, fbop, fbq)."""
    context = dict(context or {})
    fields = fields_for(list_name, scope, context)
    by_key = {f.key: f for f in fields}
    by_param = {param: (f, op) for f in fields for op, param in f.ops}
    pairs = [(k, v) for k, v in flt_pairs]
    keep = list(keep)
    names = [k for k, _v in pairs]

    def url(extra=(), drop: str | None = None) -> str:
        base = [(k, v) for k, v in pairs if k != drop]
        if drop == sightings.NOT_SEEN_PARAM:
            base = [(k, v) for k, v in base if k != sightings.EXPECTED_PARAM]
        return list_view.list_url(path, base + keep + list(extra))

    groups: list[FieldGroup] = []
    for f in fields:
        link = FieldLink(f.key, f.label, url([("fb", f.key)] + ([("fbop", f.ops[0][0])] if len(f.ops) == 1 else [])),
                         any(p in names for _op, p in f.ops))
        if groups and groups[-1].label == f.group:
            groups[-1] = FieldGroup(f.group, groups[-1].fields + (link,))
        else:
            groups.append(FieldGroup(f.group, (link,)))

    # Chips: one per parameter present, in canonical order.
    chips: list[Chip] = []
    grouped: dict[str, list[str]] = {}
    for k, v in pairs:
        grouped.setdefault(k, []).append(v)
    for name, values in grouped.items():
        if name == sightings.SEEN_PARAM and list_name == "assets" and "seen_by" in by_key:
            f, op = by_key["seen_by"], "all"
        elif name in by_param:
            f, op = by_param[name]
        else:
            continue   # q (the search box) and anything without a field
        if f.kind == "date":
            words = [_date_words(op, values[0])]
        elif f.kind == "text":
            words = list(values)
        else:
            known = filter_values.labels(db, list_name, f.source, tuple(values), context, scope=scope)
            words = [known.get(v, v) for v in values]
        if op == "is_not" and len(words) > 1:
            op_words = "is none of"
            value_words = (", ".join(words) if len(words) <= MAX_SHOWN
                           else ", ".join(words[:MAX_SHOWN]) + f" and {len(words) - MAX_SHOWN} more")
        else:
            op_words = "is" if op == "all" and len(words) == 1 else OP_WORDS[op]
            value_words = _join(words, "and" if op == "all" else "or")
        edit = None if op == "all" else url([("fb", f.key), ("fbop", op)])
        chips.append(Chip(f.label, op_words, value_words, edit, url(drop=name)))

    # The open step.
    step = None
    fb = filter_ops.last(raw_params, "fb")
    fbop = filter_ops.last(raw_params, "fbop")
    search = filter_values.clean_search(filter_ops.last(raw_params, "fbq"))
    step_field = by_key.get(fb)
    if step_field is not None:
        field_list_href = url([("fb", FIELD_LIST)])
        step_op: str | None = fbop if step_field.param(fbop) else (step_field.ops[0][0] if len(step_field.ops) == 1 else None)
        ops = tuple(OpLink(o, OP_WORDS[o], url([("fb", step_field.key), ("fbop", o)])) for o, _p in step_field.ops)
        if step_op is None:
            step = Step(step_field, None, "", ops, "", "", None, (), (), (), "", field_list_href, url())
        else:
            param = step_field.param(step_op)
            assert param is not None
            current = tuple(grouped.get(param, ()))
            step_values: filter_values.Values | None = None
            if step_field.kind == "choice":
                ctx = dict(context)
                if step_field.source == "subtype":
                    ctx["categories"] = tuple(grouped.get("category", ()))
                step_values = filter_values.options(db, list_name, step_field.source, scope, current, search, ctx)
            kind = {"choice": "choice", "text": "text"}.get(step_field.kind) or ("days" if step_op == "within" else "date")
            hidden = tuple([(k, v) for k, v in pairs if k != param] + keep)
            search_hidden = tuple(pairs + keep + [("fb", step_field.key), ("fbop", step_op)])
            back = url([("fb", step_field.key)]) if len(step_field.ops) > 1 else field_list_href
            step = Step(step_field, step_op, OP_WORDS[step_op], ops, param, kind, step_values, current, hidden, search_hidden, search,
                        back, url())
    adding = step is None and bool(fb)   # fb=list, or a field this person cannot use: the field list, open
    hidden_search = tuple([(k, v) for k, v in pairs if k != "q"] + keep)
    return Builder(path, tuple(groups), tuple(chips), step, hidden_search, list_view.list_url(path, keep),
                   bool(pairs), adding)
