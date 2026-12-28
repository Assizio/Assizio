"""Links for the list pages' filter bar (2.25.0): applied filters as chips, each with a link that drops it.

The filter bar is a plain GET form, so every chip's remove button is an ordinary link to the same list with that
one filter left out, and "Clear all" is a link with every filter left out. Nothing here filters anything: each
list's route still parses and applies its own parameters, under the same names as before, so saved filters,
export links and the alert list's hand-back keep working. Values only go into query strings through urlencode.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlencode

Pairs = list[tuple[str, str]]


@dataclass(frozen=True)
class Chip:
    """One applied filter: what it is, the chosen value in words, and the link that removes it."""

    label: str
    value: str
    remove_href: str


def pairs_of(params: Mapping[str, object] | Iterable[tuple[str, object]] | None) -> Pairs:
    """Query-string pairs from a dict or a list of pairs, blank values left out, order kept."""
    if params is None:
        return []
    items = params.items() if isinstance(params, Mapping) else params
    out: Pairs = []
    for key, value in items:
        text = "" if value is None else str(value).strip()
        if text:
            out.append((str(key), text))
    return out


def list_url(path: str, params=None, drop: str | tuple[str, str] | None = None, keep: Iterable[str] | None = None) -> str:
    """``path`` with ``params`` as its query string.

    ``drop`` leaves out one parameter: a name drops every value of it, a (name, value) pair drops that one pair
    (a repeated parameter such as seen_by keeps its other values). ``keep`` limits the pairs to those names.
    """
    pairs = pairs_of(params)
    if keep is not None:
        names = set(keep)
        pairs = [(k, v) for k, v in pairs if k in names]
    if isinstance(drop, tuple):
        pairs = [p for p in pairs if p != drop]
    elif drop:
        pairs = [(k, v) for k, v in pairs if k != drop]
    return path + ("?" + urlencode(pairs) if pairs else "")


def chips(path: str, params, labels: Mapping[str, str], value_label=None, skip: Iterable[str] = ("q",)) -> list[Chip]:
    """A chip for each applied filter in ``params`` whose name is in ``labels``, in the order given.

    ``value_label(name, value)`` turns a stored value into words (a stage key into its label); without it, or
    when it returns nothing, the value itself is shown. Names in ``skip`` (the search text, which stays in its
    own field) get no chip. Every other pair, sort and direction included, stays in each remove link.
    """
    skipped = set(skip)
    out: list[Chip] = []
    for name, value in pairs_of(params):
        if name in skipped or name not in labels:
            continue
        shown = (value_label(name, value) if value_label else None) or value
        out.append(Chip(labels[name], str(shown), list_url(path, params, drop=(name, value))))
    return out
