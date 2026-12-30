"""Access limited by tag (2.44.0, issue #82; docs/TAG-ACCESS-SPEC.md design calls 1 to 6). FINAL.

The one place that decides what a limited person sees:
- ``limit_for(db, user)``: the tag ids a person is limited to (their own limits and those of every team they are in),
  or None when they are not limited. Owners, Staff and anything that is not an active register user are never
  limited (Staff keep their own items, search_scope.LEVEL_OWN).
- ``install(db, user)`` puts that limit on a database session (``security.current_user`` and the API's token paths
  call it); from then on a ``do_orm_execute`` hook adds ``with_loader_criteria`` to every SELECT, UPDATE and DELETE:
  assets without one of the tags are left out, and so is every row of every table with a foreign key to assets.id
  whose asset is hidden. Those tables are read from the models (``asset_reference_columns``), so a new one is covered
  without anyone remembering.
- ``unlimited(db)``: a block that runs with no limit (asset tag numbering, uniqueness checks, rule evaluation).
- ``asset_clause(tag_ids)``: the SQL "this asset carries one of these tags", for the search access scope.
Background jobs open their own sessions and never carry a limit.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

from sqlalchemy import and_, event, or_, select
from sqlalchemy.orm import Session, with_loader_criteria

from app.db import Base
from app.models import AccessLimit, Asset, AssetTag, TeamMember, User

INFO_KEY = "asset_tag_limit"     # session.info: frozenset of tag ids while a limited person's request runs
INSTALLED_KEY = "asset_tag_limit_user"  # session.info: whose limit install() last worked out (None for nobody)
PAUSE_KEY = "asset_tag_limit_paused"
_ASSET_TAGS = AssetTag.__table__  # Core table: the criteria's own subquery is never filtered again


def limit_for(db: Session, user: object) -> frozenset[int] | None:
    """The tag ids ``user`` is limited to, or None when they are not limited (design calls 1, 14 and 15)."""
    if not isinstance(user, User) or user.id is None or not user.is_active:
        return None
    if user.role == "staff" or (user.role == "admin" and user.is_owner):
        return None
    return _limits_on(db, user.id)


def _limits_on(db: Session, user_id: int) -> frozenset[int] | None:
    with unlimited(db):
        teams = select(TeamMember.team_id).where(TeamMember.user_id == user_id)
        rows = db.scalars(select(AccessLimit.tag_id).where(
            or_(AccessLimit.user_id == user_id, AccessLimit.team_id.in_(teams)))).all()
    return frozenset(rows) or None


def limited_without_ownership(db: Session, owner: User) -> bool:
    """Would ``owner`` be limited by tag (through a team, say) if they were no longer an Owner? (#1005)"""
    return _limits_on(db, owner.id) is not None


def is_limited(db: Session, user: object) -> bool:
    return limit_for(db, user) is not None


def install(db: Session, user: object) -> frozenset[int] | None:
    """Put ``user``'s limit on ``db`` for the rest of the request; returns it. A person who is not limited clears
    any limit already there, so a session never carries someone else's."""
    tags = limit_for(db, user)
    if tags is None:
        db.info.pop(INFO_KEY, None)
    else:
        db.info[INFO_KEY] = tags
    db.info[INSTALLED_KEY] = getattr(user, "id", None)
    return tags


def installed_for(db: Session, user: object) -> tuple[bool, frozenset[int] | None]:
    """(True, limit) when install() already worked out ``user``'s limit on this session, else (False, None), so a
    request reads the limit once."""
    user_id = getattr(user, "id", None)
    if user_id is not None and db.info.get(INSTALLED_KEY) == user_id:
        return True, db.info.get(INFO_KEY)
    return False, None


def current(db: Session) -> frozenset[int] | None:
    """The limit on this session now (None when there is none or it is paused)."""
    if db.info.get(PAUSE_KEY):
        return None
    return db.info.get(INFO_KEY)


@contextmanager
def unlimited(db: Session) -> Iterator[Session]:
    """Run a block with no limit on ``db`` (design call 5), restoring the limit afterwards, nested safely.

    When a tag limit is installed on ``db``, clean restricted ORM instances newly loaded while unlimited are
    expunged from the identity map on outermost exit so a subsequent ``db.get()`` cannot return a hidden record
    from the session cache (#1072 / F065).
    """
    before = db.info.get(PAUSE_KEY, 0)
    db.info[PAUSE_KEY] = before + 1
    limited = before == 0 and db.info.get(INFO_KEY) is not None
    prior_keys = set(db.identity_map.keys()) if limited else None
    try:
        yield db
    finally:
        if before:
            db.info[PAUSE_KEY] = before
        else:
            db.info.pop(PAUSE_KEY, None)
            if limited and prior_keys is not None:
                restricted = (Asset, *asset_reference_columns().keys())
                dirty = db.new | db.dirty | db.deleted
                for key in list(db.identity_map.keys()):
                    if key in prior_keys:
                        continue
                    obj = db.identity_map.get(key)
                    if obj is not None and isinstance(obj, restricted) and obj not in dirty:
                        db.expunge(obj)


def visible_ids(tag_ids):
    """Subquery: the ids of assets carrying one of ``tag_ids`` (Core, so no criteria apply inside it)."""
    return select(_ASSET_TAGS.c.asset_id).where(_ASSET_TAGS.c.tag_id.in_(sorted(tag_ids)))


def asset_clause(tag_ids):
    """SQL: the asset carries one of ``tag_ids``. An untagged asset never matches (design call 3)."""
    return Asset.id.in_(visible_ids(tag_ids))


def limits_by_address(db: Session, addresses) -> dict[str, frozenset[int]]:
    """For alert emails (design call 18): the limit of every active register user whose address is among
    ``addresses``, keyed by the lower-cased address. Addresses of people who are not limited are left out."""
    wanted = sorted({str(a).strip().lower() for a in addresses if a})
    if not wanted:
        return {}
    found: dict[str, frozenset[int]] = {}
    with unlimited(db):
        from sqlalchemy import func

        for user in db.query(User).filter(func.lower(User.email).in_(wanted), User.is_active.is_(True)).all():
            limit = limit_for(db, user)
            if limit is not None:
                found[user.email.strip().lower()] = limit
    return found


def inactive_addresses(db: Session, addresses) -> set[str]:
    """#483: the lower-cased ``addresses`` that belong to a deactivated register user (and to no active one). A typed
    alert address must not keep receiving mail after its user is deactivated; an address no user has stays allowed."""
    wanted = sorted({str(a).strip().lower() for a in addresses if a})
    if not wanted:
        return set()
    from sqlalchemy import func

    with unlimited(db):
        rows = db.query(func.lower(User.email), User.is_active).filter(func.lower(User.email).in_(wanted)).all()
    active = {email for email, is_active in rows if is_active}
    return {email for email, is_active in rows if not is_active and email not in active}


def visible_among(db: Session, limit: frozenset[int], asset_ids) -> set[int]:
    """Which of ``asset_ids`` carry one of the ``limit`` tags."""
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return set()
    with unlimited(db):
        return set(db.scalars(select(_ASSET_TAGS.c.asset_id).where(_ASSET_TAGS.c.asset_id.in_(ids),
                                                                      _ASSET_TAGS.c.tag_id.in_(sorted(limit)))))


_REF_COLUMNS_CACHE: tuple[int, dict[type, list[str]]] | None = None


def asset_reference_columns() -> dict[type, list[str]]:
    """Every mapped class with a foreign key to assets.id, and the attribute names of those columns."""
    global _REF_COLUMNS_CACHE
    mappers = list(Base.registry.mappers)
    count = len(mappers)
    if _REF_COLUMNS_CACHE is not None and _REF_COLUMNS_CACHE[0] == count:
        return _REF_COLUMNS_CACHE[1]
    found: dict[type, list[str]] = {}
    for mapper in mappers:
        cls = mapper.class_
        if cls is Asset:
            continue
        for prop in mapper.column_attrs:
            for column in prop.columns:
                if any(fk.column.table.name == "assets" and fk.column.name == "id" for fk in column.foreign_keys):
                    found.setdefault(cls, []).append(prop.key)
    _REF_COLUMNS_CACHE = (count, found)
    return found


@lru_cache(maxsize=256)
def _cached_criteria(tag_ids: frozenset[int], mapper_count: int) -> tuple:  # noqa: ARG001
    ids = visible_ids(tag_ids)
    options = [with_loader_criteria(Asset, Asset.id.in_(ids), include_aliases=True, track_closure_variables=False)]
    for cls, keys in asset_reference_columns().items():
        clauses = []
        for key in keys:
            attribute = getattr(cls, key)
            nullable = attribute.property.columns[0].nullable
            clauses.append(or_(attribute.is_(None), attribute.in_(ids)) if nullable else attribute.in_(ids))
        options.append(with_loader_criteria(cls, and_(*clauses), include_aliases=True,
                                            track_closure_variables=False))
    return tuple(options)


def _criteria(tag_ids) -> tuple:
    return _cached_criteria(frozenset(tag_ids), len(Base.registry.mappers))


@event.listens_for(Session, "do_orm_execute")
def _limit_statement(state) -> None:
    tags = current(state.session)
    if tags is None or state.is_column_load:
        return
    if state.is_select or state.is_update or state.is_delete:
        state.statement = state.statement.options(*_criteria(tags))
