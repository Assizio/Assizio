"""Saved filters per person (2.22.0, FINAL; docs/SAVED-FILTERS-SPEC.md).

Each person can save the asset list's current filter, sort and direction under a name, and open it again.
Saved filters are private: nobody else lists, opens, renames or deletes them, admins included. They are views,
not register data, so they are not audit-logged.

Rules:
- The stored query holds only the shared filter parameters (services/asset_filters.is_filter_param: the simple
  parameters, subtype from 2.33.0, cf_<key>, seen_by, not_seen_by; any of them repeated) plus sort and dir, in
  canonical order. It is parsed strictly when saved: an unknown
  parameter or value is refused with a message. The list parses it leniently when opened, as for any link, so
  a filter that a later change made stale still opens.
- A name is 1 to MAX_NAME characters after trimming, unique per person ignoring case. Saving under a name the
  person already uses replaces that filter's query (``created`` is False).
- At most MAX_PER_PERSON filters per person. A blank filter (the whole list) cannot be saved.
- Every id from a request goes through ids.parse_id; a filter that is not the person's own is "not found".

Shared filters (2.43.0, migration 0031; docs/COVERAGE-GAPS-SPEC.md):
- A shared filter has no owner (``user_id`` None) and a fixed ``shared_key``. Migration 0031 creates the five in
  SHARED once, by key; nothing else creates or deletes one, so a rename never makes a second copy.
- Everyone who can open the asset list sees a shared filter, but only while both tools it names are switched on
  (``visible_shared``): with a tool off, every asset would look like a gap.
- Only admins rename one (``rename_shared``); its query never changes. The personal routes never reach a shared
  filter: ``get_own`` matches the person's own id only, and ``list_for`` lists only their own.
"""
from __future__ import annotations

from urllib.parse import urlencode

from sqlalchemy.orm import Session
from starlette.datastructures import QueryParams

from app.ids import parse_id
from app.models import Integration, SavedFilter, User, utcnow
from app.register.services import asset_filters, filter_values
from app.connectors.services import sightings
from app.register.services.search_scope import scope_for

MAX_PER_PERSON = 50
MAX_NAME = 100
MAX_QUERY = 1000
_ORDER_PARAMS = ("sort", "dir")
# The shared filters migration 0031 creates (key, first name, query); the migration keeps its own copy.
SHARED = (
    ("gap-vcenter-tenable", "vCenter machines not in Tenable", "seen_by=vcenter&not_seen_by=tenable"),
    ("gap-configmgr-tenable", "Configuration Manager devices not in Tenable", "seen_by=configmgr&not_seen_by=tenable"),
    ("gap-azure-defender", "Azure machines not in Defender", "seen_by=azure&not_seen_by=defender"),
    ("gap-intune-defender", "Intune devices not in Defender", "seen_by=intune&not_seen_by=defender"),
    ("gap-defender-tenable", "Defender devices not in Tenable", "seen_by=defender&not_seen_by=tenable"),
)


class SavedFilterError(ValueError):
    """A save was refused; the message is safe to show."""


def canonical_query(db: Session, raw: str, sort_fields: tuple[str, ...]) -> str:
    """The query string to store for ``raw`` (the list's query string), or SavedFilterError."""
    raw = str(raw or "").strip().lstrip("?")
    if len(raw) > MAX_QUERY:
        raise SavedFilterError(f"The filter is longer than {MAX_QUERY} characters.")
    params = QueryParams(raw)
    for name in params.keys():
        if not asset_filters.is_filter_param(name) and name not in _ORDER_PARAMS and name != "page":
            raise SavedFilterError(f"The filter has an unknown parameter: {name[:60]}")
    filter_params = QueryParams([(k, v) for k, v in params.multi_items() if k not in _ORDER_PARAMS and k != "page"])
    try:
        flt = asset_filters.parse(db, filter_params, strict=True)
    except asset_filters.FilterError as exc:
        raise SavedFilterError(f"The filter cannot be saved: {exc}") from None
    pairs = flt.query_pairs()
    sort = (params.get("sort") or "").strip()
    direction = (params.get("dir") or "").strip()
    if sort:
        if sort not in sort_fields:
            raise SavedFilterError(f"Unknown sort: {sort[:60]}")
        pairs.append(("sort", sort))
        if direction:
            if direction not in ("asc", "desc"):
                raise SavedFilterError(f"Unknown direction: {direction[:10]}")
            pairs.append(("dir", direction))
    if not flt:
        raise SavedFilterError("Choose at least one filter before saving.")
    query = urlencode(pairs)
    if len(query) > MAX_QUERY:
        raise SavedFilterError(f"The filter is longer than {MAX_QUERY} characters.")
    return query


def clean_name(raw: str) -> str:
    name = " ".join(str(raw or "").split())
    if not name:
        raise SavedFilterError("Give the filter a name.")
    if len(name) > MAX_NAME or len(name.lower()) > MAX_NAME:  # lower() can lengthen some letters (İ)
        raise SavedFilterError(f"The name must be at most {MAX_NAME} characters.")
    return name


def list_for(db: Session, user: User) -> list[SavedFilter]:
    """The person's saved filters by name."""
    return (db.query(SavedFilter).filter(SavedFilter.user_id == user.id)
            .order_by(SavedFilter.name_key, SavedFilter.id).all())


def save(db: Session, user: User, name: str, raw_query: str,
         sort_fields: tuple[str, ...]) -> tuple[SavedFilter, bool]:
    """Save or replace the person's filter under ``name``. Flushes; the caller commits."""
    name = clean_name(name)
    # #394: the same permitted step as the list, so a role that may not see people cannot save an owner filter.
    try:
        raw_query = urlencode(filter_values.permitted(
            "assets", QueryParams(str(raw_query or "").strip().lstrip("?")), scope_for(user), strict=True).multi_items())
    except filter_values.FilterRefused as exc:
        raise SavedFilterError(f"Choose a permitted field. {exc}") from None
    query = canonical_query(db, raw_query, sort_fields)
    key = name.lower()
    existing = (db.query(SavedFilter).filter(SavedFilter.user_id == user.id, SavedFilter.name_key == key)
                .with_for_update().one_or_none())
    now = utcnow()
    if existing is not None:
        existing.name, existing.query, existing.updated_at = name, query, now
        db.flush()
        return existing, False
    count = db.query(SavedFilter).filter(SavedFilter.user_id == user.id).count()
    if count >= MAX_PER_PERSON:
        raise SavedFilterError(f"You have {MAX_PER_PERSON} saved filters, the most allowed. Delete one first.")
    saved = SavedFilter(user_id=user.id, name=name, name_key=key, query=query, created_at=now, updated_at=now)
    db.add(saved)
    db.flush()
    return saved, True


def get_own(db: Session, user: User, raw_id: object) -> SavedFilter | None:
    """The person's own saved filter with this id, or None (also for someone else's)."""
    filter_id = parse_id(raw_id)
    if filter_id is None:
        return None
    saved = db.get(SavedFilter, filter_id)
    return saved if saved is not None and saved.user_id == user.id else None


def rename_own(db: Session, user: User, raw_id: object, name: str) -> SavedFilter:
    """Rename the person's own saved filter; its query stays unchanged. Flushes; caller commits."""
    saved = get_own(db, user, raw_id)
    if saved is None:
        raise SavedFilterError("Saved filter not found.")
    name = clean_name(name)
    key = name.lower()
    clash = (
        db.query(SavedFilter)
        .filter(SavedFilter.user_id == user.id, SavedFilter.name_key == key, SavedFilter.id != saved.id)
        .first()
    )
    if clash is not None:
        raise SavedFilterError("You already have a saved filter with that name.")
    saved.name, saved.name_key, saved.updated_at = name, key, utcnow()
    db.flush()
    return saved


def delete(db: Session, user: User, raw_id: object) -> SavedFilter | None:
    """Delete the person's own saved filter; returns it, or None when there is none to delete."""
    saved = get_own(db, user, raw_id)
    if saved is not None:
        db.delete(saved)
        db.flush()
    return saved


# ------------------------------------------------------------------ shared filters (2.43.0)
def list_shared(db: Session) -> list[SavedFilter]:
    """Every shared filter, by name."""
    return (db.query(SavedFilter).filter(SavedFilter.user_id.is_(None))
            .order_by(SavedFilter.name_key, SavedFilter.id).all())


def tools_of(saved: SavedFilter) -> set[str]:
    """The tools a filter's query names under seen_by and not_seen_by."""
    flt = sightings.parse_tools(QueryParams(saved.query or ""))
    return set(flt.seen) | set(flt.not_seen) | set(flt.seen_any)


def visible_shared(db: Session, company_id: int | None = None) -> list[SavedFilter]:
    """The shared filters whose every tool is switched on."""
    query = db.query(Integration.kind).filter(Integration.enabled.is_(True))
    if company_id is not None:
        query = query.filter(Integration.company_id == company_id)
    on = {kind for (kind,) in query}
    return [saved for saved in list_shared(db) if tools_of(saved) <= on]


def rename_shared(db: Session, user: User, raw_id: object, name: str) -> SavedFilter:
    """Rename a shared filter (admins only); the query and the key never change. Flushes; the caller commits."""
    if getattr(user, "role", None) != "admin":
        raise SavedFilterError("Only an admin can rename a shared filter.")
    filter_id = parse_id(raw_id)
    saved = db.get(SavedFilter, filter_id) if filter_id is not None else None
    if saved is None or saved.user_id is not None:
        raise SavedFilterError("That shared filter does not exist.")
    name = clean_name(name)
    key = name.lower()
    clash = (db.query(SavedFilter).filter(SavedFilter.user_id.is_(None), SavedFilter.name_key == key,
                                          SavedFilter.id != saved.id).first())
    if clash is not None:
        raise SavedFilterError("Another shared filter already has that name.")
    saved.name, saved.name_key, saved.updated_at = name, key, utcnow()
    db.flush()
    return saved
