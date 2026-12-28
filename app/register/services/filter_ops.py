"""Shared pieces of the list filters (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 8 to 19).

The asset, contract and software request parsers build their operators from these, so "is not", "contains" and the
date operators mean the same thing on every list:
- negate(clause): the exact complement of an "is" clause, empty values included (SQL NOT COALESCE(clause, false)), so
  for any field and values the "is" list and the "is not" list together are the whole list, with no row in both.
- contains: a value is matched case-insensitively anywhere in the field, % _ and \\ taken literally; several values
  match any of them; 1 to MAX_TEXT characters a value after trimming.
- dates: <field>_before (earlier than that day), <field>_after (later than that day), <field>_within (from N days
  before today up to and including today, N from 1 to MAX_DAYS). A row with no date never matches. One value per
  parameter: strict parsing refuses two different values; lenient parsing takes the last and drops it when it is not
  valid. Days are ASCII YYYY-MM-DD and real calendar days.
Every clause uses bound parameters; column objects come from the callers' fixed tables, never from the request.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import false, func, not_, or_
from sqlalchemy.sql.elements import ColumnElement

from app.register.services.assets import like_pattern

MAX_TEXT = 100     # characters in one contains value
MAX_DAYS = 3650    # within the last N days
DATE_OPS = ("before", "after", "within")
_DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DAYS_RE = re.compile(r"[0-9]{1,4}")


class FilterValueError(ValueError):
    """A strict parse refused a value; the message names the parameter and is safe to show."""


def raw(params: object, name: str) -> list:
    """Every value of a parameter from Starlette QueryParams or a plain mapping (a value may be a list)."""
    getlist = getattr(params, "getlist", None)
    if callable(getlist):
        return list(getlist(name))
    getter = getattr(params, "get", None)
    value = getter(name) if callable(getter) else None
    if isinstance(value, (list, tuple)):
        return list(value)
    return [] if value is None else [value]


def values(params: object, name: str) -> list[str]:
    """Every non-blank value of a parameter, trimmed, duplicates dropped, order kept."""
    out: list[str] = []
    for value in raw(params, name):
        text = str(value if value is not None else "").strip()
        if text and text not in out:
            out.append(text)
    return out


def last(params: object, name: str) -> str:
    """The last value of a parameter, trimmed (QueryParams.get returns the last one)."""
    got = raw(params, name)
    return str(got[-1] if got and got[-1] is not None else "").strip()


def keys(params: object) -> list[str]:
    names = getattr(params, "keys", None)
    return [str(k) for k in names()] if callable(names) else []


def parse_day(text: str) -> date | None:
    """A real calendar day written YYYY-MM-DD in ASCII digits, or None."""
    if not isinstance(text, str) or not text.isascii() or not _DAY_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def parse_days(text: str) -> int | None:
    """A number of days from 1 to MAX_DAYS in ASCII digits, or None."""
    if not isinstance(text, str) or not text.isascii() or not _DAYS_RE.fullmatch(text):
        return None
    number = int(text)
    return number if 1 <= number <= MAX_DAYS else None


def negate(clause: ColumnElement[bool]) -> ColumnElement[bool]:
    """The rows the clause does not match, rows where it is unknown (NULL) included."""
    return not_(func.coalesce(clause, false()))


def contains_clause(column, needles: Sequence[str]) -> ColumnElement[bool]:
    """Any of the needles appears in the column, ignoring case, taken literally."""
    return or_(*(column.ilike(like_pattern(needle), escape="\\") for needle in needles))


def pick_text(params: object, name: str, strict: bool, max_values: int) -> tuple[str, ...]:
    """The contains values of one parameter, sorted as text (an order nobody can change)."""
    kept: list[str] = []
    for value in values(params, name):
        if len(value) > MAX_TEXT:
            if strict:
                raise FilterValueError(f"Too long a value for {name} (at most {MAX_TEXT} characters)")
            continue
        kept.append(value)
    if len(kept) > max_values:
        if strict:
            raise FilterValueError(f"Too many values for {name} (at most {max_values})")
        kept = kept[:max_values]
    return tuple(sorted(kept))


@dataclass(frozen=True)
class DateRange:
    """One date field's before, after and within-the-last-N-days, each optional."""

    before: date | None = None
    after: date | None = None
    within: int | None = None

    def __bool__(self) -> bool:
        return self.before is not None or self.after is not None or self.within is not None

    def pairs(self, prefix: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self.before is not None:
            out.append((f"{prefix}_before", self.before.isoformat()))
        if self.after is not None:
            out.append((f"{prefix}_after", self.after.isoformat()))
        if self.within is not None:
            out.append((f"{prefix}_within", str(self.within)))
        return out

    def clauses(self, column, today: date) -> list[ColumnElement[bool]]:
        out: list[ColumnElement[bool]] = []
        if self.before is not None:
            out.append(column < self.before)
        if self.after is not None:
            out.append(column > self.after)
        if self.within is not None:
            out.append(column >= today - timedelta(days=self.within))
            out.append(column <= today)
        return out


def _one(params: object, name: str, strict: bool) -> str:
    got = values(params, name)
    if len(got) > 1 and strict:
        raise FilterValueError(f"Only one value for {name}")
    for value in reversed(raw(params, name)):  # the last value that is not blank
        text = str(value if value is not None else "").strip()
        if text:
            return text
    return ""


def pick_dates(params: object, prefix: str, strict: bool) -> DateRange:
    """The before, after and within values of one date field (design call 11)."""
    before_text = _one(params, f"{prefix}_before", strict)
    after_text = _one(params, f"{prefix}_after", strict)
    within_text = _one(params, f"{prefix}_within", strict)
    before = parse_day(before_text) if before_text else None
    if before_text and before is None and strict:
        raise FilterValueError(f"Not a date for {prefix}_before: {before_text[:60]} (use YYYY-MM-DD)")
    after = parse_day(after_text) if after_text else None
    if after_text and after is None and strict:
        raise FilterValueError(f"Not a date for {prefix}_after: {after_text[:60]} (use YYYY-MM-DD)")
    within = parse_days(within_text) if within_text else None
    if within_text and within is None and strict:
        raise FilterValueError(f"Not a number of days for {prefix}_within: {within_text[:60]} (1 to {MAX_DAYS})")
    return DateRange(before, after, within)


def date_param_names(prefixes: Iterable[str]) -> tuple[str, ...]:
    return tuple(f"{p}_{op}" for p in prefixes for op in DATE_OPS)
