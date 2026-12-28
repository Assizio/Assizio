"""Dashboards (2.48.0, FINAL; docs/REPORTS-DASHBOARDS-SPEC.md, design calls 19 to 23).

Home shows the viewer's own copy if they made one, else the organisation's default, else the ready-made Overview.
Any change a person makes is saved as their own copy of what they see; Reset deletes it. Only Admins change the default
(the route decides), and changing it never changes anyone's copy. Tiles are data, read through ``clean``; whether the
viewer may see a tile is decided on every render by ``tile_access``, so a tile whose report or saved filter was deleted
or is not theirs to see shows nothing but "This tile is not available to you".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.models import Dashboard, ListView, Report, SavedFilter, TeamMember, utcnow
from app.platform.services import audit

MAX_TILES = 24
SIZES = ("normal", "wide")
KINDS = ("figure", "attention", "expiring", "renewals", "trend", "report", "filter", "list_view", "breakdowns")
REPORT_SHOWS = ("figure", "table", "chart")
# #278 (3.1.0): Home's breakdown tables, one or all three.
BREAKDOWNS = ("all", "category", "stage", "classification")
# Today's Home counts (routes/dashboard._TILES keys) and the two security counts.
FIGURE_KEYS = ("total", "active", "no_owner", "unclassified", "warranty_expired", "warranty_due", "support_expired",
               "support_due", "eol_passed", "eol_due", "review_overdue", "review_due", "discovered_untriaged", "stale",
               "renewals_overdue", "renewals_due", "missing_defender_now", "unapproved_software")
CONTRACT_FIGURES = ("renewals_overdue", "renewals_due")
UNAVAILABLE = "This tile is not available to you"


def _tile(kind: str, size: str = "normal", **kw) -> dict:
    return {"kind": kind, "size": size, **kw}


# Ready-made dashboards (design call 23). A report tile names a ready-made report by its template key; it becomes the
# report's id when the dashboard is started from, and is left out if that report was deleted.
READY: dict[str, tuple[str, list[dict]]] = {
    # Overview is today's Home: Needs attention, every count in Home's order, the next expiries and renewals.
    "overview": ("Overview", [
        _tile("attention", "wide"),
        *(_tile("figure", ref=key) for key in FIGURE_KEYS),
        _tile("expiring", "wide"), _tile("renewals", "wide"),
        _tile("breakdowns", "wide", ref="all"),  # #278: today's Home's three tables
    ]),
    "security": ("Security", [
        _tile("figure", ref="missing_defender_now"), _tile("figure", ref="unapproved_software"),
        _tile("trend", "wide", ref="vulnerabilities", period=90),
        _tile("trend", ref="missing_defender", period=90), _tile("trend", ref="missing_intune", period=90),
        _tile("report", "wide", template="coverage_gaps_by_pair", show="chart"),
        _tile("report", "wide", template="vulnerabilities_by_team", show="table"),
    ]),
    "it_operations": ("IT operations", [
        _tile("attention", "wide"),
        _tile("trend", "wide", ref="stage", period=90, params={"stage": "in_use"}),
        _tile("figure", ref="stale"), _tile("figure", ref="discovered_untriaged"),
        _tile("expiring", "wide"),
        _tile("report", "wide", template="hardware_by_owner_and_team", show="table"),
    ]),
    "renewals": ("Renewals and spend", [
        _tile("figure", ref="renewals_due"), _tile("figure", ref="renewals_overdue"),
        _tile("report", "wide", template="contracts_renewing_by_supplier", show="table"),
        _tile("trend", "wide", ref="warranty_ending", period=90),
        _tile("renewals", "wide"),
    ]),
}


def clean(raw: Any) -> list[dict]:
    """The tiles of a stored or posted list, each checked against fixed lists; anything else is dropped."""
    from app.platform import extensions

    clean_trend = extensions.load().capability("reporting.clean_trend_tile")
    out: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or item.get("kind") not in KINDS or len(out) >= MAX_TILES:
            continue
        kind = item["kind"]
        tile = {"kind": kind, "size": item.get("size") if item.get("size") in SIZES else "normal"}
        if kind == "figure":
            if item.get("ref") not in FIGURE_KEYS:
                continue
            tile["ref"] = item["ref"]
        elif kind == "trend":
            cleaned = clean_trend(item) if callable(clean_trend) else None
            if cleaned is None:
                continue
            tile.update(cleaned)
        elif kind == "breakdowns":
            tile["ref"] = item.get("ref") if item.get("ref") in BREAKDOWNS else "all"
        elif kind in ("report", "filter", "list_view"):
            raw_ref = item.get("ref")
            if raw_ref is None:
                continue
            try:
                tile["ref"] = int(raw_ref)
            except (TypeError, ValueError):
                continue
            if kind == "report":
                tile["show"] = item.get("show") if item.get("show") in REPORT_SHOWS else "figure"
        out.append(tile)
    return out


def kind_available(kind: str | None) -> bool:
    """Whether this register can draw a tile of the kind: graphs and saved reports come with Intelligence (#1006)."""
    from app.platform.services import entitlements

    return kind not in ("trend", "report") or entitlements.active_can_read(entitlements.INTELLIGENCE)


def ready_tiles(db, key: str) -> list[dict]:
    """A ready-made dashboard's tiles with its report tiles pointed at the ready-made reports that still exist."""
    if key not in READY:
        raise KeyError(key)
    by_key = {r.template_key: r.id for r in db.query(Report).filter(Report.template_key.isnot(None)).all()}
    tiles = []
    for tile in READY[key][1]:
        if not kind_available(tile["kind"]):
            continue
        tile = dict(tile)
        if tile["kind"] == "report":
            ident = by_key.get(tile.pop("template"))
            if ident is None:
                continue
            tile["ref"] = ident
        tiles.append(tile)
    return clean(tiles)


def default_row(db) -> Dashboard | None:
    return db.query(Dashboard).filter(Dashboard.owner_id.is_(None)).one_or_none()


def own_row(db, user) -> Dashboard | None:
    return db.query(Dashboard).filter(Dashboard.owner_id == user.id).one_or_none()


@dataclass
class Current:
    tiles: list[dict]
    source: str   # "own", "default" or "ready"


def for_user(db, user) -> Current:
    own = own_row(db, user)
    if own is not None:
        return Current(clean(own.tiles), "own")
    default = default_row(db)
    if default is not None:
        return Current(clean(default.tiles), "default")
    return Current(ready_tiles(db, "overview"), "ready")


def organisation_default(db) -> Current:
    default = default_row(db)
    if default is not None:
        return Current(clean(default.tiles), "default")
    return Current(ready_tiles(db, "overview"), "ready")


def save_own(db, user, tiles: list[dict]) -> Dashboard:
    """Save ``tiles`` as the person's own copy (made now if they had none). Flushes."""
    row = own_row(db, user)
    if row is None:
        row = Dashboard(owner_id=user.id)
        db.add(row)
    row.tiles = clean(tiles)
    row.updated_at = utcnow()
    row.updated_by = user.email
    db.flush()
    return row


def reset_own(db, user) -> bool:
    row = own_row(db, user)
    if row is None:
        return False
    db.delete(row)
    db.flush()
    return True


def save_default(db, tiles: list[dict], actor: str) -> Dashboard:
    """Save the organisation's default (Admins only: the route decides) and audit it. Copies are not touched."""
    row = default_row(db)
    before = clean(row.tiles) if row is not None else None
    if row is None:
        row = Dashboard(owner_id=None)
        db.add(row)
    row.tiles = clean(tiles)
    row.updated_at = utcnow()
    row.updated_by = actor
    db.flush()
    audit.record(db, actor, "update", "dashboard", row.id, "Organisation's default dashboard changed",
                 {"tiles": [before, row.tiles]})
    return row


# ------------------------------------------------------------------ changing a list of tiles (no script needed)
def move(tiles: list[dict], index: int, delta: int) -> list[dict]:
    out = list(tiles)
    target = index + delta
    if 0 <= index < len(out) and 0 <= target < len(out):
        out[index], out[target] = out[target], out[index]
    return out


def resize(tiles: list[dict], index: int, size: str) -> list[dict]:
    out = [dict(t) for t in tiles]
    if 0 <= index < len(out) and size in SIZES:
        out[index]["size"] = size
    return out


def remove(tiles: list[dict], index: int) -> list[dict]:
    return [t for i, t in enumerate(tiles) if i != index]


def add(tiles: list[dict], tile: dict) -> list[dict]:
    added = clean([tile])
    return clean([*tiles, *added]) if added and len(tiles) < MAX_TILES else list(tiles)


# ------------------------------------------------------------------ may the viewer see a tile
def tile_access(db, viewer, tile: dict) -> bool:
    """Whether the viewer may see this tile's figures now (design call 22)."""
    from app.platform import extensions

    kind = tile.get("kind")
    if not viewer.types:
        return False
    if kind == "figure":
        if tile.get("ref") in CONTRACT_FIGURES:
            return "contracts" in viewer.types
        return "assets" in viewer.types
    if kind in ("attention", "expiring", "breakdowns"):
        return "assets" in viewer.types
    if kind == "renewals":
        return "contracts" in viewer.types
    if kind in ("trend", "report"):
        if not kind_available(kind):
            return False  # #1006: the tile would link to a report this register cannot open
        check_fn = extensions.load().capability("reporting.tile_access")
        return bool(check_fn(db, viewer, tile)) if callable(check_fn) else False
    if kind == "list_view":
        lv = db.get(ListView, tile.get("ref"))
        if lv is None or lv.list_key != "assets" or "assets" not in viewer.types:
            return False
        if lv.company_id != getattr(viewer.user, "company_id", None):
            return False
        uid = getattr(viewer.user, "id", None)
        if lv.user_id == uid:
            return True
        if lv.team_id is not None and uid is not None:
            return db.query(TeamMember).filter(TeamMember.team_id == lv.team_id, TeamMember.user_id == uid).first() is not None
        return lv.user_id is None and lv.team_id is None
    if kind == "filter":
        row = db.get(SavedFilter, tile.get("ref"))
        if row is None or "assets" not in viewer.types:
            return False
        return row.user_id is None or row.user_id == getattr(viewer.user, "id", None)
    return False


def _asset_query_count(db, viewer, raw_query: str) -> int | None:
    from sqlalchemy import true
    from starlette.datastructures import QueryParams

    from app.models import Asset
    from app.register.services import asset_filters, filter_values
    from app.register.services.search_scope import scope_for

    try:
        params = filter_values.permitted("assets", QueryParams((raw_query or "").lstrip("?")),
                                         scope_for(viewer.user), strict=True)
        flt = asset_filters.parse(db, params, strict=True)
    except ValueError:
        return None
    query = db.query(Asset.id).filter(Asset.company_id == viewer.user.company_id,
                                      viewer.asset_clause if viewer.asset_clause is not None else true())
    return asset_filters.apply(query, flt, db).order_by(None).count()


def filter_count(db, viewer, filter_id: int) -> int | None:
    """How many assets the saved filter lists for the viewer now (their tag limit applies), or None."""
    row = db.get(SavedFilter, filter_id)
    if row is None:
        return None
    return _asset_query_count(db, viewer, row.query or "")


def list_view_count(db, viewer, view_id: int) -> int | None:
    """How many assets a pinned ListView matches for the viewer now (their tag limit applies), or None."""
    row = db.get(ListView, view_id)
    if row is None or row.list_key != "assets":
        return None
    return _asset_query_count(db, viewer, row.query or "")
