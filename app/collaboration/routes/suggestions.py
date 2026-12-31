"""Unified Governance Inbox pages (Wave 17, Item 15; DDR-039).

Every finding — security, coverage policy, compound risk, identity review, leavers, asset lifecycle,
software usage, and AI enrichment proposals — is stored as one ``Suggestion`` row and served from
``GET /suggestions`` (and ``GET /suggestions/inbox``).

Routes:
- ``GET /suggestions`` and ``GET /suggestions/inbox`` (Option A Detailed list + Option C Compact triage toggle)
- ``POST /suggestions/refresh`` (on-demand locked full evaluation for the user's company)
- ``GET /suggestions/inbox/{id}/{update|ticket|dismiss}`` (no-JS short forms & inline row/sheet fragments)
- ``POST /suggestions/inbox/{id}/{case|recheck|accept|dismiss|snooze|relationship}``
- ``GET/POST /admin/suggestions`` and ``/admin/suggestions/{thresholds|lifecycle}`` (Admins)
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.collaboration.services import lifecycle_checks, suggestions
from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import Asset, User, today_utc, utcnow
from app.platform.services import access, audit, permissions
from app.platform.services.form_errors import FieldError
from app.security import require_csrf
from app.templating import fmt_date, fmt_datetime, render

router = APIRouter()
PAGE = "/suggestions"
INBOX = PAGE + "/inbox"
ADMIN_PAGE = "/admin/suggestions"

_INBOX_TIERS = ("deterministic", "ai_enrichment")
_INBOX_SEVERITIES = ("critical", "high", "medium", "low", "info")
_FEED_FILTERS = ("incomplete", "stale")
_LAYOUTS = ("list", "split")

STATUSES = (
    ("open", "Open"),
    ("critical", "Critical risks"),
    ("resolved", "Resolved or snoozed"),
    ("dismissed", "Dismissed"),
    ("snoozed", "Snoozed"),
    ("usage", "Software usage review"),
)

_CASE_FORMS = {"update": "Update case", "ticket": "Record ticket update", "dismiss": "Dismiss"}


def _query(params: dict[str, str]) -> str:
    kept = {k: v for k, v in params.items() if v}
    return "?" + urlencode(kept) if kept else ""


def _here(params: dict[str, str], **changes: str) -> str:
    """This page with ``changes`` applied to its current query; a blank value removes the pair. Paging resets."""
    kept = {k: v for k, v in params.items() if k not in ("page", "dismissed", "list") and v}
    for key, value in changes.items():
        if value:
            kept[key] = value
        else:
            kept.pop(key, None)
    return PAGE + ("?" + urlencode(kept) if kept else "")


def _inbox_back(form: dict[str, str]) -> str:
    view = form.get("view", "")
    tier = form.get("tier", "")
    severity = form.get("severity", "")
    check = form.get("check", "")
    feed = form.get("feed", "")
    layout = form.get("layout", "")
    selected = form.get("selected", "")
    kept: dict[str, str] = {}
    if view in ("critical", "ai", "resolved", "dismissed", "snoozed", "usage"):
        kept["view"] = view
    if tier in _INBOX_TIERS and tier != "deterministic":
        kept["tier"] = tier
    if severity in _INBOX_SEVERITIES:
        kept["severity"] = severity
    if check and len(check) <= 40:
        kept["check"] = check
    if feed in _FEED_FILTERS:
        kept["feed"] = feed
    if layout in _LAYOUTS and layout != "list":
        kept["layout"] = layout
    if selected and selected.isascii() and selected.isdigit() and len(selected) <= 12:
        kept["selected"] = selected
    raw_page = form.get("page", "")
    if raw_page and raw_page.isascii() and raw_page.isdigit() and int(raw_page) > 1 and len(raw_page) <= 8:
        kept["page"] = raw_page
    for key in ("owner", "team", "expr", "q"):
        if form.get(key):
            kept[key] = form[key]
    return PAGE + _query(kept)


def _identity_states(db: Session, user: User) -> list[str]:
    """What the Microsoft 365 access checks could not see, for readers who see them."""
    if not suggestions.can_view(db, user, "identity"):
        return []
    from app.platform import extensions

    states_fn = extensions.load().capability("identity.review_states")
    return states_fn(db) if states_fn is not None else []


def _owner_filter_choices(db: Session, user: User, rows: list) -> list[tuple[int, str]]:
    """Active/referenced case owners present in the current list, respecting people:view."""
    if not permissions.can(db, user, "people", "view"):
        return []
    owner_ids = sorted({int(r.case_owner_id) for r in rows if r.case_owner_id is not None})
    if not owner_ids:
        return []
    users = db.execute(
        select(User.id, User.display_name, User.email)
        .where(User.company_id == user.company_id, User.id.in_(owner_ids))
        .order_by(User.display_name, User.email)
    ).all()
    return [(int(uid), display_name or email) for uid, display_name, email in users]


def _team_filter_choices(db: Session, user: User, rows: list) -> list[str]:
    asset_ids = sorted({int(r.entity_id) for r in rows if r.entity_type in ("asset", "certificate") and r.entity_id})
    if not asset_ids:
        return []
    teams = db.scalars(
        select(Asset.owner_group)
        .where(Asset.company_id == user.company_id, Asset.id.in_(asset_ids), Asset.owner_group.isnot(None))
        .distinct()
        .order_by(Asset.owner_group)
    ).all()
    return [t for t in teams if t and t.strip()]


@router.get(INBOX)
@router.get(PAGE)
def suggestions_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
                     check: str = "", owner: str = "", team: str = "", dismissed: str = "",
                     view: str = "open", tier: str = "", severity: str = "", feed: str = "",
                     layout: str = "", selected: str = "", page: str = "1") -> Response:
    from app.collaboration.services.work_filters import WorkFilter

    filters = WorkFilter(db, user, request.query_params, "suggestions")
    if filters.error:
        return render(request, "work_paused.html", nav="suggestions", message=filters.error, reset=PAGE)
    with filters.install(db, user):
        params = filters.params
        return _suggestions(
            request, db, user, filters,
            check=params.get("check", check),
            owner=params.get("owner", owner),
            team=params.get("team", team),
            dismissed=params.get("dismissed", dismissed),
            view=params.get("view", view),
            tier=params.get("tier", tier),
            severity=params.get("severity", severity),
            feed=params.get("feed", feed),
            layout=params.get("layout", layout),
            selected=params.get("selected", selected),
            page=page,
        )


def _suggestions(request, db, user, filters, *, check, owner, team, dismissed, view, tier, severity, feed,
                 layout, selected, page):
    from app.collaboration.services import evidence_reviews, inbox_view, suggestion_rules
    from app.platform import extensions

    ai_available = extensions.load().capability("ai.enrichment_available")
    enabled = suggestions.can_view(db, user, "asset") and bool(ai_available and ai_available(db, request.app.state.settings))
    ai = enabled and (view == "ai" or tier == "ai_enrichment")
    tier = "ai_enrichment" if ai else "deterministic"
    severity = severity if severity in _INBOX_SEVERITIES else ""
    feed = feed if feed in _FEED_FILTERS else ""
    layout = layout if layout in _LAYOUTS else "list"
    view = view if view in {"open", "critical", "resolved", "dismissed", "snoozed", "usage"} else "open"
    if dismissed == "1":
        view = "dismissed"

    today, now = today_utc(), utcnow()
    stored = inbox_view.fetch(db, user, today, now, ai=enabled)
    if filters.active:
        stored = [row for row in stored if row.entity_type in {"asset", "certificate"}]

    def matches_view(row) -> bool:
        if view == "usage":
            return row.rule_key == "software_zero" and "open" in inbox_view.view_of(row, today)
        if view in {"dismissed", "snoozed"}:
            return row.status == view and "resolved" in inbox_view.view_of(row, today)
        return view in inbox_view.view_of(row, today)

    def matches_feed(row) -> bool:
        if not feed:
            return True
        if feed == "incomplete":
            return row.evidence_completeness in ("incomplete_feed", "stale_feed")
        if feed == "stale":
            return row.evidence_completeness == "stale_feed"
        return True

    stored = [row for row in stored if matches_view(row) and (not severity or row.severity == severity) and matches_feed(row)]
    ai_count = sum(row.tier == "ai_enrichment" for row in stored)
    rule_count = len(stored) - ai_count

    tier_rows = [row for row in stored if row.tier == tier]
    owners = _owner_filter_choices(db, user, tier_rows)
    teams = _team_filter_choices(db, user, tier_rows)

    from app.platform.services import entitlements

    see_identity = suggestions.can_view(db, user, suggestions.IDENTITY_KIND)
    case_counts: dict[str, int] = {}
    for row in tier_rows:
        case_counts[row.rule_key] = case_counts.get(row.rule_key, 0) + 1
    all_rules = {
        k: r
        for k, r in suggestion_rules.rules().items()
        if see_identity or suggestion_rules.source_module(k) != entitlements.IDENTITY
    }
    case_labels = {key: suggestion_rules.rule_label(key) for key in (set(case_counts) | set(all_rules))}
    chosen_check = check if check in case_labels else ""
    owner_id = parse_id(owner)
    owner_id = owner_id if owner_id in {i for i, _ in owners} else None
    chosen_team = team if team in teams else ""

    chosen = list(tier_rows)
    if not ai and (chosen_check or owner_id is not None or chosen_team):
        if chosen_check:
            chosen = [row for row in chosen if row.rule_key == chosen_check]
        if owner_id is not None:
            chosen = [row for row in chosen if row.case_owner_id == owner_id]
        if chosen_team:
            team_asset_ids = set(
                db.scalars(
                    select(Asset.id).where(Asset.company_id == user.company_id, Asset.owner_group == chosen_team)
                )
            )
            chosen = [row for row in chosen if row.entity_type in {"asset", "certificate"} and row.entity_id in team_asset_ids]

    incomplete_count = sum(1 for row in tier_rows if row.evidence_completeness != "complete")
    current_page = parse_id(page) or 1
    offset = (current_page - 1) * inbox_view.PAGE_CAP
    show_reviews = not ai and view == "open" and not (severity or feed or chosen_check or owner_id or chosen_team)
    pending = {(r.entity_id, inbox_view.observed_target(r)) for r in chosen if r.rule_key == "observed_connection"}

    # In Option C (split layout), include owner choices on the selected inspector card only (fast, bounded).
    data = inbox_view.cards_for(db, user, today, chosen, offset, include_owner_choices=False)
    for c in data["cards"]:
        c["resolved_text"] = fmt_datetime(c["resolved_at"]) if c["resolved_at"] else ""
        c["snoozed_text"] = fmt_date(date.fromisoformat(c["snoozed_until"])) if c["snoozed_until"] else ""
        c["rechecked_text"] = fmt_datetime(c["last_rechecked_at"]) if c["last_rechecked_at"] else ""

    # Determine selected card for Option C (Compact triage + persistent side inspector)
    selected_card = None
    selected_id = parse_id(selected)
    if layout == "split" and data["cards"]:
        target_row = None
        shown_rows = chosen[offset:offset + inbox_view.PAGE_CAP]
        if selected_id is not None:
            target_row = next((r for r in shown_rows if r.id == selected_id), None)
        if target_row is None and shown_rows:
            target_row = shown_rows[0]
        if target_row is not None:
            sel_data = inbox_view.cards_for(db, user, today, [target_row], 0, include_owner_choices=True)
            selected_card = sel_data["cards"][0]
            selected_card["resolved_text"] = fmt_datetime(selected_card["resolved_at"]) if selected_card["resolved_at"] else ""
            selected_card["snoozed_text"] = fmt_date(date.fromisoformat(selected_card["snoozed_until"])) if selected_card["snoozed_until"] else ""
            selected_card["rechecked_text"] = fmt_datetime(selected_card["last_rechecked_at"]) if selected_card["last_rechecked_at"] else ""

    params = dict(filters.params)
    if layout == "split":
        params["layout"] = "split"
    else:
        params.pop("layout", None)
    if feed:
        params["feed"] = feed

    def page_href(number: int) -> str:
        return PAGE + "?" + urlencode({**params, "page": str(number)})

    if filters.model:
        filters.model["count"] = len(chosen)

    ordered_rules = sorted(
        case_labels.items(),
        key=lambda kv: (-case_counts.get(kv[0], 0), kv[1]),
    )
    strip = [
        {
            "key": key,
            "label": label,
            "count": case_counts.get(key, 0),
            "current": key == chosen_check,
            "href": _here(params, check=key, selected=""),
        }
        for key, label in ordered_rules
    ]
    can_refresh = permissions.can(db, user, "assets", "edit") and access.current(db) is None

    return render(
        request, "suggestions.html",
        filters=filters,
        inventory=evidence_reviews.inventory(db, user, today, filters.active) if show_reviews else (),
        changes=evidence_reviews.changed_relationships(db, user, today, pending) if show_reviews else (),
        cards=data["cards"],
        selected_card=selected_card,
        may_link=data["may_link"],
        can_refresh=can_refresh,
        case_count=data["total"],
        incomplete_count=incomplete_count,
        previous=page_href(offset // inbox_view.PAGE_CAP) if offset else "",
        following=page_href(offset // inbox_view.PAGE_CAP + 2) if offset + data["shown"] < len(chosen) else "",
        ai=ai,
        ai_enabled=enabled,
        tier=tier,
        view=view,
        severity=severity,
        feed=feed,
        layout=layout,
        rule_count=rule_count,
        ai_count=ai_count,
        severities=_INBOX_SEVERITIES,
        nav="suggestions",
        check=chosen_check,
        owners=owners,
        owner_id=owner_id,
        teams=teams,
        team=chosen_team,
        identity_states=[] if filters.active else _identity_states(db, user),
        filtered=bool(chosen_check or owner_id is not None or chosen_team or severity or feed),
        strip=strip,
        strip_all=_here(params, check="", selected=""),
        strip_total=sum(item["count"] for item in strip),
        layout_hrefs={
            "list": _here(params, layout="", selected=""),
            "split": _here(params, layout="split", selected=""),
        },
        current_page=current_page,
        select_base_params={
            **{k: v for k, v in params.items() if k not in ("page", "selected") and v},
            **({"page": str(current_page)} if current_page > 1 else {}),
        },
        status_links=[(label, _here(params, view="" if key == "open" else key, selected="")) for key, label in STATUSES
                      if key != "usage" or not ai],
        severity_links=[("Any severity", _here(params, severity="", selected=""))]
        + [(value.capitalize(), _here(params, severity=value, selected="")) for value in _INBOX_SEVERITIES],
        feed_links=[
            ("Any feed status", _here(params, feed="", selected="")),
            ("Incomplete or stale feed", _here(params, feed="incomplete", selected="")),
            ("Stale feed only", _here(params, feed="stale", selected="")),
        ],
        status_label=dict(STATUSES).get(view, "Open"),
        feed_label={"": "Any feed status", "incomplete": "Incomplete or stale", "stale": "Stale feed"}.get(feed, "Feed status"),
        chips=_chips(params, view, severity, feed, case_labels.get(chosen_check), dict(owners).get(owner_id), chosen_team),
        owner_links=[(label, _here(params, owner=str(i), selected="")) for i, label in owners],
        team_links=[(t, _here(params, team=t, selected="")) for t in teams],
    )


def _chips(params, view, severity, feed, check, owner, team) -> list[dict]:
    """Unified Governance Inbox filter ribbon pills, each with a plain link that removes it."""
    out = []
    if view != "open":
        field = "Status" if view in ("resolved", "dismissed", "snoozed") else "View"
        out.append({"label": f"{field} is {dict(STATUSES).get(view, view)}", "remove_href": _here(params, view="", selected="")})
    if severity:
        out.append({"label": f"Severity is {severity.capitalize()}", "remove_href": _here(params, severity="", selected="")})
    if feed:
        label = "Incomplete or stale" if feed == "incomplete" else "Stale"
        out.append({"label": f"Feed is {label}", "remove_href": _here(params, feed="", selected="")})
    if check:
        out.append({"label": f"Check is {check}", "remove_href": _here(params, check="", selected="")})
    for key, label, value in (("owner", "Owner", owner), ("team", "Team", team)):
        if value:
            out.append({"label": f"{label} is {value}", "remove_href": _here(params, **{key: "", "selected": ""})})
    return out


# ----------------------------------------------------------------------------- refresh & per-case actions
@router.post(PAGE + "/refresh")
def refresh_findings(request: Request, db: Session = Depends(get_db),
                     user: User = Depends(user_dep("editor", unlimited=True)),
                     _csrf: object = Depends(require_csrf),
                     form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import suggestion_inbox

    back = _inbox_back(form)
    if not permissions.can(db, user, "assets", "edit"):
        raise HTTPException(403, "You cannot refresh findings.")
    res = suggestion_inbox.evaluate_locked(db, company_id=user.company_id)
    if res is None:
        request.session["flash"] = "A findings refresh is already running. Try again in a moment."
        return RedirectResponse(back, status_code=303)
    audit.record(
        db, user.email, "refresh", "suggestion", None,
        f"Refreshed governance findings (created {res.created}, updated {res.updated}, "
        f"auto-resolved {res.auto_resolved}, kept open incomplete {res.kept_open_incomplete})"[:500],
    )
    db.commit()
    parts = []
    if res.created:
        parts.append(f"{res.created} new")
    if res.resurfaced:
        parts.append(f"{res.resurfaced} reopened")
    if res.auto_resolved:
        parts.append(f"{res.auto_resolved} resolved")
    if res.kept_open_incomplete:
        parts.append(f"{res.kept_open_incomplete} kept open (incomplete/stale feed)")
    summary = ", ".join(parts) if parts else "no changes"
    request.session["flash"] = f"Findings refreshed: {summary}."
    return RedirectResponse(back, status_code=303)


def _require_source(request, db, user, suggestion_id, *, write: bool = False):
    from app.collaboration.services import inbox_view, suggestion_rules
    from app.models import Suggestion
    from app.platform import extensions
    from app.platform.services import entitlements

    ai_available = extensions.load().capability("ai.enrichment_available")
    row = db.get(Suggestion, suggestion_id)
    if row is None or row.company_id != user.company_id or (
            row.tier == "ai_enrichment" and not (suggestions.can_view(db, user, "asset")
                                                and bool(ai_available and ai_available(db, request.app.state.settings)))
            ) or not inbox_view.visible(db, user, row):
        raise HTTPException(404, "That suggestion does not exist.")
    module = suggestion_rules.source_module(row.rule_key, row.tier)
    if write and module and not entitlements.active_can_write(module):
        raise HTTPException(403, f"{entitlements.MODULE_LABELS[module]} write access is required for this action.")


def _inbox_refused(request: Request, db: Session, exc, back: str) -> Response:
    from app.collaboration.services import suggestion_actions

    db.rollback()
    if isinstance(exc, suggestion_actions.SuggestionForbidden):
        raise HTTPException(403, str(exc))
    if isinstance(exc, suggestion_actions.SuggestionNotFound):
        raise HTTPException(404, str(exc))
    request.session["flash"] = str(exc)
    return RedirectResponse(back, status_code=303)


def _overrides(form: dict[str, str]) -> dict:
    """Edit & Accept: every posted ``f_<field>`` (blank leaves the field out) and the kept ``link_<n>`` boxes."""
    out: dict = {}
    for key, value in form.items():
        if key.startswith("f_") and len(key) <= 60:
            name = key[2:]
            out[name] = (value == "yes") if name == "processes_pii" and value in ("yes", "no") else value.strip()
    out["suggested_links"] = sorted(int(k[5:]) for k in form if k.startswith("link_") and k[5:].isdigit())
    return out


def _case_card(request, db, user, suggestion_id: int, *, include_owner_choices: bool = False) -> tuple[dict, bool]:
    from app.collaboration.services import inbox_view
    from app.models import Suggestion

    _require_source(request, db, user, suggestion_id)
    data = inbox_view.cards_for(db, user, today_utc(), [db.get(Suggestion, suggestion_id)],
                                include_owner_choices=include_owner_choices)
    c = data["cards"][0]
    c["rechecked_text"] = fmt_datetime(c["last_rechecked_at"]) if c["last_rechecked_at"] else ""
    return c, data["may_link"]


@router.get(INBOX + "/{suggestion_id}/{form_name}")
def case_form_page(request: Request, suggestion_id: int, form_name: str, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("editor")), view: str = "open", tier: str = "",
                   severity: str = "", check: str = "", feed: str = "", layout: str = "",
                   selected: str = "") -> Response:
    if form_name not in _CASE_FORMS:
        raise HTTPException(404, "That page does not exist.")
    card, may_link = _case_card(request, db, user, suggestion_id, include_owner_choices=(form_name == "update"))
    allowed = {
        "update": card.get("can_edit"),
        "ticket": card.get("can_edit") and may_link,
        "dismiss": card["is_open"] and card["may_act"],
    }[form_name]
    if not allowed:
        raise HTTPException(403, "You cannot change this case.")
    keep = {
        "view": view if view in {k for k, _ in STATUSES} | {"ai"} else "open",
        "tier": tier if tier in _INBOX_TIERS else "",
        "severity": severity if severity in _INBOX_SEVERITIES else "",
        "check": check if len(check) <= 40 else "",
        "feed": feed if feed in _FEED_FILTERS else "",
        "layout": layout if layout in _LAYOUTS else "",
        "selected": selected if selected.isascii() and selected.isdigit() and len(selected) <= 12 else "",
    }
    keep.update({k: v for k in ("expr", "q", "owner", "team", "page") if (v := request.query_params.get(k))})
    return render(
        request, "suggestion_case_form.html",
        nav="suggestions", title=_CASE_FORMS[form_name], form_name=form_name,
        c=card, keep=keep, cancel=_inbox_back(keep),
    )


@router.post(INBOX + "/{suggestion_id}/recheck")
def inbox_recheck(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                  form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import suggestion_actions, suggestion_inbox

    _require_source(request, db, user, suggestion_id, write=True)
    back = _inbox_back(form)
    try:
        _row, result = suggestion_inbox.recheck_suggestion(db, suggestion_id, user, company_ids=[user.company_id])
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    db.commit()
    request.session["flash"] = result.message
    return RedirectResponse(back, status_code=303)


@router.post(INBOX + "/{suggestion_id}/relationship")
def relationship_action(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                        form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import relationship_decisions, suggestion_actions
    from app.platform.services import entitlements

    if not entitlements.active_can_write(entitlements.INTELLIGENCE):
        raise HTTPException(403, "Assizio Intelligence write access is required for relationship decisions.")
    back = _inbox_back(form)
    try:
        relationship_decisions.decide_pair(db, user, suggestion_id, form.get("action"),
                                           form.get("reason", ""), form.get("version"))
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    db.commit()
    request.session["flash"] = "Relationship decision recorded."
    return RedirectResponse(back, status_code=303)


@router.post(INBOX + "/{suggestion_id}/case")
def case_action(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import operational_cases, suggestion_actions
    from app.collaboration.services.case_workflow import Ticket

    back = _inbox_back(form)
    try:
        action = (form.get("action") or "").strip()
        ticket = None
        if action == "ticket":
            updated = datetime.fromisoformat(form.get("updated", ""))
            ticket = Ticket(form.get("reference", "").strip(), form.get("url", "").strip(),
                            form.get("owner", "").strip(), form.get("state", ""),
                            updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc))
        raw = form.get("revision", "")
        revision = int(raw) if raw.isdecimal() and len(raw) <= 10 else -1
        owner_id = None
        if action == "assign":
            raw_owner = (form.get("owner_id") or "").strip()
            if raw_owner == "__unassign__":
                action = "unassign"
            elif raw_owner:
                owner_id = parse_id(raw_owner)
                if owner_id is None:
                    raise suggestion_actions.SuggestionActionError("Choose an authorised owner.")
        elif action == "assign_me":
            action = "assign"
            owner_id = user.id
        operational_cases.change(
            db, user, suggestion_id, action,
            revision=revision, reason=form.get("reason", ""),
            ticket=ticket, owner_id=owner_id,
        )
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    except ValueError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    db.commit()
    request.session["flash"] = "Case updated."
    return RedirectResponse(back, status_code=303)


@router.post(INBOX + "/{suggestion_id}/accept")
def inbox_accept(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                 form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import suggestion_actions

    _require_source(request, db, user, suggestion_id, write=True)
    back = _inbox_back(form)
    overrides = _overrides(form) if form.get("mode") == "edit" else None
    try:
        row = suggestion_actions.accept_suggestion(
            db, suggestion_id, user, overrides, company_ids=[user.company_id], revision=form.get("revision"),
        )
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    db.commit()
    request.session["flash"] = f"Accepted: {row.title}"[:300]
    return RedirectResponse(back, status_code=303)


@router.post(INBOX + "/{suggestion_id}/dismiss")
def inbox_dismiss(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                  form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import suggestion_actions

    _require_source(request, db, user, suggestion_id, write=True)
    back = _inbox_back(form)
    try:
        row = suggestion_actions.dismiss_suggestion(
            db, suggestion_id, user, form.get("reason", ""),
            company_ids=[user.company_id], revision=form.get("case_revision", "0"),
        )
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    db.commit()
    request.session["flash"] = (
        "Dismissed. It will not be suggested again for 90 days."
        if row.rule_key == suggestion_actions.OBSERVED_RULE
        else "Dismissed. It will not be suggested again unless the risk gets worse or the facts change."
    )
    return RedirectResponse(back, status_code=303)


@router.post(INBOX + "/{suggestion_id}/snooze")
def inbox_snooze(request: Request, suggestion_id: int, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("editor")), _csrf: object = Depends(require_csrf),
                 form: dict[str, str] = Depends(form_fields)) -> Response:
    from app.collaboration.services import suggestion_actions

    _require_source(request, db, user, suggestion_id, write=True)
    back = _inbox_back(form)
    raw = form.get("days", "30").strip()
    days = int(raw) if raw.isdigit() and len(raw) <= 3 else 0
    try:
        row = suggestion_actions.snooze_suggestion(
            db, suggestion_id, user, days,
            company_ids=[user.company_id], revision=form.get("case_revision", "0"),
        )
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    db.commit()
    request.session["flash"] = f"Snoozed until {fmt_date(row.snoozed_until)}."
    return RedirectResponse(back, status_code=303)


# ----------------------------------------------------------------------------- the Admins' thresholds

def _threshold_rows(values: dict[str, str]) -> list[dict]:
    return [{"key": key, "label": label, "min": low, "max": high, "value": values.get(key, "")}
            for key, label, low, high in suggestions.threshold_fields()]


def _admin_page(request: Request, db: Session, values: dict[str, str] | None = None,
                errors: list | None = None, lifecycle_values: dict[str, str] | None = None,
                lifecycle_errors: list | None = None, template: str = "admin_suggestions.html") -> Response:
    current = {k: str(v) for k, v in suggestions.thresholds(db).items()}
    lifecycle_now = {k: str(v) for k, v in lifecycle_checks.thresholds(db).items()}
    return render(request, template, nav="admin_suggestions",
                  rows=_threshold_rows(values if values is not None else current), errors=errors or [],
                  lifecycle_rows=[{"key": key, "label": label, "min": low, "max": high,
                                   "value": (lifecycle_values or lifecycle_now).get(key, "")}
                                  for key, label, low, high in lifecycle_checks.threshold_fields()],
                  lifecycle_errors=lifecycle_errors or [])


@router.get(ADMIN_PAGE)
def admin_suggestions(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("admin"))) -> Response:
    return _admin_page(request, db)


@router.get(ADMIN_PAGE + "/thresholds")
def admin_suggestions_edit(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes the suggestion thresholds."""
    return _admin_page(request, db, template="admin_suggestions_thresholds.html")


@router.get(ADMIN_PAGE + "/lifecycle")
def admin_lifecycle_edit(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("admin"))) -> Response:
    """DDR-017: the one form that changes the lifecycle check thresholds."""
    return _admin_page(request, db, template="admin_suggestions_lifecycle.html")


@router.post(ADMIN_PAGE)
def save_admin_suggestions(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                           _csrf: object = Depends(require_csrf),
                           form: dict[str, str] = Depends(form_fields)) -> Response:
    values = {key: str(form.get(key, "")).strip() for key, _label, _low, _high in suggestions.threshold_fields()}
    problems = suggestions.save_thresholds(db, form, user.email)
    if problems:
        db.rollback()
        return _admin_page(request, db, values, [FieldError(text, key) for key, text in problems.items()],
                           template="admin_suggestions_thresholds.html")
    db.commit()
    request.session["flash"] = "The suggestion thresholds are saved."
    return RedirectResponse(ADMIN_PAGE, status_code=303)


@router.post(ADMIN_PAGE + "/lifecycle")
def save_admin_lifecycle(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                         _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    """3.13.0 (#218): the day counts of the lifecycle checks (repairs, transit, disposal and loans)."""
    values = {key: str(form.get(key, "")).strip() for key, _label, _low, _high in lifecycle_checks.threshold_fields()}
    problems = lifecycle_checks.save_thresholds(db, form, user.email)
    if problems:
        db.rollback()
        return _admin_page(request, db, lifecycle_values=values, template="admin_suggestions_lifecycle.html",
                           lifecycle_errors=[FieldError(text, key) for key, text in problems.items()])
    db.commit()
    request.session["flash"] = "The lifecycle check thresholds are saved."
    return RedirectResponse(ADMIN_PAGE, status_code=303)


__all__ = ["router"]
