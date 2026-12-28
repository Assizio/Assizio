"""The filter code of 2.38.0, kept unchanged for tests/test_filter_builder_golden.py (2.39.0).

app/register/services/asset_filters.py and the parts of app/connectors/services/sightings.py it calls, as tagged v2.38.0 (imports
made absolute), then the contracts and software requests query code of the same tag as plain functions.
Generated from the tag; do not edit.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session

from app import constants
from app.ids import parse_id
from app.models import Asset, today_utc
from app.register.services import assets as asset_service
from app.register.services import categories as category_service
from app.register.services import custom_fields


# ---- app/connectors/services/sightings.py at v2.38.0: the parts asset_filters calls ----
from collections.abc import Mapping as _Mapping
from datetime import timedelta
from sqlalchemy import ColumnElement, exists, select
from app.connectors.base import seen_within_days
from app.models import Integration, SourceRecord, utcnow

SEEN_PARAM = "seen_by"
NOT_SEEN_PARAM = "not_seen_by"
# Short names for page headings and filter labels (app/reporting/routes/reports.py keeps the same set).
TOOL_LABELS = {
    "defender": "Defender", "intune": "Intune", "tenable": "Tenable", "snow": "Snow", "vcenter": "vCenter",
    "configmgr": "Configuration Manager", "azure": "Azure",
}

def periods(db: Session) -> dict[str, int]:
    """Each connector kind's \"seen\" period in days (the default for a tool that is not set up)."""
    rows = db.query(Integration.kind, Integration.settings).all()
    stored = {kind: settings for kind, settings in rows}
    return {kind: seen_within_days(stored.get(kind)) for kind in constants.CONNECTOR_KINDS}


def cutoff(period_days: int, now: datetime | None = None) -> datetime:
    """The oldest last-listed time that still counts as seen for a period."""
    return (now or utcnow()) - timedelta(days=period_days)


# ------------------------------------------------------------------ filters
@dataclass(frozen=True)
class ToolFilter:
    """The tools an asset must be seen by, and the tools it must not be seen by."""

    seen: tuple[str, ...] = ()
    not_seen: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.seen or self.not_seen)

    def query_pairs(self) -> list[tuple[str, str]]:
        """The filter as repeated query-string pairs, for pager and export links."""
        return [(SEEN_PARAM, k) for k in self.seen] + [(NOT_SEEN_PARAM, k) for k in self.not_seen]

    def describe(self) -> str:
        """Plain words for the page, such as \"Seen by vCenter; not seen by Tenable\"."""
        parts = []
        if self.seen:
            parts.append("Seen by " + " and ".join(TOOL_LABELS[k] for k in self.seen))
        if self.not_seen:
            parts.append("not seen by " + " or ".join(TOOL_LABELS[k] for k in self.not_seen))
        text = "; ".join(parts)
        return text[:1].upper() + text[1:]


def _tool_values(params: object, name: str) -> list[str]:
    """Every value of a query parameter, from Starlette QueryParams or a plain mapping."""
    getlist = getattr(params, "getlist", None)
    if callable(getlist):
        raw = getlist(name)
    else:
        value = (params or {}).get(name) if isinstance(params, _Mapping) else None
        raw = value if isinstance(value, (list, tuple)) else ([] if value in (None, "") else [value])
    return [str(v).strip() for v in raw if str(v).strip()]


def parse_tools(params: object, strict: bool = False) -> ToolFilter:
    """The seen_by / not_seen_by filter from a request's parameters.

    Unknown tool names are dropped, or raise ValueError naming the parameter when ``strict`` (API).
    Duplicates go, and the order follows constants.CONNECTOR_KINDS.
    """
    chosen: dict[str, set[str]] = {}
    for name in (SEEN_PARAM, NOT_SEEN_PARAM):
        picked: set[str] = set()
        for value in _tool_values(params, name):
            if value in constants.CONNECTOR_KINDS:
                picked.add(value)
            elif strict:
                raise ValueError(f"Unknown {name}: {value[:40]}")
        chosen[name] = picked
    if strict and chosen[SEEN_PARAM] & chosen[NOT_SEEN_PARAM]:
        both = sorted(chosen[SEEN_PARAM] & chosen[NOT_SEEN_PARAM])[0]
        raise ValueError(f"{SEEN_PARAM} and {NOT_SEEN_PARAM} both name {both}")
    order = constants.CONNECTOR_KINDS
    return ToolFilter(seen=tuple(k for k in order if k in chosen[SEEN_PARAM]),
                      not_seen=tuple(k for k in order if k in chosen[NOT_SEEN_PARAM]))


def seen_clause(kind: str, since: datetime) -> ColumnElement[bool]:
    """True for assets with a record from ``kind``, not retired there, listed at or after ``since``."""
    return exists(
        select(SourceRecord.id).where(
            SourceRecord.asset_id == Asset.id,
            SourceRecord.source == kind,
            SourceRecord.retired_in_source.is_(False),
            SourceRecord.synced_at >= since,
        )
    )


def apply_tools(query: Query, flt: ToolFilter, db: Session, now: datetime | None = None) -> Query:
    """``query`` (over Asset) narrowed by the filter, each tool measured against its own period."""
    if not flt:
        return query
    now = now or utcnow()
    days = periods(db)
    for kind in flt.seen:
        query = query.filter(seen_clause(kind, cutoff(days[kind], now)))
    for kind in flt.not_seen:
        query = query.filter(~seen_clause(kind, cutoff(days[kind], now)))
    return query




class sightings:  # noqa: N801 - the name asset_filters uses
    SEEN_PARAM = SEEN_PARAM
    NOT_SEEN_PARAM = NOT_SEEN_PARAM
    ToolFilter = ToolFilter
    parse_tools = staticmethod(parse_tools)
    apply_tools = staticmethod(apply_tools)

CUSTOM_PREFIX = "cf_"
SIMPLE_PARAMS = ("q", "category", "subtype", "stage", "owner", "classification", "source", "department", "filter")
MULTI_PARAMS = SIMPLE_PARAMS[1:]
TOOL_PARAMS = (sightings.SEEN_PARAM, sightings.NOT_SEEN_PARAM)
MAX_VALUES = 50          # different values of one parameter
MAX_TEXT_CHOICES = 300   # values in use offered for subtype and department on the list page

# The AssetFilter attribute behind each repeatable parameter ("filter" is held as ``named``).
_ATTR = {"category": "category", "subtype": "subtype", "stage": "stage", "owner": "owner",
         "classification": "classification", "source": "source", "department": "department", "filter": "named"}


class FilterError(ValueError):
    """A strict parse refused a parameter; the message names it and is safe to show."""


def is_filter_param(name: str) -> bool:
    """True for every parameter the shared filter reads (what saved filters and alert lists may store)."""
    return name in SIMPLE_PARAMS or name in TOOL_PARAMS or name.startswith(CUSTOM_PREFIX)


@dataclass(frozen=True)
class AssetFilter:
    q: str = ""
    category: tuple[str, ...] = ()
    subtype: tuple[str, ...] = ()
    stage: tuple[str, ...] = ()
    owner: tuple[str, ...] = ()            # "none" and/or people's ids as text
    classification: tuple[str, ...] = ()
    source: tuple[str, ...] = ()
    department: tuple[str, ...] = ()
    named: tuple[str, ...] = ()            # the "filter" parameter
    custom: tuple[tuple[custom_fields.FieldInfo, tuple[str, ...]], ...] = ()
    tools: sightings.ToolFilter = field(default_factory=sightings.ToolFilter)

    def selected(self, name: str) -> tuple[str, ...]:
        """The chosen values of a repeatable parameter by its query-string name."""
        return getattr(self, _ATTR[name])

    def params(self) -> dict[str, object]:
        """Every simple parameter by its query-string name: q as text, the rest as tuples, for templates."""
        return {"q": self.q, **{name: self.selected(name) for name in MULTI_PARAMS}}

    def custom_params(self) -> dict[str, tuple[str, ...]]:
        return {CUSTOM_PREFIX + f.key: values for f, values in self.custom}

    def query_pairs(self) -> list[tuple[str, str]]:
        """Every chosen filter as query-string pairs in canonical order, for links and for storing."""
        pairs = [("q", self.q)] if self.q else []
        for name in MULTI_PARAMS:
            pairs += [(name, value) for value in self.selected(name)]
        for name, values in self.custom_params().items():
            pairs += [(name, value) for value in values]
        return pairs + self.tools.query_pairs()

    def __bool__(self) -> bool:
        return bool(self.query_pairs())


def _raw(params: object, name: str) -> list:
    getlist = getattr(params, "getlist", None)
    if callable(getlist):
        return list(getlist(name))
    getter = getattr(params, "get", None)
    value = getter(name) if callable(getter) else None
    if isinstance(value, (list, tuple)):
        return list(value)
    return [] if value is None else [value]


def _values(params: object, name: str) -> list[str]:
    """Every non-blank value of a parameter, trimmed, duplicates dropped, order kept."""
    out: list[str] = []
    for value in _raw(params, name):
        text = str(value if value is not None else "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _last(params: object, name: str) -> str:
    """The last value of a parameter, trimmed: the search text takes one value, and 2.32.3 read every parameter
    with QueryParams.get(), which returns the last one."""
    raw = _raw(params, name)
    return str(raw[-1] if raw and raw[-1] is not None else "").strip()


def _keys(params: object) -> list[str]:
    keys = getattr(params, "keys", None)
    return [str(k) for k in keys()] if callable(keys) else []


def custom_options(f: custom_fields.FieldInfo) -> list[tuple[str, str]]:
    """(value, label) a filterable custom field offers."""
    if f.type == "choice":
        return [(choice, choice) for choice in f.choices]
    if f.type == "yes_no_unknown":
        return list(constants.YES_NO_UNKNOWN.items())
    if f.type == "checkbox":
        return [("yes", "Ticked"), ("no", "Not ticked")]
    return []


def _owner_order(value: str) -> tuple[int, int]:
    return (0, 0) if value == "none" else (1, parse_id(value) or 0)


def parse(db: Session, params: object, strict: bool = False, today: date | None = None) -> AssetFilter:
    """The filter from a request's parameters. ``strict`` (API, saving) raises FilterError naming the parameter."""
    day = today or today_utc()

    def pick(name: str, known: Callable[[str], bool], order: Callable[[str], object]) -> tuple[str, ...]:
        kept: list[str] = []
        for value in _values(params, name):
            if not known(value):
                if strict:
                    raise FilterError(f"Unknown {name}: {value[:60]}")
                continue
            kept.append(value)
        if len(kept) > MAX_VALUES:
            if strict:
                raise FilterError(f"Too many values for {name} (at most {MAX_VALUES})")
            kept = kept[:MAX_VALUES]
        return tuple(sorted(kept, key=order))

    def named_known(value: str) -> bool:
        try:
            asset_service.filter_clause(value, day)
        except ValueError:
            return False
        return True

    registry = category_service.registry(db)
    stage_rank = {key: i for i, key in enumerate(constants.LIFECYCLE_STAGES)}
    source_rank = {key: i for i, key in enumerate(constants.SOURCES)}
    anything = lambda value: True  # noqa: E731 - free text, matched exactly, never refused
    text = lambda value: value  # noqa: E731

    # Strict parsing names the first bad parameter in the order 2.32.3 checked them: category, stage, owner,
    # source, filter, then custom fields, then the tools.
    category = pick("category", registry.is_known, text)
    stage = pick("stage", lambda value: value in constants.LIFECYCLE_STAGES, stage_rank.__getitem__)
    owner = pick("owner", lambda value: value == "none" or parse_id(value) is not None, _owner_order)
    source = pick("source", lambda value: value in constants.SOURCES, source_rank.__getitem__)
    named = pick("filter", named_known, text)
    custom: list[tuple[custom_fields.FieldInfo, tuple[str, ...]]] = []
    fields = {f.key: f for f in custom_fields.filterable_fields(db)}
    for name in _keys(params):
        if not name.startswith(CUSTOM_PREFIX) or not _values(params, name):
            continue
        f = fields.get(name[len(CUSTOM_PREFIX):])
        if f is None:
            if strict:
                raise FilterError(f"Unknown custom field: {name[:60]}")
            continue
        options = [value for value, _label in custom_options(f)]
        values = pick(name, lambda value, options=options: value in options, text)
        if values:
            custom.append((f, values))
    order = list(fields)
    custom.sort(key=lambda pair: order.index(pair[0].key))
    try:
        tools = sightings.parse_tools(params, strict=strict)
    except ValueError as exc:
        raise FilterError(str(exc)) from None
    return AssetFilter(q=_last(params, "q"), category=category, subtype=pick("subtype", anything, text), stage=stage,
                       owner=owner, classification=pick("classification", anything, text), source=source,
                       department=pick("department", anything, text), named=named, custom=tuple(custom), tools=tools)


def apply(query: Query, flt: AssetFilter, db: Session, today: date | None = None,
          now: datetime | None = None) -> Query:
    """``query`` (over Asset) narrowed by every chosen filter. Order and paging are the caller's."""
    day = today or today_utc()
    if flt.q:
        pattern = asset_service.like_pattern(flt.q)
        query = query.filter(or_(*(column.ilike(pattern, escape="\\") for column in (
            Asset.asset_tag, Asset.name, Asset.serial_number, Asset.hostname, Asset.manufacturer, Asset.model))))
    for column, values in ((Asset.category, flt.category), (Asset.subtype, flt.subtype),
                           (Asset.lifecycle_stage, flt.stage), (Asset.classification, flt.classification),
                           (Asset.source, flt.source), (Asset.department, flt.department)):
        if values:
            query = query.filter(column.in_(values))
    if flt.owner:
        either = []
        if "none" in flt.owner:
            either.append(and_(Asset.owner_id.is_(None), or_(Asset.owner_group.is_(None), Asset.owner_group == "")))
        ids = [parse_id(value) for value in flt.owner if value != "none"]
        if ids:
            either.append(Asset.owner_id.in_(ids))
        query = query.filter(or_(*either))
    if flt.named:
        query = query.filter(or_(*(asset_service.filter_clause(name, day) for name in flt.named)))
    for f, values in flt.custom:
        query = query.filter(or_(*(custom_fields.filter_clause(f, value) for value in values)))
    return sightings.apply_tools(query, flt.tools, db, now)


def asset_query(db: Session, flt: AssetFilter, today: date | None = None) -> Query:
    """Every asset matching ``flt``, ordered by tag: what the list, the export and the API start from."""
    return apply(db.query(Asset), flt, db, today).order_by(Asset.asset_tag.asc())


def from_mapping(db: Session, values: Mapping[str, object], strict: bool = False) -> AssetFilter:
    """parse() for a plain dict (the API's declared parameters, tests); a value may be a list."""
    return parse(db, {k: v for k, v in values.items() if v not in (None, "")}, strict=strict)


def text_choices(db: Session, column, chosen: tuple[str, ...] = (), extra: tuple[str, ...] = ()) -> list[str]:
    """Values offered for a free-text filter on the list page: those in use (at most MAX_TEXT_CHOICES), any
    ``extra`` suggestions and every chosen value, sorted, one statement."""
    rows = db.query(column).filter(column.isnot(None)).distinct().order_by(column).limit(MAX_TEXT_CHOICES).all()
    values = {value for (value,) in rows if value.strip()} | {v for v in extra if v} | set(chosen)
    return sorted(values, key=lambda value: (value.casefold(), value))


# ---- app/register/routes/contracts.py, app/platform/routes/api.py and app/collaboration/routes/requests.py at v2.38.0 (query code only) ----
# Kept as text and reproduced below as plain functions over a query-string mapping; the original source follows in
# the module's ORIGINAL_* constants so a reader can check the reproduction against it.
from datetime import timedelta as _td

from fastapi import HTTPException
from sqlalchemy import or_ as _or
from app.models import Contract, SoftwareRequest


def contract_list_query(db, params, today):
    """routes/contracts.contract_list at v2.38.0: the filtered query, before order and paging."""
    q, kind, status = params.get("q"), params.get("kind"), params.get("status")
    owner, due = params.get("owner"), params.get("due")
    query = db.query(Contract)
    needle = q.strip() if q and q.strip() else None
    if needle:
        pattern = asset_service.like_pattern(needle)
        query = query.filter(_or(Contract.name.ilike(pattern, escape="\\"), Contract.reference.ilike(pattern, escape="\\")))
    if kind and kind in constants.CONTRACT_KINDS:
        query = query.filter(Contract.kind == kind)
    if status and status in constants.RENEWAL_STATUSES:
        query = query.filter(Contract.status == status)
    if parse_id(owner):
        query = query.filter(Contract.owner_id == parse_id(owner))
    if due == "overdue":
        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date < today)
    elif due in ("30", "60", "90"):
        horizon = today + _td(days=int(due))
        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date >= today,
                             Contract.end_date <= horizon)
    return query


def contract_api_query(db, params, today):
    """routes/api._contract_query at v2.38.0 (raises HTTPException 400 as it did)."""
    q, kind, status = params.get("q"), params.get("kind"), params.get("status")
    owner, due = params.get("owner"), params.get("due")
    query = db.query(Contract)
    needle = q.strip() if q and q.strip() else None
    if needle:
        pattern = asset_service.like_pattern(needle)
        query = query.filter(_or(Contract.name.ilike(pattern, escape="\\"), Contract.reference.ilike(pattern, escape="\\")))
    if kind:
        if kind not in constants.CONTRACT_KINDS:
            raise HTTPException(status_code=400, detail=f"Unknown kind: {kind}")
        query = query.filter(Contract.kind == kind)
    if status:
        if status not in constants.RENEWAL_STATUSES:
            raise HTTPException(status_code=400, detail=f"Unknown status: {status}")
        query = query.filter(Contract.status == status)
    if owner:
        if parse_id(owner) is not None:
            query = query.filter(Contract.owner_id == parse_id(owner))
        else:
            raise HTTPException(status_code=400, detail=f"Unknown owner: {owner}")
    if due == "overdue":
        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date < today)
    elif due in ("30", "60", "90"):
        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date >= today,
                             Contract.end_date <= today + _td(days=int(due)))
    elif due:
        raise HTTPException(status_code=400, detail=f"Unknown due: {due}")
    return query


def request_list_query(db, params):
    """routes/requests.list_requests at v2.38.0: the filtered query, before order and paging."""
    q, decision, application_type = params.get("q"), params.get("decision"), params.get("application_type")
    query = db.query(SoftwareRequest)
    needle = (q or "").strip()
    if needle:
        pattern = asset_service.like_pattern(needle)
        query = query.filter(_or(SoftwareRequest.application_name.ilike(pattern, escape="\\"),
                                 SoftwareRequest.fs_ticket.ilike(pattern, escape="\\"),
                                 SoftwareRequest.requester_email.ilike(pattern, escape="\\")))
    if decision and decision in constants.REQUEST_DECISIONS:
        query = query.filter(SoftwareRequest.decision == decision)
    if application_type and application_type in constants.APPLICATION_TYPES:
        query = query.filter(SoftwareRequest.application_type == application_type)
    return query


ORIGINAL_CONTRACT_LIST = '@router.get("/contracts")\ndef contract_list(\n    request: Request,\n    q: str | None = None,\n    kind: str | None = None,\n    status: str | None = None,\n    owner: str | None = None,\n    due: str | None = None,\n    page: str = "1",\n    db: Session = Depends(get_db),\n    user: User = Depends(user_dep("viewer")),\n) -> Response:\n    today = today_utc()\n    # Each row shows its supplier and owner: load them in two queries, not one per row.\n    query = db.query(Contract).options(selectinload(Contract.supplier), selectinload(Contract.owner))\n\n    needle = q.strip() if q and q.strip() else None\n    if needle:\n        pattern = like_pattern(needle)\n        query = query.filter(\n            or_(\n                Contract.name.ilike(pattern, escape="\\\\"),\n                Contract.reference.ilike(pattern, escape="\\\\"),\n            )\n        )\n    if kind and kind in constants.CONTRACT_KINDS:\n        query = query.filter(Contract.kind == kind)\n    if status and status in constants.RENEWAL_STATUSES:\n        query = query.filter(Contract.status == status)\n    if parse_id(owner):\n        query = query.filter(Contract.owner_id == parse_id(owner))\n    # "due" means a renewal still needs action: open statuses only, matching the\n    # dashboard tiles and /renewals.\n    if due == "overdue":\n        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date < today)\n    elif due in ("30", "60", "90"):\n        horizon = today + timedelta(days=int(due))\n        query = query.filter(\n            Contract.status.in_(constants.OPEN_RENEWAL_STATUSES),\n            Contract.end_date >= today,\n            Contract.end_date <= horizon,\n        )\n\n    query = query.order_by(Contract.end_date.asc().nulls_last(), Contract.name.asc(), Contract.id.asc())\n\n    total = query.count()\n    try:\n        page_number = max(1, int(page))\n    except (TypeError, ValueError):\n        page_number = 1\n    pages = max(1, ceil(total / PER_PAGE))\n    page_number = min(page_number, pages)\n    items = query.offset((page_number - 1) * PER_PAGE).limit(PER_PAGE).all()\n\n    params = {\n        "q": q or "",\n        "kind": kind or "",\n        "status": status or "",\n        "owner": owner or "",\n        "due": due or "",\n    }\n\n    def pager_url(target: int) -> str:\n        merged = {key: value for key, value in params.items() if value}\n        merged["page"] = str(target)\n        return "/contracts?" + urlencode(merged)\n\n    users = _all_users(db)\n\n    return render(\n        request,\n        "contracts_list.html",\n        nav="contracts",\n        contracts=items,\n        total=total,\n        page=page_number,\n        pages=pages,\n        prev_url=pager_url(page_number - 1) if page_number > 1 else None,\n        next_url=pager_url(page_number + 1) if page_number < pages else None,\n        **params,\n        users=users,\n        due_options=DUE_OPTIONS,\n        **_contract_chips(params, users),\n    )\n\n\n'
ORIGINAL_CONTRACT_API = 'def _contract_query(\n    db: Session,\n    q: str | None,\n    kind: str | None,\n    status: str | None,\n    owner: str | None,\n    due: str | None,\n) -> ORMQuery:\n    """Contract list query; unknown filter values raise 400 naming the parameter (item 15)."""\n    query = db.query(Contract)\n    needle = q.strip() if q and q.strip() else None\n    if needle:\n        pattern = asset_service.like_pattern(needle)\n        query = query.filter(\n            or_(\n                Contract.name.ilike(pattern, escape="\\\\"),\n                Contract.reference.ilike(pattern, escape="\\\\"),\n            )\n        )\n    if kind:\n        if kind not in constants.CONTRACT_KINDS:\n            raise HTTPException(status_code=400, detail=f"Unknown kind: {kind}")\n        query = query.filter(Contract.kind == kind)\n    if status:\n        if status not in constants.RENEWAL_STATUSES:\n            raise HTTPException(status_code=400, detail=f"Unknown status: {status}")\n        query = query.filter(Contract.status == status)\n    if owner:\n        if parse_id(owner) is not None:  # 2.12.0: an id past PostgreSQL\'s integer range is a 400\n            query = query.filter(Contract.owner_id == parse_id(owner))\n        else:\n            raise HTTPException(status_code=400, detail=f"Unknown owner: {owner}")\n    # Same meaning as the /contracts page: open renewals only.\n    today = today_utc()\n    if due == "overdue":\n        query = query.filter(Contract.status.in_(constants.OPEN_RENEWAL_STATUSES), Contract.end_date < today)\n    elif due in ("30", "60", "90"):\n        query = query.filter(\n            Contract.status.in_(constants.OPEN_RENEWAL_STATUSES),\n            Contract.end_date >= today,\n            Contract.end_date <= today + timedelta(days=int(due)),\n        )\n    elif due:\n        raise HTTPException(status_code=400, detail=f"Unknown due: {due}")\n    # The rows render supplier, owner and asset links: load them in fixed queries, not per row.\n    query = query.options(\n        selectinload(Contract.supplier),\n        selectinload(Contract.owner),\n        selectinload(Contract.asset_links),\n    )\n    return query.order_by(Contract.end_date.asc().nulls_last(), Contract.name.asc())\n\n\n'
ORIGINAL_REQUEST_LIST = '@router.get("/requests")\ndef list_requests(\n    request: Request,\n    page: str = "1",\n    db: Session = Depends(get_db),\n    user: User = Depends(user_dep("viewer")),\n):\n    q = request.query_params.get("q")\n    decision = request.query_params.get("decision")\n    application_type = request.query_params.get("application_type")\n\n    query = db.query(SoftwareRequest)\n    needle = (q or "").strip()\n    if needle:\n        pattern = asset_service.like_pattern(needle)\n        query = query.filter(\n            or_(\n                SoftwareRequest.application_name.ilike(pattern, escape="\\\\"),\n                SoftwareRequest.fs_ticket.ilike(pattern, escape="\\\\"),\n                SoftwareRequest.requester_email.ilike(pattern, escape="\\\\"),\n            )\n        )\n    if decision and decision in constants.REQUEST_DECISIONS:\n        query = query.filter(SoftwareRequest.decision == decision)\n    if application_type and application_type in constants.APPLICATION_TYPES:\n        query = query.filter(SoftwareRequest.application_type == application_type)\n    query = query.order_by(SoftwareRequest.decision_date.desc(), SoftwareRequest.id.desc())\n\n    total = query.count()\n    pages = max(1, ceil(total / PER_PAGE))\n    try:\n        page_number = int(page)\n    except ValueError:\n        page_number = 1\n    page = min(max(1, page_number), pages)\n    # The list rows show the linked asset and review outcomes: load them in fixed queries.\n    requests_ = (\n        query.options(selectinload(SoftwareRequest.reviews), selectinload(SoftwareRequest.asset))\n        .offset((page - 1) * PER_PAGE)\n        .limit(PER_PAGE)\n        .all()\n    )\n\n    params = {key: value for key, value in {"q": q, "decision": decision, "application_type": application_type}.items() if value}\n\n    def pager_url(target_page: int) -> str:\n        return "/requests?" + urlencode({**params, "page": target_page})\n\n    return render(\n        request,\n        "requests_list.html",\n        nav="requests",\n        requests=requests_,\n        q=q or "",\n        decision=decision or "",\n        application_type=application_type or "",\n        page=page,\n        pages=pages,\n        total=total,\n        prev_url=pager_url(page - 1) if page > 1 else None,\n        next_url=pager_url(page + 1) if page < pages else None,\n        **_request_chips(q or "", decision or "", application_type or ""),\n    )\n\n\n'
