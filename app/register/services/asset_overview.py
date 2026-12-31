"""The asset Overview's two layouts (DDR-025): Summary and Timeline, chosen by each person.

Everything here is built from fields and rules the asset page already loads; nothing queries the database.

- ``choose_layout``: the layout to show and whether to remember it. ``?layout=`` wins and is remembered for this
  browser in the ``asset_layout`` cookie, as theme and density are remembered; otherwise the cookie; otherwise
  Summary.
- ``summary``: the sentences under the title, as parts of plain text and people (shown as links where allowed).
- ``attention``: the rows of Needs attention / What needs doing, each problem or warning with at most one action.
- ``life``: the asset's dated events, evenly spaced, each gap labelled with its length (``gap_label``).
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from app import constants

LAYOUTS = ("summary", "timeline")
DEFAULT_LAYOUT = "summary"
COOKIE = "asset_layout"
COOKIE_MAX_AGE = 400 * 24 * 3600  # the longest lifetime browsers keep


def choose_layout(query: str | None, cookie: str | None) -> tuple[str, bool]:
    """(layout, remember): ``remember`` is True when the query names a layout that differs from the cookie."""
    if query in LAYOUTS:
        return query, query != cookie
    return (cookie if cookie in LAYOUTS else DEFAULT_LAYOUT), False


def safe_next(value: str | None, fallback: str = "/") -> str:
    """A same-site path to return to after saving the choice: never another host."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or "\n" in value or "\r" in value:
        return fallback
    return value[:500]


# ---------------------------------------------------------------------------------------------------- summary
@dataclass(frozen=True)
class Part:
    text: str
    person_id: int | None = None  # shown as a link to the person's page when the viewer may open it


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def summary(asset, kind_label: str, checkout_name: str | None = None) -> list[list[Part]]:
    """Two short sentences: what the asset is and where, then who owns and looks after it."""
    kind = (asset.subtype or kind_label or "asset").strip()
    if sum(c.isupper() for c in kind) <= 1:  # keep "VM host" and "SAN" as written
        kind = kind.lower()
    first = [Part(asset.name), Part(f" is {_article(kind)} {kind}")]
    if asset.location is not None:
        first.append(Part(f" at {asset.location.name}"))
    first.append(Part("."))
    second: list[Part] = []
    if asset.owner is not None:
        second += [Part("Owned by "), Part(asset.owner.display_name or asset.owner.email, asset.owner.id)]
        team = (asset.owner_group or asset.department or "").strip()
        if team:
            second.append(Part(f" ({team})"))
    elif (asset.owner_group or "").strip():
        second.append(Part(f"Owned by the {asset.owner_group.strip()} team"))
    else:
        second.append(Part("No owner is recorded"))
    if asset.custodian is not None:
        second += [Part(" and looked after by "), Part(asset.custodian.display_name or asset.custodian.email,
                                                         asset.custodian.id)]
    if checkout_name:
        second.append(Part(f"; checked out to {checkout_name}"))
    second.append(Part("."))
    return [first, second]


# -------------------------------------------------------------------------------------------------- attention
@dataclass(frozen=True)
class Row:
    tone: str  # bad (a problem) or warn (a warning)
    text: str
    action: str = ""
    href: str = ""


def attention(asset, sentences: Sequence, suggestion_rows: Iterable[tuple[str, str]],
              missing: tuple[str, str] | None, *, can_edit: bool, can_confirm: bool) -> list[Row]:
    """Problems first, then warnings, each with one action where the page has one.

    ``sentences`` are services/verdict.asset_verdict's (keyed by rule); ``suggestion_rows`` are (sentence, check);
    ``missing`` is (sentence, stock-take link or "")."""
    base = f"/assets/{asset.id}"
    actions = {
        "critical": ("See vulnerabilities", f"{base}#vulnerabilities"),
        "unseen": ("See discovery", f"{base}?tab=discovery"),
        "review": ("Confirm", f"{base}#owner-confirmation") if can_confirm else ("", ""),
        "owner": ("Set an owner", f"{base}/edit") if can_edit else ("", ""),
        "lost": ("Edit", f"{base}/edit") if can_edit else ("", ""),
    }
    rows = [Row(s.tone, s.text, *actions.get(s.key, ("", ""))) for s in sentences if s.tone in ("bad", "warn")]
    rows += [Row("warn", text, "See the suggestion", f"/suggestions?check={check}") for text, check in suggestion_rows]
    if missing is not None:
        text, href = missing
        rows.append(Row("warn", text, "See historical count" if href else "", href))
    return sorted(rows, key=lambda r: r.tone != "bad")  # stable: problems first, each group in rule order


# ------------------------------------------------------------------------------------------------------- life
@dataclass(frozen=True)
class Event:
    label: str
    when: date | None  # None: an open end ("End of life, not set")
    tone: str  # past, warn, today, future, open
    note: str = ""
    gap: str = ""  # the length of the span to the next event ("30 days"); "" for the last
    span: str = ""  # that span's style: past, warn or future


def gap_label(start: date, end: date) -> str:
    days = (end - start).days
    if days < 0:
        days = -days
    if days <= 92:  # up to about three months reads best in days
        return "1 day" if days == 1 else f"{days} days"
    months = round(days / 30.44)
    if months < 24:
        return f"{months} months"
    years = round(days / 365.25)
    return f"{years} years"


def _relative(when: date, today: date) -> str:
    if when == today:
        return "today"
    gap = gap_label(when, today) if when < today else gap_label(today, when)
    return f"{gap} ago" if when < today else f"in {gap}"


def life(asset, today: date, fmt: Callable[[date], str], *, compact: bool = False) -> list[Event]:
    """The asset's dated events in order, with Today, and an open End of life for an active asset without one."""
    active = asset.lifecycle_stage not in constants.INACTIVE_STAGES
    dated: list[tuple[date, int, str, str, str]] = []  # (when, order, label, kind, note)

    def add(when, order, past_label, future_label, kind="plain", note=""):
        if when is not None:
            dated.append((when, order, past_label if when <= today else future_label, kind, note))

    add(asset.purchase_date, 0, "Purchased", "Purchase")
    add(asset.deployed_date, 1, "Deployed", "Deploys")
    add(asset.last_reviewed, 2, "Last reviewed", "Last reviewed")
    add(asset.warranty_end, 3, "Warranty ended", "Warranty ends", "ends")
    add(asset.support_end, 4, "Support ended", "Support ends", "ends")
    add(asset.end_of_life, 5, "End of life", "End of life", "ends")
    add(asset.disposal_date, 6, "Disposed", "Disposal")
    if active:
        add(asset.next_review, 7, "Review was due", "Next review", "review")
    if compact:  # a tile: the start, what has ended, today and the next thing ahead
        start = min(dated, default=None)
        keep = [e for e in dated if e is start or (e[3] == "ends" and e[0] <= today)]
        ahead = sorted(e for e in dated if e[0] > today)
        dated = keep + ahead[:1]
    dated.append((today, 98, "Today", "today", ""))
    dated.sort(key=lambda e: (e[0], e[1]))
    ended = False
    events: list[tuple[str, date | None, str, str]] = []
    for when, _, label, kind, _note in dated:
        if kind == "today":
            tone = "today"
        elif when > today:
            tone = "future"
        elif kind == "ends":
            tone = "warn"
        else:
            tone = "past"
        note = "" if kind == "today" else _relative(when, today)
        events.append((label, when, tone, note))
    if active and asset.end_of_life is None and asset.disposal_date is None:
        events.append(("End of life", None, "open", "Not set"))
    out: list[Event] = []
    for i, (label, when, tone, note) in enumerate(events):
        if tone == "warn":
            ended = True
        if i + 1 < len(events):
            nxt = events[i + 1][1]
            gap = gap_label(when, nxt) if when is not None and nxt is not None else "not planned"
            if nxt is None or nxt > today:
                span = "future"
            else:
                span = "warn" if ended else "past"
        else:
            gap = span = ""
        out.append(Event(label, when, tone, note, gap, span))
    return out


def life_answer(asset, today: date, stages: Mapping[str, str]) -> str:
    """The life tile's short answer: the stage, and whether support or the warranty has ended."""
    stage = stages.get(asset.lifecycle_stage, asset.lifecycle_stage)
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        return stage
    if asset.support_end is not None and asset.support_end < today:
        return f"{stage}, past support"
    if asset.warranty_end is not None and asset.warranty_end < today:
        return f"{stage}, out of warranty"
    return stage
