"""Software request list filters (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 7 to 19, 16 for requests).

Parameters:
  q                   text in the application name, the ticket or the requester's email (% and _ literal); one value
  decision            constants.REQUEST_DECISIONS keys
  application_type    constants.APPLICATION_TYPES keys
  not_decision, not_application_type            "is not": the exact complement, empty values included
  application_name_contains, requester_email_contains   part of the field, ignoring case
  decision_date_before|after|within             (services/filter_ops)
Several values of one parameter match any of them; different parameters must all match. The list drops an unknown
value and keeps the rest (there is no API for requests). Every clause uses bound parameters.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlalchemy import or_
from sqlalchemy.orm import Query, Session

from app import constants
from app.models import SoftwareRequest, today_utc
from app.register.services import filter_ops

MAX_VALUES = 50
OLD_PARAMS = ("q", "decision", "application_type")
CHOICE_PARAMS = ("decision", "application_type")
NOT_PARAMS = tuple("not_" + name for name in CHOICE_PARAMS)
TEXT_FIELDS: dict[str, object] = {"application_name": SoftwareRequest.application_name,
                                  "requester_email": SoftwareRequest.requester_email}
CONTAINS_PARAMS = tuple(f"{stem}_contains" for stem in TEXT_FIELDS)
DATE_FIELDS: dict[str, object] = {"decision_date": SoftwareRequest.decision_date}
DATE_PARAMS = filter_ops.date_param_names(DATE_FIELDS)
PARAMS = (*OLD_PARAMS, *NOT_PARAMS, *CONTAINS_PARAMS, *DATE_PARAMS)
_OPTIONS = {"decision": constants.REQUEST_DECISIONS, "application_type": constants.APPLICATION_TYPES}
_COLUMNS = {"decision": SoftwareRequest.decision, "application_type": SoftwareRequest.application_type}


class FilterError(ValueError):
    """A strict parse refused a parameter; the message names it and is safe to show."""


def is_filter_param(name: str) -> bool:
    return name in PARAMS


@dataclass(frozen=True)
class RequestFilter:
    q: str = ""
    chosen: tuple[tuple[str, tuple[str, ...]], ...] = ()
    contains: tuple[tuple[str, tuple[str, ...]], ...] = ()
    dates: tuple[tuple[str, filter_ops.DateRange], ...] = ()

    def selected(self, name: str) -> tuple[str, ...]:
        return dict(self.chosen).get(name, ())

    def query_pairs(self) -> list[tuple[str, str]]:
        """Canonical order: q, decision, application_type (the 2.38.0 order), then the 2.39.0 ones."""
        pairs = [("q", self.q)] if self.q else []
        for name in (*CHOICE_PARAMS, *NOT_PARAMS):
            pairs += [(name, value) for value in self.selected(name)]
        for stem, values in self.contains:
            pairs += [(f"{stem}_contains", value) for value in values]
        for stem, rng in self.dates:
            pairs += rng.pairs(stem)
        return pairs

    def __bool__(self) -> bool:
        return bool(self.query_pairs())


def parse(db: Session, params: object, strict: bool = False) -> RequestFilter:
    def pick(name: str, rule: str) -> tuple[str, ...]:
        options = _OPTIONS[rule]
        rank = {key: i for i, key in enumerate(options)}
        kept: list[str] = []
        for value in filter_ops.values(params, name):
            if value not in options:
                if strict:
                    raise FilterError(f"Unknown {name}: {value[:60]}")
                continue
            kept.append(value)
        if len(kept) > MAX_VALUES:
            if strict:
                raise FilterError(f"Too many values for {name} (at most {MAX_VALUES})")
            kept = kept[:MAX_VALUES]
        return tuple(sorted(kept, key=rank.__getitem__))

    chosen = [(name, pick(name, name)) for name in CHOICE_PARAMS]
    chosen += [("not_" + name, pick("not_" + name, name)) for name in CHOICE_PARAMS]
    try:
        contains = tuple((stem, values) for stem in TEXT_FIELDS
                         if (values := filter_ops.pick_text(params, f"{stem}_contains", strict, MAX_VALUES)))
        dates = tuple((stem, rng) for stem in DATE_FIELDS if (rng := filter_ops.pick_dates(params, stem, strict)))
    except filter_ops.FilterValueError as exc:
        raise FilterError(str(exc)) from None
    return RequestFilter(q=filter_ops.last(params, "q"), chosen=tuple((n, v) for n, v in chosen if v),
                         contains=contains, dates=dates)


def apply(query: Query, flt: RequestFilter, today: date | None = None) -> Query:
    """``query`` (over SoftwareRequest) narrowed by every chosen filter. Order and paging are the caller's."""
    day = today or today_utc()
    if flt.q:
        pattern = filter_ops.like_pattern(flt.q)
        query = query.filter(or_(SoftwareRequest.application_name.ilike(pattern, escape="\\"),
                                 SoftwareRequest.fs_ticket.ilike(pattern, escape="\\"),
                                 SoftwareRequest.requester_email.ilike(pattern, escape="\\")))
    for name in CHOICE_PARAMS:
        if flt.selected(name):
            query = query.filter(_COLUMNS[name].in_(flt.selected(name)))
    for name in CHOICE_PARAMS:
        if flt.selected("not_" + name):
            query = query.filter(filter_ops.negate(_COLUMNS[name].in_(flt.selected("not_" + name))))
    for stem, values in flt.contains:
        query = query.filter(filter_ops.contains_clause(TEXT_FIELDS[stem], values))
    for stem, rng in flt.dates:
        for clause in rng.clauses(DATE_FIELDS[stem], day):
            query = query.filter(clause)
    return query
