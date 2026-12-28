"""Contract list filters (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 7 to 19, 16 for contracts).

One parser for the contracts list and the contracts API, so a link filters both the same way. Before 2.39.0 each
parsed q, kind, status, owner and due on its own, one value each.

Parameters:
  q                  text in the name or the reference (% and _ literal); one value, the last counts
  kind, status       constants.CONTRACT_KINDS and RENEWAL_STATUSES keys
  owner              people's ids
  due                overdue, 30, 60 or 90: a renewal still needing action (open statuses only), as the dashboard
                     tiles and /renewals count it
  supplier           suppliers' ids (2.39.0)
  not_<name>         "is not" for kind, status, owner, due and supplier: the exact complement, empty values included
  name_contains, reference_contains            part of the field, ignoring case
  end_date_before|after|within, start_date_before|after|within   (services/filter_ops)
Several values of one parameter match any of them; different parameters must all match. The list drops an unknown
value and keeps the rest; the API parses strictly and answers 400 naming the parameter, with the 2.38.0 messages
for the old parameters (Unknown kind: x). Every id goes through ids.parse_id; every clause uses bound parameters.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import or_
from sqlalchemy.orm import Query, Session

from app import constants
from app.ids import parse_id
from app.models import Contract, today_utc
from app.register.services import filter_ops
from app.reporting.services import metrics

MAX_VALUES = 50
DUE_VALUES = ("overdue", "30", "60", "90")
OLD_PARAMS = ("q", "kind", "status", "owner", "due")
CHOICE_PARAMS = ("kind", "status", "owner", "due", "supplier")
NOT_PARAMS = tuple("not_" + name for name in CHOICE_PARAMS)
TEXT_FIELDS: dict[str, object] = {"name": Contract.name, "reference": Contract.reference}
CONTAINS_PARAMS = tuple(f"{stem}_contains" for stem in TEXT_FIELDS)
DATE_FIELDS: dict[str, object] = {"end_date": Contract.end_date, "start_date": Contract.start_date}
DATE_PARAMS = filter_ops.date_param_names(DATE_FIELDS)
PARAMS = (*OLD_PARAMS, "supplier", *NOT_PARAMS, *CONTAINS_PARAMS, *DATE_PARAMS)
API_PAGING_PARAMS = ("page", "limit")


class FilterError(ValueError):
    """A strict parse refused a parameter; the message names it and is safe to show."""


def is_filter_param(name: str) -> bool:
    return name in PARAMS


def unknown_params(params: object, extra: tuple[str, ...] = API_PAGING_PARAMS) -> list[str]:
    return [name for name in filter_ops.keys(params) if name not in PARAMS and name not in extra]


@dataclass(frozen=True)
class ContractFilter:
    q: str = ""
    chosen: tuple[tuple[str, tuple[str, ...]], ...] = ()      # (name, values) for CHOICE_PARAMS and NOT_PARAMS
    contains: tuple[tuple[str, tuple[str, ...]], ...] = ()
    dates: tuple[tuple[str, filter_ops.DateRange], ...] = ()

    def selected(self, name: str) -> tuple[str, ...]:
        return dict(self.chosen).get(name, ())

    def query_pairs(self) -> list[tuple[str, str]]:
        """Canonical order: q, kind, status, owner, due (the 2.38.0 order), then supplier and the 2.39.0 ones."""
        pairs = [("q", self.q)] if self.q else []
        for name in ("kind", "status", "owner", "due", "supplier", *NOT_PARAMS):
            pairs += [(name, value) for value in self.selected(name)]
        for stem, values in self.contains:
            pairs += [(f"{stem}_contains", value) for value in values]
        for stem, rng in self.dates:
            pairs += rng.pairs(stem)
        return pairs

    def __bool__(self) -> bool:
        return bool(self.query_pairs())


def _rank(options) -> dict[str, int]:
    return {key: i for i, key in enumerate(options)}


def parse(db: Session, params: object, strict: bool = False) -> ContractFilter:
    """The filter from a request's parameters; ``strict`` (API) raises FilterError naming the parameter."""
    kinds, statuses, dues = _rank(constants.CONTRACT_KINDS), _rank(constants.RENEWAL_STATUSES), _rank(DUE_VALUES)
    by_id = lambda value: parse_id(value) or 0  # noqa: E731
    rules = {
        "kind": (lambda v: v in constants.CONTRACT_KINDS, kinds.__getitem__),
        "status": (lambda v: v in constants.RENEWAL_STATUSES, statuses.__getitem__),
        "owner": (lambda v: parse_id(v) is not None, by_id),
        "due": (lambda v: v in DUE_VALUES, dues.__getitem__),
        "supplier": (lambda v: parse_id(v) is not None, by_id),
    }

    def pick(name: str, rule: str, old: bool) -> tuple[str, ...]:
        known, order = rules[rule]
        kept: list[str] = []
        for value in filter_ops.values(params, name):
            if not known(value):
                if strict:
                    # The 2.38.0 API answered "Unknown kind: <value>" in full; the new parameters cut the value.
                    raise FilterError(f"Unknown {name}: {value if old else value[:60]}")
                continue
            kept.append(value)
        if len(kept) > MAX_VALUES:
            if strict:
                raise FilterError(f"Too many values for {name} (at most {MAX_VALUES})")
            kept = kept[:MAX_VALUES]
        return tuple(sorted(kept, key=order))

    chosen: list[tuple[str, tuple[str, ...]]] = []
    for name in ("kind", "status", "owner", "due"):   # the 2.38.0 API's order
        chosen.append((name, pick(name, name, True)))
    chosen.append(("supplier", pick("supplier", "supplier", False)))
    for name in CHOICE_PARAMS:
        chosen.append(("not_" + name, pick("not_" + name, name, False)))
    try:
        contains = tuple((stem, values) for stem in TEXT_FIELDS
                         if (values := filter_ops.pick_text(params, f"{stem}_contains", strict, MAX_VALUES)))
        dates = tuple((stem, rng) for stem in DATE_FIELDS if (rng := filter_ops.pick_dates(params, stem, strict)))
    except filter_ops.FilterValueError as exc:
        raise FilterError(str(exc)) from None
    return ContractFilter(q=filter_ops.last(params, "q"), chosen=tuple((n, v) for n, v in chosen if v),
                          contains=contains, dates=dates)


def _due_clause(value: str, today: date):
    """3.14.0 (#576): the shared renewal definition (app/reporting/services/metrics.py), the same as Home's counts."""
    return metrics.renewal_clause(metrics.renewal_window(value), today)


def _is_clause(name: str, values: tuple[str, ...], today: date):
    if name == "kind":
        return Contract.kind.in_(values)
    if name == "status":
        return Contract.status.in_(values)
    if name == "owner":
        return Contract.owner_id.in_([parse_id(v) for v in values])
    if name == "supplier":
        return Contract.supplier_id.in_([parse_id(v) for v in values])
    if name == "due":
        return or_(*(_due_clause(v, today) for v in values))
    raise KeyError(name)


def apply(query: Query, flt: ContractFilter, today: date | None = None) -> Query:
    """``query`` (over Contract) narrowed by every chosen filter. Order and paging are the caller's."""
    day = today or today_utc()
    if flt.q:
        pattern = filter_ops.like_pattern(flt.q)
        query = query.filter(or_(Contract.name.ilike(pattern, escape="\\"),
                                 Contract.reference.ilike(pattern, escape="\\")))
    for name in CHOICE_PARAMS:
        if flt.selected(name):
            query = query.filter(_is_clause(name, flt.selected(name), day))
    for name in CHOICE_PARAMS:
        if flt.selected("not_" + name):
            query = query.filter(filter_ops.negate(_is_clause(name, flt.selected("not_" + name), day)))
    for stem, values in flt.contains:
        query = query.filter(filter_ops.contains_clause(TEXT_FIELDS[stem], values))
    for stem, rng in flt.dates:
        for clause in rng.clauses(DATE_FIELDS[stem], day):
            query = query.filter(clause)
    return query
