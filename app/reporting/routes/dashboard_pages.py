"""Arranging Home (2.48.0, issue 93; docs/REPORTS-DASHBOARDS-SPEC.md, Task Z3): /dashboard/edit for everyone who may
reach Home, /admin/dashboard for the organisation's default (Admins). Every change goes through app/reporting/services/dashboards.py.

Issue 325 (3.1.0): the page is a preview of the tiles, laid out as Home lays them. One form holds the whole layout
(``action=layout``: the order, each tile's size, and the tiles left out are removed) with one Save; dashboard-edit.js
drags tiles and runs each tile's menu in the page. With script off, each menu item is a submit button of that form
(``op``), so a move, a size or a removal saves at once. The single-tile actions (Remove on Home) still work.

Plain forms underneath: each control posts to the same page, and a posted change works on the tiles the person sees
now.
A change that is refused (an index out of range, a value not in the fixed lists, a choice that was not offered)
changes nothing and says so. Changing the default never changes anyone's own copy.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import ListView, Report, SavedFilter, User
from app.platform import extensions
from app.security import require_csrf
from app.reporting.services import dashboards, reports
from app.register.services import saved_filters
from app.templating import render
from app.reporting.routes.dashboard import _TILES, SECURITY_LABELS, security_tiles
from app.deps import form_fields, get_db, user_dep

router = APIRouter()
EDIT = "/dashboard/edit"
DEFAULT = "/admin/dashboard"
NOTHING = "Nothing changed."
DEFAULT_PERIOD = 90
_DEFAULT_PERIODS = (30, 90, 180, 365)
ADMIN_NOTE = "Changing the default never changes anyone's own copy."

FIGURE_LABELS = {key: label for key, label, _tone, _href in _TILES}
KIND_LABELS = {
    "figure": "Count",
    "attention": "Needs attention",
    "expiring": "Expiring soon",
    "renewals": "Renewals due",
    "trend": "Trend graph",
    "report": "Saved report",
    "filter": "Saved filter count",
    "list_view": "Pinned saved view",
    "breakdowns": "Breakdowns",
}
BREAKDOWN_LABELS = {"all": "All three breakdowns", "category": "Assets by category",
                    "stage": "Assets by lifecycle stage", "classification": "Assets by classification"}
SHOW_LABELS = {"figure": "grand total", "table": "first ten rows or groups", "chart": "chart"}
SHOW_CHOICES = {"figure": "Grand total", "table": "First ten rows or groups", "chart": "Bar chart of the groups"}
SIZE_LABELS = {"normal": "Normal", "wide": "Wide"}


# ------------------------------------------------------------------ names and choices
def _figure_label(key: str) -> str:
    return SECURITY_LABELS.get(key) or FIGURE_LABELS.get(key, key)


def _filters(db: Session, user: User) -> list[SavedFilter]:
    """The saved filters the person may use: their own and the shared ones, by name."""
    found = [*saved_filters.list_for(db, user), *saved_filters.list_shared(db)]
    return sorted(found, key=lambda f: (f.name.lower(), f.id))


def _options(db: Session, user: User, viewer) -> dict:
    """Every choice the add form offers, as (value, label). A posted value must be one of these."""
    opt_fn = extensions.load().capability("reporting.dashboard_options")
    ext_opts = opt_fn(db, viewer) if callable(opt_fn) else {}
    filters = _filters(db, user) if "assets" in viewer.types else []
    return {
        "figures": [(key, _figure_label(key)) for key in dashboards.FIGURE_KEYS],
        "trends": list(ext_opts.get("trends") or []),
        "reports": list(ext_opts.get("reports") or []),
        "periods": tuple(ext_opts.get("periods") or _DEFAULT_PERIODS),
        "filters": [(str(f.id), f.name + (" (shared)" if f.user_id is None else "")) for f in filters],
        "breakdowns": list(BREAKDOWN_LABELS.items()),
    }


def _whole(raw: str | None) -> int | None:
    text = (raw or "").strip()
    return int(text) if text.isascii() and text.isdigit() else None


def _new_tile(form: dict[str, str], options: dict) -> dict | None:
    """The tile the add form describes, or None when a value is not one of the fixed or offered choices."""
    kind, size = form.get("kind", ""), form.get("size", "normal")
    if kind not in dashboards.KINDS or kind == "list_view" or size not in dashboards.SIZES:
        return None
    tile: dict = {"kind": kind, "size": size}
    if kind == "figure":
        if form.get("figure") not in {value for value, _label in options["figures"]}:
            return None
        tile["ref"] = form["figure"]
    elif kind == "trend":
        choice, period = form.get("trend", ""), _whole(form.get("period"))
        if choice not in {value for value, _label in options["trends"]} or period not in options.get("periods", _DEFAULT_PERIODS):
            return None
        key, *parts = choice.split(".")
        names = ("stage",) if key == "stage" else ("seen", "missing") if key == "gap" else ()
        tile.update(ref=key, period=period, params=dict(zip(names, parts)))
    elif kind == "report":
        if form.get("report") not in {value for value, _label in options["reports"]}:
            return None
        if form.get("show") not in dashboards.REPORT_SHOWS:
            return None
        tile.update(ref=int(form["report"]), show=form["show"])
    elif kind == "filter":
        if form.get("filter") not in {value for value, _label in options["filters"]}:
            return None
        tile["ref"] = int(form["filter"])
    elif kind == "breakdowns":
        if form.get("breakdown") not in BREAKDOWN_LABELS:
            return None
        tile["ref"] = form["breakdown"]
    return tile


def _index(form: dict[str, str], tiles: list[dict]) -> int | None:
    text = (form.get("index") or "").strip()
    digits = text[1:] if text.startswith("-") else text
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    index = int(text)
    return index if 0 <= index < len(tiles) else None


OP_WORDS = {"up": "Moved the tile earlier.", "down": "Moved the tile later.", "wide": "Made the tile wide.",
            "normal": "Made the tile normal width.", "remove": "Removed the tile."}


def _layout(tiles: list[dict], form: dict[str, str]) -> tuple[list[dict] | None, str]:
    """The tiles the layout form describes (issue 325), then its menu item if one was pressed, or None when refused.

    ``count`` must match the tiles shown now, so a form from before another change is refused rather than applied
    to different tiles; ``order`` lists the indexes kept, in their new order; ``size-<index>`` is each one's width.
    """
    if "order" not in form or (form.get("count") or "").strip() != str(len(tiles)):
        return None, NOTHING
    parts = [p.strip() for p in form["order"].split(",") if p.strip()]
    if not all(p.isascii() and p.isdigit() for p in parts):
        return None, NOTHING
    order = [int(p) for p in parts]
    if len(set(order)) != len(order) or any(i >= len(tiles) for i in order):
        return None, NOTHING
    kept: list[tuple[int, dict]] = []
    for i in order:
        size = form.get(f"size-{i}", tiles[i]["size"])
        if size not in dashboards.SIZES:
            return None, NOTHING
        kept.append((i, {**tiles[i], "size": size}))
    words = "Saved the dashboard."
    op = form.get("op", "")
    if op:
        name, _sep, target = op.partition(":")
        where = [pos for pos, (i, _t) in enumerate(kept) if str(i) == target]
        if name not in OP_WORDS or not where:
            return None, NOTHING
        pos = where[0]
        if name in ("up", "down"):
            other = pos - 1 if name == "up" else pos + 1
            if 0 <= other < len(kept):
                kept[pos], kept[other] = kept[other], kept[pos]
        elif name == "remove":
            del kept[pos]
        else:
            kept[pos][1]["size"] = name
        words = OP_WORDS[name]
    return [t for _i, t in kept], words


def _next_tiles(db: Session, user: User, viewer, tiles: list[dict], form: dict[str, str]) -> tuple[list[dict] | None, str]:
    """The tiles after the posted change, or None when nothing changes, with the words to show."""
    action = form.get("action", "")
    if action == "layout":
        new, words = _layout(tiles, form)
        return (new, words) if new is not None and new != tiles else (None, NOTHING)
    if action in ("move_up", "move_down", "remove", "resize"):
        index = _index(form, tiles)
        if index is None:
            return None, NOTHING
        if action == "move_up":
            new, words = dashboards.move(tiles, index, -1), "Moved the tile up."
        elif action == "move_down":
            new, words = dashboards.move(tiles, index, 1), "Moved the tile down."
        elif action == "remove":
            new, words = dashboards.remove(tiles, index), "Removed the tile."
        else:
            size = form.get("size", "")
            if size not in dashboards.SIZES:
                return None, NOTHING
            new, words = dashboards.resize(tiles, index, size), f"Made the tile {SIZE_LABELS[size].lower()}."
        return (new, words) if new != tiles else (None, NOTHING)
    if action == "add":
        tile = _new_tile(form, _options(db, user, viewer))
        if tile is None:
            return None, NOTHING
        new = dashboards.add(tiles, tile)
        return (new, "Added the tile.") if new != tiles else (None, NOTHING)
    if action == "ready":
        key = form.get("ready", "")
        if key not in dashboards.READY:
            return None, NOTHING
        return dashboards.ready_tiles(db, key), f"Started from the {dashboards.READY[key][0]} dashboard."
    return None, NOTHING


# ------------------------------------------------------------------ the page
def _row(db: Session, viewer, security: list[dict], index: int, tile: dict) -> dict:
    kind = tile["kind"]
    available = dashboards.tile_access(db, viewer, tile)
    if kind == "figure":
        name = _figure_label(tile["ref"])
    elif kind == "trend":
        label_fn = extensions.load().capability("reporting.trend_label")
        name = label_fn(tile["ref"], tile.get("params") or {}) if callable(label_fn) else "Trend graph"
    elif kind == "report":
        report = db.get(Report, tile["ref"]) if available else None
        name = report.name if report is not None else "Saved report"
    elif kind == "filter":
        saved_filter = db.get(SavedFilter, tile["ref"]) if available else None
        name = saved_filter.name if saved_filter is not None else "Saved filter"
    elif kind == "list_view":
        lv = db.get(ListView, tile["ref"]) if available else None
        name = lv.name if lv is not None else "Pinned saved view"
    elif kind == "breakdowns":
        name = BREAKDOWN_LABELS[tile["ref"]]
    else:
        name = KIND_LABELS[kind]
    detail = "" if name == KIND_LABELS[kind] else KIND_LABELS[kind]
    if kind == "report":
        detail = f"Saved report, shown as {SHOW_LABELS[tile['show']]}"
    notes = []
    if not available:
        notes.append(dashboards.UNAVAILABLE)
    if kind == "figure" and tile["ref"] in SECURITY_LABELS and not any(
            t["label"] == SECURITY_LABELS[tile["ref"]] for t in security):
        notes.append("Not shown on Home until its connector is switched on.")
    return {"index": index, "name": name, "detail": detail, "size": tile["size"],
            "size_label": "Wide" if tile["size"] == "wide" else "Normal width", "notes": notes, "available": available}


def _texts(default: bool, source: str) -> dict:
    """The page's words: one intro sentence (issue 325), and the note under the ready-made dashboards."""
    if default:
        title, purpose = "Organisation's default dashboard", "The dashboard everyone sees on Home who has no copy of their own."
        intro = ADMIN_NOTE
        ready_note = ("Pressing the button replaces the organisation's default with the ready-made dashboard you chose. "
                      "People with their own copy keep it.")
    else:
        title, purpose = "Customise Home", "Arrange the tiles you see on Home: their order, their width, and what they show."
        intro = {
            "own": "This is your own copy of the dashboard; changes here change only your copy.",
            "default": "You see the organisation's default dashboard; your first saved change makes your own copy of it.",
        }.get(source, "You see the ready-made Overview, today's Home; your first saved change makes your own copy of it.")
        ready_note = ("Pressing the button replaces your dashboard with the ready-made one you chose. Its tiles "
                      "replace yours; they are not added to them.")
    return {"title": title, "purpose": purpose, "intro": intro, "ready_note": ready_note}


def _page(request: Request, db: Session, user: User, current, *, default: bool) -> Response:
    viewer = reports.viewer_for(db, user)
    security = security_tiles(db, user) if "assets" in viewer.types else []
    rows = [_row(db, viewer, security, index, tile) for index, tile in enumerate(current.tiles)]
    texts = _texts(default, current.source)
    options = _options(db, user, viewer)
    return render(
        request, "dashboard_edit.html", nav="admin_dashboard" if default else "dashboard", title=texts["title"],
        purpose=texts["purpose"], intro=texts["intro"], ready_note=texts["ready_note"],
        is_default=default, action_url=DEFAULT if default else EDIT,
        can_reset=not default and current.source == "own", rows=rows,
        options=options,
        kinds=[(k, label) for k, label in KIND_LABELS.items() if k != "list_view" and dashboards.kind_available(k)],
        shows=list(SHOW_CHOICES.items()), periods=options["periods"], default_period=DEFAULT_PERIOD,
        sizes=list(SIZE_LABELS.items()), ready=[(key, title) for key, (title, _tiles) in dashboards.READY.items()],
        full=len(rows) >= dashboards.MAX_TILES, max_tiles=dashboards.MAX_TILES,
        order=",".join(str(row["index"]) for row in rows),
    )


def _back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


@router.get(EDIT)
def edit_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))) -> Response:
    return _page(request, db, user, dashboards.for_user(db, user), default=False)


@router.post(EDIT)
def edit_save(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
              _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    if form.get("action") == "reset":
        removed = dashboards.reset_own(db, user)
        db.commit()
        request.session["flash"] = ("Your dashboard is the organisation's default again." if removed
                                    else "You already see the organisation's default.")
    else:
        viewer = reports.viewer_for(db, user)
        new, words = _next_tiles(db, user, viewer, dashboards.for_user(db, user).tiles, form)
        if new is not None:
            dashboards.save_own(db, user, new)
            db.commit()
        request.session["flash"] = words
    return _back("/" if form.get("back") == "home" else EDIT)


@router.get(DEFAULT)
def default_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin"))) -> Response:
    return _page(request, db, user, dashboards.organisation_default(db), default=True)


@router.post(DEFAULT)
def default_save(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                 _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    viewer = reports.viewer_for(db, user)
    new, words = _next_tiles(db, user, viewer, dashboards.organisation_default(db).tiles, form)
    if new is not None:
        dashboards.save_default(db, new, user.email)
        db.commit()
    request.session["flash"] = words
    return _back(DEFAULT)
