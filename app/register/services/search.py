"""Search that finds everything (2.37.0, FINAL): matching, ranking and grouping, always through the access scope.

Rules (2 Dec 2026, issue #84; design calls in docs/SEARCH-SPEC.md):
- Every query goes through app/register/services/search_scope.py: ``scope.restrict(kind, query)`` for the rows and
  ``scope.fields(kind)`` for the fields matched against. Nothing here reads a table any other way, and a scope that
  refuses a kind costs no query for it.
- The query is trimmed, spaces collapsed, quotes, backslashes and control characters dropped, cut at MAX_QUERY
  characters and MAX_WORDS words. Shorter than MIN_QUERY characters finds nothing.
- A record matches when every word is found in the fields the person can see: as part of a word (ILIKE, `%` and `_`
  literal) or, for words of FUZZY_MIN letters or more, as a close spelling (pg_trgm word_similarity >= THRESHOLD).
- Order: every word found as typed first, then word_similarity of the whole query, then label, then id.
- Speed: migration 0027 indexes INDEXED_TEXT per table (GIN, gin_trgm_ops). Each query first matches that indexed
  text (ILIKE, and `<%` with pg_trgm.word_similarity_threshold set a little under THRESHOLD for the transaction), then
  checks the words against the visible fields, which are always a part of the indexed text. One statement per kind,
  one row more than shown to say whether there are more, plus set_config and the switched-on custom fields.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import ColumnClause, ColumnElement, Text, and_, case, cast, func, literal, literal_column, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.models import Asset, Contract, LicenceProduct, Location, SoftwareRequest, Supplier, Team, User
from app.register.services import custom_fields, search_scope
from app.register.services.search_scope import SearchScope

KINDS = search_scope.KINDS  # display order: assets, people, teams, contracts, suppliers, software requests, locations,
# licences
KIND_LABELS = {
    "asset": "Assets",
    "person": "People",
    "team": "Teams",
    "contract": "Contracts",
    "supplier": "Suppliers",
    "request": "Software requests",
    "location": "Locations",
    "licence": "Microsoft 365 licences",
}
MAX_QUERY = 100
MAX_WORDS = 8
MIN_QUERY = 2
FUZZY_MIN = 4
THRESHOLD = 0.5
INDEX_THRESHOLD = 0.45  # the indexed step lets a little more through; the visible fields decide at THRESHOLD
PALETTE_LIMIT = 5
PAGE_GROUP_LIMIT = 10
PAGE_SIZE = 50
CUSTOM_TEXT_TYPES = ("text", "long_text", "url", "date", "yes_no_unknown", "choice", "number")

MODELS: dict[str, type[Any]] = {"asset": Asset, "person": User, "team": Team, "contract": Contract, "supplier": Supplier,
          "request": SoftwareRequest, "location": Location, "licence": LicenceProduct}
TABLES = {"asset": "assets", "person": "users", "team": "teams", "contract": "contracts", "supplier": "suppliers",
          "request": "software_requests", "location": "locations", "licence": "licence_products"}
_JSON_LISTS = {"tags", "mac_addresses", "ip_addresses", "certifications"}
_FULL_FIELDS = {"asset": search_scope.ASSET_FIELDS, "person": search_scope.PERSON_FIELDS,
                "team": search_scope.TEAM_FIELDS, "contract": search_scope.CONTRACT_FIELDS,
                "supplier": search_scope.SUPPLIER_FIELDS, "request": search_scope.REQUEST_FIELDS,
                "location": search_scope.LOCATION_FIELDS, "licence": search_scope.LICENCE_FIELDS}


def _part(name: str, prefix: str = "") -> str:
    """The SQL text of one field inside the indexed text (unqualified, as in the index; ``prefix`` qualifies it)."""
    if name in _JSON_LISTS:
        return f"coalesce(jsonb_path_query_array({prefix}{name}::jsonb, '$[*]')::text, '')"
    if name in ("details", "custom"):
        return f"coalesce(jsonb_path_query_array({prefix}attributes::jsonb -> '{name}', '$.*')::text, '')"
    return f"coalesce({prefix}{name}, '')"


def _text(names: tuple[str, ...]) -> str:
    return "lower(" + " || ' ' || ".join(_part(n) for n in names) + ")"


# The indexed expression per kind: migrations 0027 and 0028 (licences) hold the same text
# (tests/test_search_migration.py compares them).
INDEXED_TEXT = {kind: _text(names) for kind, names in _FULL_FIELDS.items()}

_STRIP = re.compile(r'["\\\x00-\x1f\x7f]')


def words(q: object) -> tuple[str, list[str]]:
    """(the query as searched, its words in lower case). No words when it is shorter than MIN_QUERY."""
    text = " ".join(_STRIP.sub(" ", str(q or "")).split())[:MAX_QUERY].strip()
    if len(text) < MIN_QUERY:
        return text, []
    return text, text.lower().split()[:MAX_WORDS]


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@dataclass(frozen=True)
class Hit:
    kind: str
    id: int | str
    label: str
    detail: str
    href: str


@dataclass
class Group:
    kind: str
    label: str
    hits: list[Hit] = field(default_factory=list)
    more: bool = False
    total: int = 0


@dataclass
class Results:
    query: str
    groups: list[Group] = field(default_factory=list)

    @property
    def count(self) -> int:
        return sum(len(g.hits) for g in self.groups)


def _visible(kind: str, names: tuple[str, ...], custom_keys: list[str]):
    """The fields the person can see, as one lower-cased text, in INDEXED_TEXT's order (a part of it)."""
    model = MODELS[kind]
    parts: list[ColumnElement[Any]] = []
    for name in names:
        if name == "custom":
            attrs = cast(model.attributes, JSONB)
            parts += [func.coalesce(attrs["custom"][key].astext, "") for key in custom_keys]
        elif name in _JSON_LISTS or name == "details":
            parts.append(literal_column(_part(name, f"{TABLES[kind]}.")))
        else:
            parts.append(func.coalesce(getattr(model, name), ""))
    if not parts:
        return literal("", type_=Text)
    return func.lower(func.concat_ws(" ", *parts))


def _columns(kind: str):
    if kind == "asset":
        return Asset.name, (Asset.asset_tag, Asset.hostname)
    if kind == "person":
        return User.display_name, (User.email,)
    if kind == "team":
        return Team.name, ()
    if kind == "contract":
        return Contract.name, (Contract.reference,)
    if kind == "supplier":
        return Supplier.name, (Supplier.country,)
    if kind == "request":
        return SoftwareRequest.application_name, (SoftwareRequest.fs_ticket,)
    if kind == "licence":
        return func.coalesce(func.nullif(LicenceProduct.product_name, ""), LicenceProduct.sku_part_number), \
            (LicenceProduct.sku_part_number,)
    return Location.name, (Location.kind,)


def _hit(kind: str, scope: SearchScope, row) -> Hit | None:
    """One result. Record links come from the scope (record_href, #251), so a result never links to a page its
    reader cannot open; a row with no such page is left out (None)."""
    ident, label = row[0], row[1] or ""
    extra = list(row[2:])
    if kind == "asset" and scope.level == search_scope.LEVEL_OWN:  # Staff see neither the host name nor the page
        return Hit(kind, ident, label, extra[0] or "", "/my-assets")
    if kind == "location":
        return Hit(kind, ident, label, extra[0] or "", "/locations?" + urlencode({"q": label}))
    href = scope.record_href(kind, ident)
    if href is None:
        return None
    if kind == "asset":
        tag, host = extra
        return Hit(kind, ident, label, ", ".join(p for p in (tag, host) if p), href)
    if kind == "team":
        return Hit(kind, ident, label, "", href)
    return Hit(kind, ident, label, extra[0] or "", href)


def _search_kind(db: Session, scope: SearchScope, kind: str, text: str, wds: list[str], custom_keys: list[str],
                 limit: int, offset: int) -> Group:
    model = MODELS[kind]
    indexed: ColumnClause[Any] = literal_column(INDEXED_TEXT[kind])
    visible = _visible(kind, scope.fields(kind), custom_keys)
    label, details = _columns(kind)
    conditions, as_typed = [], []
    for word in wds:
        pattern = _like(word)
        first: ColumnElement[bool] = indexed.ilike(pattern, escape="\\")
        second: ColumnElement[bool] = visible.ilike(pattern, escape="\\")
        as_typed.append(second)
        if len(word) >= FUZZY_MIN:
            first = or_(first, literal(word, type_=Text).op("<%")(indexed))
            second = or_(second, func.word_similarity(literal(word, type_=Text), visible) >= THRESHOLD)
        conditions += [first, second]
    query = scope.restrict(kind, db.query(model.id, label, *details)).filter(*conditions)
    if kind == "licence":  # only the listed tenants, as the licences pages show (narrows only; 2.47.0)
        from app.m365.services import licences

        query = query.filter(LicenceProduct.tenant_id.in_(licences.tenants(db)))
        if not scope.every_company:
            from app.m365.services import listing_guard

            query = query.filter(listing_guard.tenant(db, scope, LicenceProduct.tenant_id))
    if kind in ("person", "contract"):
        query = query.filter(scope.company_clause(model.company_id))
    if kind == "request":
        linked = SoftwareRequest.asset_id.in_(select(Asset.id).where(scope.asset_clause()))
        query = query.filter(linked if scope.tag_limit is not None else or_(SoftwareRequest.asset_id.is_(None), linked))
    query = query.add_columns(func.count().over())
    rows = (query.order_by(case((and_(*as_typed), 0), else_=1),
                           func.word_similarity(literal(text, type_=Text), visible).desc(),
                           label.asc(), model.id.asc())
            .offset(offset).limit(limit + 1).all())
    hits = [hit for hit in (_hit(kind, scope, row[:-1]) for row in rows[:limit]) if hit is not None]
    return Group(kind, KIND_LABELS[kind], hits, len(rows) > limit, rows[0][-1] if rows else 0)


def run(db: Session, scope: SearchScope, q: object, kinds: tuple[str, ...] | None = None,
        limit: int = PAGE_GROUP_LIMIT, offset: int = 0) -> Results:
    """Search every kind ``scope`` allows (or those of ``kinds`` it allows), ``limit`` hits per kind after
    ``offset``. Groups come in KINDS order and only for kinds that found something."""
    text, wds = words(q)
    results = Results(text)
    chosen = [k for k in scope.kinds() if kinds is None or k in kinds]
    if not wds or not chosen:
        return results
    db.execute(select(func.set_config("pg_trgm.word_similarity_threshold", str(INDEX_THRESHOLD), True)))
    custom_keys: list[str] = []
    if "asset" in chosen and "custom" in scope.fields("asset"):
        custom_keys = [f.key for f in custom_fields.active_fields(db) if f.type in CUSTOM_TEXT_TYPES]
    for kind in chosen:
        group = _search_kind(db, scope, kind, text, wds, custom_keys, max(1, limit), max(0, offset))
        if group.hits:
            results.groups.append(group)
    return results


def page_href(text: str, kind: str | None = None, page: int = 1) -> str:
    """The results page for ``text`` (one kind, one page)."""
    params: dict[str, str] = {"q": text}
    if kind:
        params["type"] = kind
    if page > 1:
        params["page"] = str(page)
    return "/search?" + urlencode(params)
