"""Shared metric definitions (3.14.0, #576 "Share metric definitions across counts, lists, exports and the API";
docs/METRICS-SPEC.md). FINAL.

One place decides who is in each counted population, so a count, the list it opens, the CSV export of that list and
the API can never disagree about it. Before 3.14.0 "active asset", "renewal overdue" and "renewal due" were each
written out two or three times (Home, the sidebar badge, the contract list filter, email alerts), and nothing but
care kept them equal.

What lives here:
- ``active_clause()``: an active asset is one whose lifecycle stage is not in ``constants.INACTIVE_STAGES``.
  ``ACTIVE_STAGES`` is the same population as list parameters (``stage=`` repeated), for links.
- ``asset_condition(name, today)``: the named asset conditions behind the list's ``filter=`` parameter and Home's
  counts (no owner, unclassified, the deadline windows, discovered, stale). ``asset_clause()`` adds "active".
  ``app/register/services/assets.filter_clause`` is this, plus ``shared_serial``.
- ``deadline_window_clause(column, days, today)``: an active asset whose date is on or before today + days, past
  dates included. Home's "next expiries" table and email alert lists use it.
- ``renewal_clause(window, today)``: an open contract (``constants.OPEN_RENEWAL_STATUSES``) that has ended
  ("overdue") or ends within ``window`` days from today, both ends included. The contract list's ``due=`` filter,
  Home and the sidebar badge use it. ``renewal_window_clause()`` is the window with overdue included (Home's
  renewals table, the renewal calendar).
- ``coverage_gap_clause(seen, not_seen, periods, now)``: seen by one tool and not by another, each tool measured
  against its own period (services/sightings). The coverage gap grid and the list's ``seen_by``/``not_seen_by``
  filters use it.
- ``METRICS``: the catalogue of Home's standard counts. Each names its record type, population, time basis,
  exclusions, unit, the list address that shows the same records, and the clause. ``counts()`` works out every
  count in one statement per record type, through the viewer's session (the tag limit hook,
  app/platform/services/access.py, narrows it exactly as it narrows the list). ``member_ids()`` gives the records.
- ``INTENTIONAL_DIFFERENCES``: populations that look alike but differ on purpose. tests/test_metric_agreement.py
  checks the shared metrics agree across surfaces; tests/test_metric_differences.py checks these stay different.

Every clause binds its values as parameters; nothing from a request reaches SQL text.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

from sqlalchemy import ColumnElement, and_, func, or_, true
from sqlalchemy.orm import Session

from app import constants
from app.connectors.services import sightings
from app.models import Asset, Contract

ASSET = "asset"
CONTRACT = "contract"

# The lifecycle stages that count as active, in LIFECYCLE_STAGES order: the list parameters for "active".
ACTIVE_STAGES: tuple[str, ...] = tuple(key for key in constants.LIFECYCLE_STAGES if key not in constants.INACTIVE_STAGES)

# The dated deadlines on an asset, by the stem the named conditions use.
DEADLINE_COLUMNS: dict[str, object] = {
    "warranty": Asset.warranty_end,
    "support": Asset.support_end,
    "eol": Asset.end_of_life,
    "review": Asset.next_review,
}
# Named condition -> (deadline stem, "overdue" or "due").
_DEADLINE_CONDITIONS: dict[str, tuple[str, str]] = {
    "warranty_expired": ("warranty", "overdue"), "warranty_due": ("warranty", "due"),
    "support_expired": ("support", "overdue"), "support_due": ("support", "due"),
    "eol_passed": ("eol", "overdue"), "eol_due": ("eol", "due"),
    "review_overdue": ("review", "overdue"), "review_due": ("review", "due"),
}
# Every named condition, in the order the list's filter menu has always offered them.
ASSET_CONDITIONS: tuple[str, ...] = ("no_owner", "unclassified", *_DEADLINE_CONDITIONS, "discovered", "stale")

RENEWAL_OVERDUE = "overdue"


# ------------------------------------------------------------------ active assets
def active_clause() -> ColumnElement[bool]:
    """An active asset: its lifecycle stage is not retired, disposed or lost or stolen."""
    return Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES)


def is_active(stage: str | None) -> bool:
    """``active_clause`` for one stage held in Python (trends, labels, record pages)."""
    return stage not in constants.INACTIVE_STAGES


def active_query_pairs() -> list[tuple[str, str]]:
    """List parameters for the active population: every active stage, repeated ``stage=``."""
    return [("stage", key) for key in ACTIVE_STAGES]


# ------------------------------------------------------------------ outstanding work (asset deadlines)
def due_horizon(today: date, days: int = constants.WARNING_DAYS) -> date:
    return today + timedelta(days=days)


def stale_cutoff(today: date) -> datetime:
    """The start of the day STALE_DAYS before today: a discovered asset last seen before it is stale."""
    return datetime.combine(today - timedelta(days=constants.STALE_DAYS), time.min)


def deadline_condition(stem: str, window: str, today: date) -> ColumnElement[bool]:
    """``overdue``: the date is before today. ``due``: from today to today + WARNING_DAYS, both included."""
    column = DEADLINE_COLUMNS[stem]
    if window == "overdue":
        return column < today
    if window == "due":
        return column.between(today, due_horizon(today))
    raise ValueError(window)


def asset_condition(name: str, today: date) -> ColumnElement[bool]:
    """The named condition alone (no lifecycle rule). ValueError for a name it does not know."""
    if name == "no_owner":
        return Asset.owner_id.is_(None) & or_(Asset.owner_group.is_(None), Asset.owner_group == "")
    if name == "unclassified":
        return or_(Asset.classification.is_(None), Asset.classification == "")
    if name in _DEADLINE_CONDITIONS:
        return deadline_condition(*_DEADLINE_CONDITIONS[name], today)
    if name == "discovered":
        return Asset.discovered.is_(True)
    if name == "stale":
        return (Asset.source != "manual") & Asset.last_seen.isnot(None) & (Asset.last_seen < stale_cutoff(today))
    raise ValueError(name)


def asset_clause(name: str, today: date) -> ColumnElement[bool]:
    """An active asset meeting the named condition: what ``/assets?filter=<name>`` lists and Home counts."""
    return active_clause() & asset_condition(name, today)


def deadline_window_clause(column, days: int, today: date) -> ColumnElement[bool]:
    """An active asset whose ``column`` date is on or before today + ``days``, past dates included.

    Home's next expiries table and email alert lists. It differs from the ``*_due`` conditions on purpose: those
    start at today, this keeps what has already passed in view (INTENTIONAL_DIFFERENCES)."""
    return and_(active_clause(), column.isnot(None), column <= today + timedelta(days=days))


# ------------------------------------------------------------------ outstanding work (contract renewals)
def open_renewal_clause() -> ColumnElement[bool]:
    return Contract.status.in_(constants.OPEN_RENEWAL_STATUSES)


def renewal_window(value: str) -> str | int:
    """A ``due=`` value as a window: "overdue" or a whole number of days. ValueError for anything else."""
    if value == RENEWAL_OVERDUE:
        return RENEWAL_OVERDUE
    if value.isdigit():
        return int(value)
    raise ValueError(value)


def renewal_clause(window: str | int, today: date) -> ColumnElement[bool]:
    """An open contract that has ended (``"overdue"``), or ends from today to today + ``window`` days."""
    if window == RENEWAL_OVERDUE:
        return and_(open_renewal_clause(), Contract.end_date.isnot(None), Contract.end_date < today)
    if isinstance(window, int) and not isinstance(window, bool) and window >= 0:
        return and_(open_renewal_clause(), Contract.end_date.isnot(None), Contract.end_date >= today,
                    Contract.end_date <= today + timedelta(days=window))
    raise ValueError(window)


def renewal_window_clause(days: int, today: date) -> ColumnElement[bool]:
    """An open contract ending on or before today + ``days``, overdue included (Home's table, the calendar)."""
    return and_(open_renewal_clause(), Contract.end_date.isnot(None), Contract.end_date <= today + timedelta(days=days))


# ------------------------------------------------------------------ coverage
def coverage_gap_clause(seen: str, not_seen: str, periods: Mapping[str, int], now: datetime) -> ColumnElement[bool]:
    """Seen by ``seen`` and not by ``not_seen``, each within its own period (services/sightings). Every lifecycle
    stage counts: the same population as ``/assets?seen_by=<seen>&not_seen_by=<not_seen>``."""
    return and_(sightings.seen_clause(seen, sightings.cutoff(periods[seen], now)),
                ~sightings.seen_clause(not_seen, sightings.cutoff(periods[not_seen], now)))


# ------------------------------------------------------------------ the catalogue
@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    record: str                      # ASSET or CONTRACT
    population: str                  # who is counted, in plain words
    time_basis: str                  # which date the window is measured on, and against what
    exclusions: str                  # who is left out
    unit: str                        # what one counts as
    params: tuple[tuple[str, str], ...]   # the list parameters that show the same records
    clause: Callable[[date], ColumnElement[bool]]

    @property
    def path(self) -> str:
        return "/assets" if self.record == ASSET else "/contracts"

    @property
    def href(self) -> str:
        """The list that shows exactly the counted records (the same filter, for the same viewer and day)."""
        return f"{self.path}?{urlencode(self.params)}" if self.params else self.path

    @property
    def query(self) -> str:
        return urlencode(self.params)


_ASSET_UNIT = "assets (one per asset record, whatever the number of conditions or sightings it meets)"
_CONTRACT_UNIT = "contracts (one per contract record)"
_INACTIVE = "retired, disposed and lost or stolen assets"


def _named(key: str, label: str, name: str, population: str, time_basis: str, exclusions: str = _INACTIVE) -> Metric:
    return Metric(key, label, ASSET, population, time_basis, exclusions, _ASSET_UNIT, (("filter", name),),
                  lambda today, name=name: asset_clause(name, today))


def _deadline(key: str, label: str, name: str, what: str) -> Metric:
    stem, window = _DEADLINE_CONDITIONS[name]
    if window == "overdue":
        basis = f"the {what} date is before today (the register's day, UTC)"
        population = f"Active assets whose {what} date has passed."
    else:
        basis = (f"the {what} date is from today to today + {constants.WARNING_DAYS} days, both included "
                 "(the register's day, UTC)")
        population = f"Active assets whose {what} date falls within the warning window."
    return _named(key, label, name, population, basis, f"{_INACTIVE}; assets with no {what} date")


def _renewal(key: str, label: str, window: str | int) -> Metric:
    if window == RENEWAL_OVERDUE:
        population = "Open contracts (upcoming or in review) whose end date has passed."
        basis = "the end date is before today (the register's day, UTC)"
    else:
        population = "Open contracts (upcoming or in review) ending within the warning window."
        basis = f"the end date is from today to today + {window} days, both included (the register's day, UTC)"
    return Metric(key, label, CONTRACT, population, basis,
                  "renewed, ended, cancelled and other closed contracts; contracts with no end date",
                  _CONTRACT_UNIT, (("due", str(window)),), lambda today, window=window: renewal_clause(window, today))


METRICS: dict[str, Metric] = {m.key: m for m in (
    Metric("total", "Total assets", ASSET, "Every asset record the viewer may see, in any lifecycle stage.",
           "none (a count of records as they stand now)", "nothing but what the viewer may not see",
           _ASSET_UNIT, (), lambda today: true()),
    Metric("active", "Active assets", ASSET, "Assets in a lifecycle stage that is not inactive.",
           "none (the current lifecycle stage)", _INACTIVE, _ASSET_UNIT,
           tuple(active_query_pairs()), lambda today: active_clause()),
    _named("no_owner", "No owner", "no_owner", "Active assets with neither an owner nor an owning team.",
           "none (the current owner)"),
    _named("unclassified", "Unclassified", "unclassified", "Active assets with a blank classification.",
           "none (the current classification)"),
    _deadline("warranty_expired", "Warranty expired", "warranty_expired", "warranty end"),
    _deadline("warranty_due", "Warranty due", "warranty_due", "warranty end"),
    _deadline("support_expired", "Support expired", "support_expired", "support end"),
    _deadline("support_due", "Support due", "support_due", "support end"),
    _deadline("eol_passed", "End of life passed", "eol_passed", "end of life"),
    _deadline("eol_due", "End of life due", "eol_due", "end of life"),
    _deadline("review_overdue", "Review overdue", "review_overdue", "next review"),
    _deadline("review_due", "Review due", "review_due", "next review"),
    _named("discovered_untriaged", "Discovered, untriaged", "discovered",
           "Active assets a connector found that nobody has triaged yet.", "none (the current flag)"),
    _named("stale", "Stale (not seen)", "stale",
           "Active assets from a connector that no connector has reported recently.",
           f"last seen before the start of the day {constants.STALE_DAYS} days before today (UTC)",
           f"{_INACTIVE}; assets entered by hand; assets never seen"),
    _renewal("renewals_overdue", "Renewals overdue", RENEWAL_OVERDUE),
    _renewal("renewals_due", "Renewals due", constants.WARNING_DAYS),
)}

ASSET_METRICS: tuple[str, ...] = tuple(key for key, m in METRICS.items() if m.record == ASSET)
CONTRACT_METRICS: tuple[str, ...] = tuple(key for key, m in METRICS.items() if m.record == CONTRACT)
# The record type behind each kind of metric, as the report engine's viewer names them (Viewer.types).
VIEWER_TYPES = {ASSET: "assets", CONTRACT: "contracts"}


def counts(db: Session, today: date, keys: Iterable[str] | None = None, *, scope=None) -> dict[str, int]:
    """Each metric's count in one statement per record type, through ``db`` (so within the viewer's tag limit)."""
    wanted = list(METRICS) if keys is None else [key for key in METRICS if key in set(keys)]
    out: dict[str, int] = {}
    for record, model in ((ASSET, Asset), (CONTRACT, Contract)):
        chosen = [key for key in wanted if METRICS[key].record == record]
        if not chosen:
            continue
        query = db.query(*(func.count(model.id).filter(METRICS[key].clause(today)).label(key) for key in chosen))
        if scope is not None:
            query = query.filter(scope.asset_clause() if record == ASSET else Contract.company_id == scope.company_id)
        row = query.one()
        out.update({key: int(row[i] or 0) for i, key in enumerate(chosen)})
    return {key: out[key] for key in wanted}


def member_ids(db: Session, key: str, today: date) -> set[int]:
    """The ids of the records ``key`` counts, through ``db``: the membership behind its count."""
    metric = METRICS[key]
    model = Asset if metric.record == ASSET else Contract
    return set(db.scalars(db.query(model.id).filter(metric.clause(today)).statement).all())


def allowed_keys(types: Iterable[str] | None) -> tuple[str, ...]:
    """The metrics a viewer with these record types may see (None: every metric)."""
    if types is None:
        return tuple(METRICS)
    have = set(types)
    return tuple(key for key, m in METRICS.items() if VIEWER_TYPES[m.record] in have)


# ------------------------------------------------------------------ populations that differ on purpose
@dataclass(frozen=True)
class Difference:
    first: str
    second: str
    why: str


INTENTIONAL_DIFFERENCES: tuple[Difference, ...] = (
    Difference("warranty_due, support_due, eol_due", "Home's next expiries table and email alert lists",
               "The counts start at today; the table and alerts use deadline_window_clause, which keeps dates that "
               "have already passed in view so nothing overdue drops out of a reminder."),
    Difference("renewals_due", "Home's renewals table and the renewal calendar",
               "The count starts at today; the table and calendar use renewal_window_clause, overdue included."),
    Difference("coverage gap grid and /assets?seen_by=A&not_seen_by=B", "coverage policy notifications",
               "The grid and the list count assets in every lifecycle stage; policy notifications alert only on active "
               "Review Now assets, respect dated policy exceptions and grace periods, and withhold conclusions when "
               "connector evidence is stale or incomplete."),
    Difference("coverage gap grid (inventory sightings)", "agent coverage report and the Devices missing Defender "
               "count (device activity)",
               "Sightings judge each tool against its own period from its records' sync time; device activity looks "
               f"only at devices, leaves out planned as well as inactive assets, and uses the last time a tool saw the "
               f"device, against {constants.STALE_DAYS} days for every tool."),
    Difference("by_stage breakdown", "active",
               "The stage breakdown counts every stage, inactive ones included; the category and classification "
               "breakdowns count active assets only."),
)
