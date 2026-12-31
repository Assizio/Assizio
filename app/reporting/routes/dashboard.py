"""Home (the dashboard): the aurora header and the viewer's dashboard (2.48.0, Task Z3; docs/REPORTS-DASHBOARDS-SPEC.md,
design calls 19 to 22).

With no dashboard rows anywhere (the ready-made Overview) Home is today's Home: Needs attention, every count, the next
expiries and renewals and the breakdowns. Otherwise Home draws the viewer's own copy or the organisation's default,
tile by tile in order. Every count is worked out for the viewer here, through services that take the viewer.
"""
from __future__ import annotations

import logging
from decimal import Decimal
from urllib.parse import urlencode

from sqlalchemy import or_

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import constants
from app.connectors.services import freshness
from app.models import Asset, SavedFilter, User, today_utc, utcnow
from app.platform import extensions
from app.reporting.services import dashboards, metrics, reports
from app.collaboration.services import home_suggestions, inbox_view, suggestions
from app.templating import render
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf

log = logging.getLogger(__name__)

router = APIRouter()

# Repeated stage values also work with the older list, export and API filter format.
_ACTIVE_QUERY = metrics.METRICS["active"].query

# (metrics key, label, tone, link). Tones: warn for expired, overdue and due soon (past its period is
# not an error; red is kept for real problems, DESIGN.md section 3), ok otherwise.
# 3.14.0 (#576): the label and the link come from the shared metric definitions (app/reporting/services/metrics.py),
# whose clause is also the count's, so each tile opens exactly the records it counts.
_TONES: dict[str, str] = {
    "total": "ok", "active": "ok", "no_owner": "ok", "unclassified": "ok",
    "warranty_expired": "warn", "warranty_due": "warn", "support_expired": "warn", "support_due": "warn",
    "eol_passed": "warn", "eol_due": "warn", "review_overdue": "warn", "review_due": "warn",
    "discovered_untriaged": "ok", "stale": "ok", "renewals_overdue": "warn", "renewals_due": "warn",
}
_TILES: tuple[tuple[str, str, str, str], ...] = tuple(
    (m.key, m.label, _TONES[m.key], m.href) for m in metrics.METRICS.values()
)

# The two security counts (routes/dashboard.security_tiles), by the figure key a dashboard tile names them with.
SECURITY_LABELS = {
    "missing_defender_now": "Devices missing Defender",
    "unapproved_software": "Unapproved software",
}

# (asset column, label shown next to the asset)
_EXPIRING_FIELDS: tuple[tuple[str, str], ...] = (
    ("warranty_end", "Warranty"),
    ("support_end", "Support"),
    ("end_of_life", "End of life"),
)


# Home's "Needs attention" (2.24.0): groups of the counts above that are not zero, most urgent first.
# (group label, metrics keys, tone; None takes the tone per key from _WAITING_TONES)
_ATTENTION: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("Overdue", ("warranty_expired", "support_expired", "eol_passed", "review_overdue", "renewals_overdue"), "warn"),
    ("Tools and software", ("stale",), "warn"),
    (f"Due within {constants.WARNING_DAYS} days", ("warranty_due", "support_due", "eol_due", "review_due", "renewals_due"),
     "warn"),
    ("Waiting on you", ("discovered_untriaged", "no_owner", "unclassified"), None),
)
_WAITING_TONES = {"discovered_untriaged": "info", "no_owner": "warn", "unclassified": "warn"}

# #681 (UI-2A): Scope label and task-oriented action verb for each Needs attention row, preserving existing destinations.
_ATTENTION_META: dict[str, tuple[str, str]] = {
    "warranty_expired": ("Assets", "Review"),
    "support_expired": ("Assets", "Review"),
    "eol_passed": ("Assets", "Plan replacement"),
    "review_overdue": ("Assets", "Review assets"),
    "renewals_overdue": ("Contracts", "Review renewals"),
    "stale": ("Devices", "Check activity"),
    "warranty_due": ("Assets", "Plan renewal"),
    "support_due": ("Assets", "Plan renewal"),
    "eol_due": ("Assets", "Plan replacement"),
    "review_due": ("Assets", "Review assets"),
    "renewals_due": ("Contracts", "Review renewals"),
    "discovered_untriaged": ("Discovery", "Triage"),
    "no_owner": ("Assets", "Show assets"),
    "unclassified": ("Assets", "Classify"),
}
_SECURITY_ATTENTION_META: dict[str, tuple[str, str]] = {
    "Devices missing Defender": ("Devices", "Check coverage"),
    "Unapproved software": ("Software", "Review software"),
}


# #697: Day-1 onboarding metrics muted from Home Needs attention while Setup Mode is active.
_SETUP_MUTED_METRICS = frozenset({"no_owner", "unclassified", "stale", "discovered_untriaged"})


def attention_groups(metrics: dict, security: list[dict], *, include_contracts: bool = True,
                     include_assets: bool = True, setup_mode: bool = False) -> list[dict]:
    """The non-zero counts for Home, grouped; the security tiles join \"Tools and software\"."""
    by_key = {key: (label, href) for key, label, _tone, href in _TILES}
    groups = []
    for group_label, keys, tone in _ATTENTION:
        items = [
            {
                "label": by_key[key][0], "href": by_key[key][1], "value": metrics[key],
                "tone": tone or _WAITING_TONES[key],
                "scope": _ATTENTION_META[key][0], "action": _ATTENTION_META[key][1],
            }
            for key in keys
            if metrics.get(key)
            and (not setup_mode or key not in _SETUP_MUTED_METRICS)
            and (include_contracts or key not in dashboards.CONTRACT_FIGURES)
            and (include_assets or key in dashboards.CONTRACT_FIGURES)
        ]
        if group_label == "Tools and software" and include_assets and not setup_mode:
            items += [
                {
                    "label": t["label"], "href": t["href"], "value": t["value"], "tone": "warn",
                    "scope": _SECURITY_ATTENTION_META.get(t["label"], ("Assets", "Review"))[0],
                    "action": _SECURITY_ATTENTION_META.get(t["label"], ("Assets", "Review"))[1],
                }
                for t in security if t["value"]
            ]
        if items:
            groups.append({"label": group_label, "items": items})
    return groups


def build_tiles(metrics: dict) -> list[dict]:
    """Stat tile rows in display order, each linking to its filtered list."""
    return [
        {"label": label, "value": metrics[key], "tone": tone, "href": href}
        for key, label, tone, href in _TILES
    ]


PREVIEW_ROWS = 10
QUEUES = ("attention", "suggestions", "renewals")  # #628: the work queues Home can show, the first is the default


def renewal_rows(db: Session) -> list[dict]:
    return [
        {"contract": contract, "notice": reports.renewal_notice_date(contract)}
        for contract in reports.upcoming_renewals(db, constants.WARNING_DAYS, limit=PREVIEW_ROWS)
    ]


def expiring_rows(db: Session) -> list[dict]:
    """The 10 soonest warranty/support/EOL dates, merged and labelled."""
    rows: list[dict] = []
    for field, label in _EXPIRING_FIELDS:
        for asset in reports.expiring_assets(db, field, constants.WARNING_DAYS, limit=PREVIEW_ROWS):
            rows.append({"asset": asset, "label": label, "date": getattr(asset, field)})
    # Stable sort preserves warranty, support, then end of life for the same asset and date.
    rows.sort(key=lambda row: (row["date"], row["asset"].asset_tag))
    return rows[:PREVIEW_ROWS]


def security_tiles(db: Session, user: User) -> list[dict]:
    """The two security tiles (1.7.0), appended after the standard ones when Intelligence is loaded and entitled."""
    fn = extensions.load().capability("reporting.security_tiles")
    return fn(db, user) if callable(fn) else []


# ------------------------------------------------------------------ the viewer's tiles (2.48.0)
def figure_entry(key: str, metrics: dict, security: list[dict]) -> dict | None:
    """The stat tile for a figure key, or None when it is a security count whose connector is off."""
    if key in SECURITY_LABELS:
        return next((t for t in security if t["label"] == SECURITY_LABELS[key]), None)
    for metric, label, tone, href in _TILES:
        if metric == key:
            return {"label": label, "value": metrics[key], "tone": tone, "href": href}
    return None


def _unavailable(index: int, tile: dict) -> dict:
    return {"index": index, "kind": tile["kind"], "size": tile["size"], "available": False}


def _failed(index: int, tile: dict) -> dict:
    """A tile that raised while it was drawn: an error card, so one bad tile never fails Home (#339)."""
    return {"index": index, "kind": tile["kind"], "size": tile["size"], "available": True, "error": True}


def _trend_card(db: Session, viewer, tile: dict, index: int, today) -> dict | None:
    fn = extensions.load().capability("reporting.render_trend_card")
    return fn(db, viewer, tile, index, today) if callable(fn) else None


def _report_card(db: Session, viewer, tile: dict, index: int) -> dict | None:
    """The report run as the viewer, shown as its grand total, its first ten rows or groups, or its bars.
    None when the run is refused or Intelligence is not active: the tile then counts as not available."""
    fn = extensions.load().capability("reporting.render_report_card")
    return fn(db, viewer, tile, index) if callable(fn) else None


def _filter_card(db: Session, viewer, tile: dict) -> dict | None:
    row = db.get(SavedFilter, tile["ref"])
    count = dashboards.filter_count(db, viewer, tile["ref"])
    if row is None:
        return None
    if count is None:
        return {"paused": True}
    href = f"/assets?{row.query}" if row.query else "/assets"
    return {"label": row.name, "value": count, "tone": "ok", "href": href}


def _list_view_card(db: Session, viewer, tile: dict) -> dict | None:
    from app.models import ListView

    row = db.get(ListView, tile["ref"])
    count = dashboards.list_view_count(db, viewer, tile["ref"])
    if row is None:
        return None
    if count is None:
        return {"paused": True}
    href = f"/assets?{row.query}" if row.query else "/assets"
    return {"label": row.name, "value": count, "tone": "ok", "href": href}


def _tile_card(db: Session, viewer, tile: dict, index: int, metrics: dict, security: list[dict], today,
               *, setup_mode: bool = False) -> dict | None:
    """The card for one tile, or None when it is not available."""
    kind = tile["kind"]
    card: dict | None = {}
    if kind == "figure":
        card = figure_entry(tile["ref"], metrics, security)
    elif kind == "attention":
        card = {"groups": attention_groups(metrics, security, include_contracts="contracts" in viewer.types,
                                           include_assets="assets" in viewer.types, setup_mode=setup_mode)}
    elif kind == "expiring":
        card = {"rows": expiring_rows(db)}
    elif kind == "renewals":
        card = {"renewals": renewal_rows(db)}
    elif kind == "trend":
        card = _trend_card(db, viewer, tile, index, today)
    elif kind == "report":
        card = _report_card(db, viewer, tile, index)
    elif kind == "filter":
        card = _filter_card(db, viewer, tile)
    elif kind == "list_view":
        card = _list_view_card(db, viewer, tile)
    elif kind == "breakdowns":
        card = {"tables": BREAKDOWN_TABLES if tile["ref"] == "all" else (tile["ref"],), "metrics": metrics}
    return card


def home_cards(db: Session, viewer, tiles: list[dict], metrics: dict, security: list[dict], today,
               *, setup_mode: bool = False) -> list[dict]:
    """One card per tile of the dashboard, in order: what the viewer may see, or a card that says it is not available.
    A figure whose security connector is off has no card (today's Home never showed it either)."""
    cards: list[dict] = []
    for index, tile in enumerate(tiles):
        kind = tile["kind"]
        if kind == "figure" and figure_entry(tile["ref"], metrics, security) is None:
            continue
        if not dashboards.tile_access(db, viewer, tile):
            cards.append(_unavailable(index, tile))
            continue
        try:
            card = _tile_card(db, viewer, tile, index, metrics, security, today, setup_mode=setup_mode)
        except Exception:  # noqa: BLE001 - one tile must never fail Home; the cause goes to the server log
            log.exception("dashboard tile %s (%s) failed", index, kind)
            db.rollback()  # a database error leaves the transaction unusable for the next tile
            cards.append(_failed(index, tile))
            continue
        if card is None:
            cards.append(_unavailable(index, tile))
        else:
            cards.append({**card, "index": index, "kind": kind, "size": tile["size"], "available": True})
    return cards


BREAKDOWN_TABLES = ("category", "stage", "classification")  # #278: the order today's Home shows them in

SUGGESTIONS_PANEL_ROWS = 5  # X4: the most urgent suggestions on Home


def suggestions_panel(db: Session, user: User) -> dict | None:
    """Visible counts and the five most urgent stored findings for this reader."""
    if user.role == "staff":
        return None
    by_check, urgent = home_suggestions.preview(db, user, today_utc(), SUGGESTIONS_PANEL_ROWS)
    if not urgent:
        return None
    return {
        "total": sum(by_check.values()),
        "checks": home_suggestions.rule_labels(by_check),
        "urgent": urgent,
    }


def asset_attention(db, counts, today, *, setup_mode: bool = False):
    """Repeated named filters are ORed by the asset list, just like this distinct population."""
    visible = [metrics.METRICS[key] for _, keys, _ in _ATTENTION for key in keys
               if key in metrics.ASSET_METRICS and counts.get(key)
               and (not setup_mode or key not in _SETUP_MUTED_METRICS)]
    if not visible:
        return {"findings": 0, "assets": 0, "href": ""}
    return {"findings": sum(counts[m.key] for m in visible),
            "assets": db.query(Asset.id).filter(or_(*(m.clause(today) for m in visible))).count(),
            "href": "/assets?" + urlencode([pair for m in visible for pair in m.params])}


def attention_summary(db: Session, user: User, groups: list[dict], today, *, ai=False) -> dict:
    """Unified stored Governance Inbox findings plus deadline counts for Home (single streaming pass)."""
    panel = None
    messages = []
    installations = 0
    open_cases, unavailable, priority, urgent = 0, False, None, False
    try:
        first_case, has_ai = None, False
        by_rule: dict[str, int] = {}
        urgent_rows = []
        work_filter_active = bool(db.info.get("work_filter_active"))
        for row in inbox_view.fetch(db, user, today, utcnow(), ai=ai, open_only=True, stream=True):
            if work_filter_active and row.entity_type not in {"asset", "certificate"}:
                continue
            if row.tier == "ai_enrichment":
                has_ai = True
            else:
                first_case = first_case or row
                open_cases += 1
                by_rule[row.rule_key] = by_rule.get(row.rule_key, 0) + 1
                if len(urgent_rows) < SUGGESTIONS_PANEL_ROWS:
                    urgent_rows.append(row)
                if row.rule_key == "software_zero":
                    installations += 1
        if user.role != "staff" and urgent_rows:
            withheld = inbox_view.withheld_row_ids(db, user, urgent_rows)
            panel = {
                "total": sum(by_rule.values()),
                "checks": home_suggestions.rule_labels(by_rule),
                "urgent": [suggestions._stored_to_summary(r, withheld=r.id in withheld) for r in urgent_rows],
            }
        urgent = first_case is not None and first_case.severity in ("critical", "high")
        if urgent:
            priority = {"label": "Review a " + first_case.severity + " risk", "reason": first_case.title,
                        "href": f"/suggestions?view=critical#inbox-{first_case.id}",
                        "tone": "bad", "badge": first_case.severity.capitalize(), "urgent": True}
        elif first_case:
            priority = {"label": "Review an open case", "reason": first_case.title,
                        "href": f"/suggestions#inbox-{first_case.id}",
                        "tone": "warn", "badge": "Open case", "urgent": False}
        elif has_ai:
            priority = {"label": "Review AI suggestions", "reason": "Proposed changes are waiting.",
                        "href": "/suggestions?view=ai",
                        "tone": "info", "badge": "AI", "urgent": False}
        if not (open_cases or priority) and not groups and not panel:
            messages.append("No open suggestions visible.")
    except Exception:
        log.exception("Home could not load the suggestions inbox")
        db.rollback()
        unavailable = True
        messages.append("The suggestions inbox is unavailable.")

    # Critical cases precede overdue dates. Immediate live checks precede routine housekeeping.
    if groups and (not priority or (groups[0]["label"] == "Overdue" and not urgent)):
        item = groups[0]["items"][0]
        group_label = groups[0]["label"]
        group_tone = "bad" if group_label == "Overdue" else ("info" if group_label == "Tools and software" else "warn")
        priority = {"label": item["label"], "href": item["href"], "reason": "",
                    "tone": group_tone, "badge": group_label, "urgent": False}
    if panel and (not priority or (groups and groups[0]["label"] == "Waiting on you" and
                                   priority["href"] == groups[0]["items"][0]["href"])):
        item = panel["urgent"][0]
        priority = {"label": item.label, "reason": item.why, "href": item.link,
                    "tone": "warn", "badge": "Suggestion", "urgent": False}
    if open_cases or panel or (priority and not groups):
        title = "Review suggestions"
    elif unavailable:
        title = "Some checks are unavailable"
    else:
        title = "No alerts in your view"
    return {"panel": panel, "title": title, "note": " ".join(messages), "open_cases": open_cases,
            "priority": priority, "installations": installations, "unavailable": unavailable}


@router.get("/")
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("staff")),
) -> Response:
    """Home. Staff accounts (2.20.0) go to their portal; everyone else sees their dashboard (2.48.0)."""
    if user.role == "staff":
        return RedirectResponse("/my-assets", status_code=303)
    from app.collaboration.services.work_filters import WorkFilter

    filters = WorkFilter(db, user, request.query_params, "home")
    if filters.error:
        return render(request, "work_paused.html", nav="dashboard", message=filters.error, reset="/")
    with filters.install(db, user):
        return _dashboard(request, db, user, filters)


def _dashboard(request, db, user, filters):
    from app.platform.services import implementation_mode

    setup_mode_active = implementation_mode.is_active(db, user.company_id)
    metrics = reports.dashboard_metrics(db)
    current = dashboards.for_user(db, user)
    viewer = reports.viewer_for(db, user)
    security = security_tiles(db, user) if "assets" in viewer.types and not filters.active else []
    attention = attention_groups(metrics, security, include_contracts="contracts" in viewer.types,
                                 include_assets="assets" in viewer.types, setup_mode=setup_mode_active)
    ext = extensions.load()
    ai_available = ext.capability("ai.enrichment_available")
    ai = "assets" in viewer.types and bool(ai_available and ai_available(db, request.app.state.settings))
    texts_fn = ext.capability("reporting.trend_texts")
    backfill_text, empty_text = texts_fn() if callable(texts_fn) else ("", "")
    now = utcnow()
    summary = attention_summary(db, user, attention, today_utc(), ai=ai)
    source = current.source
    renewals: list[dict] = []
    expiring: list = []
    if source == "ready" and {"assets", "contracts"} <= viewer.types:
        # Only today's Home draws these two tables; a custom dashboard never does (#402).
        renewals = renewal_rows(db)
        expiring = expiring_rows(db)
    cards: list[dict] = []
    if source == "ready" and not {"assets", "contracts"} <= viewer.types:
        # A custom role without assets or contracts (2.47.0) never sees today's Home whole: the ready-made tiles it
        # may see are drawn as tiles and the others are left out (design call 22).
        source = "ready_limited"
        tiles = [tile for tile in current.tiles if dashboards.tile_access(db, viewer, tile)]
        cards = home_cards(db, viewer, tiles, metrics, security, today_utc(), setup_mode=setup_mode_active)
    elif source != "ready":
        cards = home_cards(db, viewer, current.tiles, metrics, security, today_utc(), setup_mode=setup_mode_active)
    freshness_rows = freshness.for_user(db, user, now=now) if "assets" in viewer.types else []
    if filters.model:
        filters.model["count"] = metrics["total"]
    # #628: the figure strip's three queue links keep the page's own filters and add the chosen queue.
    queue = request.query_params.get("queue")
    queue = queue if queue in QUEUES else "attention"
    kept = [(k, v) for k, v in filters.params.multi_items() if k != "queue"]
    queue_links = {name: "/?" + urlencode(kept + [("queue", name)]) for name in QUEUES}
    costed = [r["contract"] for r in renewals if r["contract"].annual_cost is not None]
    currencies = {c.currency for c in costed}
    return render(
        request,
        "dashboard.html", filters=filters,
        nav="dashboard",
        source=source,
        cards=cards,
        metrics=metrics,
        tiles=build_tiles(metrics) + security,
        expiring=expiring,
        renewals=renewals,
        attention=attention,
        work=asset_attention(db, metrics, today_utc(), setup_mode=setup_mode_active) if "assets" in viewer.types else None,
        first_name=(user.display_name or "").split()[0] if (user.display_name or "").split() else user.email.split("@")[0],
        today=today_utc(),
        display_now=now,
        connectors_on=sum(row.enabled for row in freshness_rows),
        freshness_rows=freshness_rows,
        queue=queue,
        queue_links=queue_links,
        attention_total=sum(item["value"] for group in attention for item in group["items"]),
        overdue_total=sum(item["value"] for group in attention if group["label"] == "Overdue" for item in group["items"]),
        renewals_cost=sum((c.annual_cost for c in costed), Decimal(0)) if len(currencies) == 1 else None,
        renewals_currency=next(iter(currencies)) if len(currencies) == 1 else None,
        renewals_more=len(renewals) >= PREVIEW_ROWS,
        suggestions_panel=summary["panel"],
        summary=summary,
        active_query=_ACTIVE_QUERY,
        show_assets="assets" in viewer.types,
        backfill_text=backfill_text,
        empty_text=empty_text,
        setup_mode_active=setup_mode_active,
    )


@router.post("/dashboard/pin-query")
def pin_query_to_home(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    """Pin an active /assets query as a live count tile on the viewer's Home dashboard (DDR-032, #964)."""
    from starlette.datastructures import QueryParams

    from app.models import ListView
    from app.register.services import asset_filters, filter_values
    from app.register.services.search_scope import scope_for

    list_key = (form.get("list_key") or "").strip()
    raw_query = (form.get("query") or "").strip().lstrip("?")
    name = " ".join((form.get("name") or "").split())[:100]
    next_raw = (form.get("next") or "").strip()
    next_url = next_raw if next_raw.startswith("/") and not next_raw.startswith("//") else "/"

    if list_key != "assets" or not raw_query:
        request.session["flash"] = "Choose a filter before pinning to Home."
        return RedirectResponse(next_url, status_code=303)

    scope = scope_for(user)
    if not scope.allows("asset"):
        request.session["flash"] = "You do not have access to pin asset queries."
        return RedirectResponse("/", status_code=303)
    try:
        params = filter_values.permitted("assets", QueryParams(raw_query), scope, strict=True)
        asset_filters.parse(db, params, strict=True)
    except ValueError:
        request.session["flash"] = "That query cannot be pinned with your current access."
        return RedirectResponse(next_url, status_code=303)

    if not name:
        name = "Pinned asset query"
    name_key = name.casefold()
    lv = (
        db.query(ListView)
        .filter(
            ListView.company_id == user.company_id,
            ListView.user_id == user.id,
            ListView.list_key == "assets",
            ListView.name_key == name_key,
        )
        .one_or_none()
    )
    if lv is None:
        lv = ListView(
            company_id=user.company_id,
            user_id=user.id,
            list_key="assets",
            name=name,
            name_key=name_key,
            query=raw_query,
            is_default=False,
        )
        db.add(lv)
        db.flush()
    else:
        lv.query = raw_query
        db.flush()

    current = dashboards.for_user(db, user)
    tile = {"kind": "list_view", "size": "normal", "ref": lv.id}
    already = any(t.get("kind") == "list_view" and t.get("ref") == lv.id for t in current.tiles)
    if not already:
        updated = dashboards.add(current.tiles, tile)
        dashboards.save_own(db, user, updated)
    db.commit()
    request.session["flash"] = f"Pinned “{lv.name}” to your Home dashboard."
    return RedirectResponse(next_url, status_code=303)

