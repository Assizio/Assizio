"""Suggestions pages (#97, docs/RECS-LABELS-SPEC.md Task X1): the Suggestions page with its filters, dismiss, restore and
send forms, and the Admins' thresholds page. The checks, dismissals and access rules are app/collaboration/services/suggestions.py (FINAL).

Routes: GET /suggestions; POST /suggestions/dismiss and /suggestions/restore; GET and POST /admin/suggestions (Admins).
3.12.0 (#522 Slice 3C): GET /suggestions/inbox (the stored governance inbox, four tabs) and POST
/suggestions/inbox/{id}/accept, /dismiss and /snooze (app/collaboration/services/suggestion_actions.py). A refused field
answers 403, a suggestion the reader may not reach 404; every other refusal is a flash message.
Every POST keeps require_csrf. Every service error is shown as a flash message or as a field error, never a 500.
The router is ``suggestions`` in ROUTER_MODULES. The pages work with script off: plain forms, links and details.
"""
from __future__ import annotations

import re
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.ids import parse_id
from app.models import Company, User, today_utc, utcnow
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.platform.services import permissions
from app.collaboration.services import lifecycle_checks, suggestions
from app.platform.services.form_errors import FieldError
from app.templating import fmt_date, fmt_datetime, render

router = APIRouter()
PAGE = "/suggestions"
ADMIN_PAGE = "/admin/suggestions"
# Where a form sends the person back: the Suggestions page (with its filters) or an asset's page. Anything else goes
# to the Suggestions page, so a posted value can never send someone off the site.
_BACK = re.compile(r"/(suggestions(\?[A-Za-z0-9_=&%.+-]{0,200})?|assets/[A-Za-z0-9_/%.-]{1,100}(\?[A-Za-z0-9_=&%.+-]{0,200})?)")
_KINDS = ("asset", "licence_product", "identity")  # identity: 3.6.0 (#422)


def _back_target(value: str | None) -> str:
    text = value or ""
    return text if len(text) <= 300 and _BACK.fullmatch(text) else PAGE


def _query(params: dict[str, str]) -> str:
    kept = {k: v for k, v in params.items() if v}
    return "?" + urlencode(kept) if kept else ""


def _href(check: str, owner: str, team: str, company: str, dismissed: bool) -> str:
    return PAGE + _query({"check": check, "owner": owner, "team": team, "company": company,
                          "dismissed": "1" if dismissed else ""})


def _choices(db: Session, found: list[suggestions.Suggestion]) -> tuple[list, list, list]:
    """The owners, teams and companies present in the list, so the filter selects list only values that exist."""
    owner_ids = sorted({s.owner_id for s in found if s.owner_id is not None})
    company_ids = sorted({s.company_id for s in found if s.company_id is not None})
    users = {u.id: u for u in db.query(User).filter(User.id.in_(owner_ids)).all()} if owner_ids else {}
    companies = {c.id: c for c in db.query(Company).filter(Company.id.in_(company_ids)).all()} if company_ids else {}
    owners = [(i, users[i].display_name or users[i].email) for i in owner_ids if i in users]
    teams = sorted({s.team for s in found if s.team})
    names = [(i, companies[i].name) for i in company_ids if i in companies]
    return owners, teams, names


def _rows(db: Session, user, found: list[suggestions.Suggestion], dismissed: bool, start: int = 1) -> list[dict]:
    can = {kind: suggestions.can_dismiss(db, user, kind) for kind in _KINDS}
    may_send = permissions.may_send_records(db, user)
    out = []
    for index, s in enumerate(found, start=start):
        row = {"index": index, "label": s.label, "name": s.name, "link": s.link, "why": s.why, "step": s.step,
               "due": fmt_date(s.due) if s.due else "", "due_iso": s.due.isoformat() if s.due else "",
               "check": s.check, "kind": s.kind, "record_id": s.record_id, "template": s.template,
               "can_dismiss": can[s.kind], "send": may_send and s.kind == "asset",
               "subject": s.extra.get("subject", "") if s.kind == "identity" else ""}
        if dismissed and s.dismissal is not None:
            d = s.dismissal
            row |= {"dismissal_id": d.id, "who": d.dismissed_by, "when": fmt_datetime(d.dismissed_at),
                    "reason": d.reason,
                    "until": f"Snoozed until {fmt_date(d.until)}" if d.until else "Until something changes"}
        out.append(row)
    return out


def _identity_states(db: Session, user) -> list[str]:
    """3.6.0 (#422): what the access checks could not see, for readers who see them."""
    if not suggestions.can_view(db, user, "identity"):
        return []
    from app.platform import extensions

    states_fn = extensions.load().capability("identity.review_states")
    return states_fn(db) if states_fn is not None else []


@router.get(PAGE + "/inbox")
@router.get(PAGE)
def suggestions_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
                     check: str = "", owner: str = "", team: str = "", company: str = "",
                     dismissed: str = "", view: str = "open", tier: str = "", severity: str = "",
                     page: str = "1") -> Response:
    from app.collaboration.services.work_filters import WorkFilter

    filters = WorkFilter(db, user, request.query_params, "suggestions")
    if filters.error:
        return render(request, "work_paused.html", nav="suggestions", message=filters.error, reset=PAGE)
    with filters.install(db, user):
        params = filters.params
        return _suggestions(request, db, user, filters, params.get("check", ""), params.get("owner", ""),
                            params.get("team", ""), params.get("company", ""), params.get("dismissed", ""),
                            params.get("view", "open"), params.get("tier", ""), params.get("severity", ""), page,
                            params.get("list", ""))


# DDR-015: the Status and Severity choices, shown as two small menus beside the check strip.
STATUSES = (("open", "Open"), ("critical", "Critical risks"), ("resolved", "Resolved or snoozed"),
            ("dismissed", "Dismissed"), ("snoozed", "Snoozed"), ("usage", "Software usage review"))


def _here(params, **changes: str) -> str:
    """This page with ``changes`` applied to its current query; a blank value removes the pair. Paging resets."""
    kept = {k: v for k, v in params.items() if k not in ("page", "dismissed") and v}
    for key, value in changes.items():
        if value:
            kept[key] = value
        else:
            kept.pop(key, None)
    return PAGE + ("?" + urlencode(kept) if kept else "")


def _suggestions(request, db, user, filters, check, owner, team, company, dismissed, view, tier, severity, page,
                 listing=""):
    from app.collaboration.services import evidence_reviews, inbox_view, suggestion_rules
    from app.platform import extensions

    ai_available = extensions.load().capability("ai.enrichment_available")
    enabled = suggestions.can_view(db, user, "asset") and bool(ai_available and ai_available(db, request.app.state.settings))
    ai = enabled and (view == "ai" or tier == "ai_enrichment")
    tier = "ai_enrichment" if ai else "deterministic"
    severity = severity if severity in _INBOX_SEVERITIES else ""
    view = view if view in {"open", "critical", "resolved", "dismissed", "snoozed", "usage"} else "open"
    if dismissed == "1":
        view = "dismissed"
    today, now = today_utc(), utcnow()
    shown_dismissed = view in {"dismissed", "snoozed", "resolved"}
    live = suggestions.compute(db, user, today, now, dismissed=shown_dismissed)
    stored = inbox_view.fetch(db, user, today, now, ai=enabled)
    if filters.active:
        live = [item for item in live if item.kind == "asset"]
        stored = [row for row in stored if row.entity_type in {"asset", "certificate"}]
    # A live check takes precedence over its own stored copy, including its dismissal.
    def live_key(item):
        return item.check, item.extra.get("subject") or item.record_id

    live_keys = {live_key(item) for item in live}
    stored = [row for row in stored if row.tier != "deterministic"
              or (row.rule_key, row.subject_key or row.entity_id) not in live_keys]

    def matches(row):
        if view == "usage":
            return row.rule_key == "software_zero" and "open" in inbox_view.view_of(row, today)
        if view in {"dismissed", "snoozed"}:
            return row.status == view and "resolved" in inbox_view.view_of(row, today)
        return view in inbox_view.view_of(row, today)

    def live_matches(item):
        if view == "usage":
            return False
        level = suggestion_rules.LEGACY_SEVERITY.get(item.check, "medium")
        if item.due and item.due < today:
            level = suggestion_rules.LEGACY_WORSE_WHEN_PAST.get(item.check, level)
        if severity and severity != level:
            return False
        if view == "critical":
            return level in {"critical", "high"}
        if view == "dismissed" and dismissed != "1":
            return item.dismissal.until is None
        return view != "snoozed" or item.dismissal.until is not None

    live = [item for item in live if live_matches(item)]
    stored = [row for row in stored if matches(row) and (not severity or row.severity == severity)]
    ai_count = sum(row.tier == "ai_enrichment" for row in stored)
    rule_count = len(live) + len(stored) - ai_count
    everything = [] if ai else live
    owners, teams, companies = _choices(db, everything)
    # Unknown filter values are ignored: they change nothing and never answer with an error. A check the reader may
    # not see (a Viewer and licences) is neither offered nor filtered on.
    visible = {key: c for key, c in suggestions.CHECKS.items() if suggestions.can_view(db, user, c.kind)}
    # DDR-015: stored cases carry their own rule keys, so the check strip and the Check filter know both kinds.
    case_counts: dict[str, int] = {}
    for row in stored:
        if row.tier == tier:
            case_counts[row.rule_key] = case_counts.get(row.rule_key, 0) + 1
    case_labels = {key: suggestion_rules.rule_label(key) for key in case_counts}
    chosen_check = check if check in visible or check in case_counts else ""
    owner_id = parse_id(owner)
    owner_id = owner_id if owner_id in {i for i, _ in owners} else None
    company_id = parse_id(company)
    company_id = company_id if company_id in {i for i, _ in companies} else None
    chosen_team = team if team in teams else ""
    if chosen_check or owner_id is not None or chosen_team or company_id is not None:
        # Narrowed from the list already worked out: no second pass over every check (#402).
        found = suggestions.narrow(everything, chosen_check or None, owner_id, chosen_team or None, company_id)
    else:
        found = everything
    owner_text = str(owner_id) if owner_id is not None else ""
    company_text = str(company_id) if company_id is not None else ""
    counts = suggestions.counts(everything)
    checks = [{"label": c.label, "count": counts[key], "current": key == chosen_check,
               "href": _href(key, owner_text, chosen_team, company_text, shown_dismissed)}
              for key, c in visible.items()]
    chosen = [row for row in stored if row.tier == tier]
    if not ai and (chosen_check or owner_id or chosen_team or company_id):
        from app.models import Asset
        if chosen_check:
            chosen = [row for row in chosen if row.rule_key == chosen_check]
        if company_id:
            chosen = [row for row in chosen if row.company_id == company_id]
        if owner_id or chosen_team:
            query = db.query(Asset.id).filter(Asset.company_id == user.company_id)
            if owner_id:
                query = query.filter(Asset.owner_id == owner_id)
            if chosen_team:
                query = query.filter(Asset.owner_group == chosen_team)
            ids = set(db.scalars(query.statement))
            chosen = [row for row in chosen if row.entity_type in {"asset", "certificate"} and row.entity_id in ids]
    assets = {s.record_id for s in found if s.kind == "asset"}
    assets.update(r.entity_id for r in chosen if r.entity_type in {"asset", "certificate"})
    assets.update(inbox_view.observed_target(r) for r in chosen if r.rule_key == "observed_connection")
    offset = ((parse_id(page) or 1) - 1) * inbox_view.PAGE_CAP
    show_reviews = not ai and view == "open" and not (severity or chosen_check or owner_id or chosen_team or company_id)
    pending = {(r.entity_id, inbox_view.observed_target(r)) for r in chosen if r.rule_key == "observed_connection"}
    data = inbox_view.cards_for(db, user, today, chosen, offset)
    for c in data["cards"]:
        c["resolved_text"] = fmt_datetime(c["resolved_at"]) if c["resolved_at"] else ""
        c["snoozed_text"] = fmt_date(date.fromisoformat(c["snoozed_until"])) if c["snoozed_until"] else ""
    def page_href(number):
        return PAGE + "?" + urlencode({**filters.params, "page": str(number)})
    # DDR-015: one list at a time, Cases (the default) or Live checks; AI proposals are cases of their own source.
    # Without a choice, Cases when there are any and otherwise Live checks, so the page never opens on an empty list.
    if ai:
        listing = "cases"
    elif listing not in ("cases", "live"):
        listing = "cases" if data["total"] or not found else "live"
    params = dict(filters.params)
    # Live checks are shown a page at a time too; every count and filter choice above still covers the whole list.
    live_pages = max(1, -(-len(found) // inbox_view.PAGE_CAP))
    live_page = min(parse_id(page) or 1, live_pages)
    live_start = (live_page - 1) * inbox_view.PAGE_CAP
    # Dismissing or bringing back a row returns to the page it was on.
    back_page = str(live_page) if listing == "live" and live_page > 1 and "dismissed" not in params else ""
    if filters.model:
        filters.model["count"] = len(chosen) if listing == "cases" else len(found)
    if listing == "cases":
        per_check, labels = case_counts, sorted(case_labels.items(), key=lambda kv: (-case_counts[kv[0]], kv[1]))
    else:
        per_check, labels = counts, [(key, c.label) for key, c in visible.items()]
    strip = [{"key": key, "label": label, "count": per_check.get(key, 0), "current": key == chosen_check,
              "href": _here(params, check=key)} for key, label in labels]
    return render(
        request, "suggestions.html", filters=filters,
        inventory=evidence_reviews.inventory(db, user, today, filters.active) if show_reviews else (),
        changes=evidence_reviews.changed_relationships(db, user, today, pending) if show_reviews else (),
        cards=data["cards"], may_link=data["may_link"], case_count=data["total"], asset_count=len(assets),
        previous=page_href(offset // inbox_view.PAGE_CAP) if offset else "",
        following=page_href(offset // inbox_view.PAGE_CAP + 2) if offset + data["shown"] < len(chosen) else "",
        ai=ai, ai_enabled=enabled, tier=tier, view=view, severity=severity, rule_count=rule_count, ai_count=ai_count,
        severities=_INBOX_SEVERITIES, nav="suggestions",
        rows=_rows(db, user, found[live_start:live_start + inbox_view.PAGE_CAP], shown_dismissed, live_start + 1),
        live_page=live_page, live_pages=live_pages,
        live_previous=page_href(live_page - 1) if live_page > 1 else "",
        live_following=page_href(live_page + 1) if live_page < live_pages else "",
        total=len(everything), checks=checks, check=chosen_check, owners=owners, owner_id=owner_id, teams=teams,
        team=chosen_team, companies=companies, company_id=company_id, dismissed=shown_dismissed,
        identity_states=[] if filters.active else _identity_states(db, user),
        all_href=_href("", owner_text, chosen_team, company_text, shown_dismissed),
        dismissed_href=_href(chosen_check, owner_text, chosen_team, company_text, not shown_dismissed),
        back=_back_target(_here(dict(filters.params), page=back_page)),
        filtered=bool(chosen_check or owner_id is not None or chosen_team or company_id is not None),
        listing=listing, live_count=len(found), strip=strip, strip_all=_here(params, check=""),
        strip_total=sum(item["count"] for item in strip),
        list_hrefs={"cases": _here(params, list="cases"), "live": _here(params, list="live")},
        status_links=[(label, _here(params, view="" if key == "open" else key)) for key, label in STATUSES
                      if key != "usage" or not ai],
        severity_links=[("Any severity", _here(params, severity=""))]
        + [(value.capitalize(), _here(params, severity=value)) for value in _INBOX_SEVERITIES],
        status_label=dict(STATUSES).get(view, "Open"),
        chips=_chips(params, view, severity, (visible[chosen_check].label if chosen_check in visible else case_labels.get(chosen_check)), dict(owners).get(owner_id), chosen_team,
                     dict(companies).get(company_id)),
        owner_links=[(label, _here(params, owner=str(i))) for i, label in owners],
        team_links=[(t, _here(params, team=t)) for t in teams],
        company_links=[(label, _here(params, company=str(i))) for i, label in companies])


def _chips(params, view, severity, check, owner, team, company) -> list[dict]:
    """DDR-015: the Suggestions filters as Query ribbon pills, each with a plain link that removes it."""
    out = []
    if view != "open":
        # Critical risks and AI proposals are views, not statuses; only Resolved or snoozed is a status.
        field = "Status" if view == "resolved" else "View"
        out.append({"label": f"{field} is {dict(STATUSES).get(view, view)}", "remove_href": _here(params, view="")})
    if severity:
        out.append({"label": f"Severity is {severity.capitalize()}", "remove_href": _here(params, severity="")})
    if check:
        out.append({"label": f"Check is {check}", "remove_href": _here(params, check="")})
    for key, label, value in (("owner", "Owner", owner), ("team", "Team", team), ("company", "Company", company)):
        if value:
            out.append({"label": f"{label} is {value}", "remove_href": _here(params, **{key: ""})})
    return out


@router.post(PAGE + "/dismiss")
def dismiss(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
            _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    back = _back_target(form.get("back"))
    try:
        kind = form.get("kind", "")
        if kind == suggestions.IDENTITY_KIND:
            raw_id = form.get("record_id", "").strip()
            record_id = 0 if raw_id in ("", "0") else parse_id(raw_id)
        else:
            record_id = parse_id(form.get("record_id", ""))
        if record_id is None:
            raise suggestions.SuggestionError("That suggestion does not exist.")
        row = suggestions.dismiss(db, user, form.get("check", ""), kind, record_id,
                                  form.get("reason", ""), form.get("mode", ""), subject=form.get("subject"))
    except suggestions.SuggestionError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    db.commit()
    request.session["flash"] = ("Dismissed until something changes." if row.until is None
                                else f"Snoozed until {fmt_date(row.until)}.")
    return RedirectResponse(back, status_code=303)


@router.post(PAGE + "/restore")
def restore(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
            _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    back = _back_target(form.get("back"))
    try:
        dismissal_id = parse_id(form.get("dismissal_id", ""))
        if dismissal_id is None:
            raise suggestions.SuggestionError("That dismissal does not exist.")
        suggestions.restore(db, user, dismissal_id)
    except suggestions.SuggestionError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse(back, status_code=303)
    db.commit()
    request.session["flash"] = "The suggestion is back on the list."
    return RedirectResponse(back, status_code=303)


# ----------------------------------------------------------------------------- the governance inbox (3.12.0, #522)
INBOX = PAGE + "/inbox"
_INBOX_TIERS = ("deterministic", "ai_enrichment")
_INBOX_SEVERITIES = ("critical", "high", "medium", "low", "info")


def _inbox_href(view: str, tier: str = "", severity: str = "") -> str:
    return INBOX + _query({"view": view if view != "open" else "", "tier": tier, "severity": severity})


def _inbox_back(form: dict[str, str]) -> str:
    view = form.get("view", "")
    tier, severity = form.get("tier", ""), form.get("severity", "")
    back = _inbox_href(view if view in ("open", "critical", "ai", "resolved", "dismissed", "snoozed", "usage") else "open",
                       tier if tier in _INBOX_TIERS else "", severity if severity in _INBOX_SEVERITIES else "")
    extra = urlencode([(k, form[k]) for k in ("expr", "q") if form.get(k)])
    return back + (("&" if "?" in back else "?") + extra if extra else "")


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
            # #1009: the list's own rule, so a case outside the reader's tag limit answers as one that does not exist.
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


# DDR-015: Update case, Record ticket update and Dismiss open as their own short pages (and in the sheet with script),
# so a case row shows two controls. Each page posts to the same route, with the same fields, as the old inline form.
_CASE_FORMS = {"update": "Update case", "ticket": "Record ticket update", "dismiss": "Dismiss"}


def _case_card(request, db, user, suggestion_id: int) -> tuple[dict, bool]:
    from app.collaboration.services import inbox_view
    from app.models import Suggestion

    _require_source(request, db, user, suggestion_id)
    data = inbox_view.cards_for(db, user, today_utc(), [db.get(Suggestion, suggestion_id)])
    return data["cards"][0], data["may_link"]


@router.get(INBOX + "/{suggestion_id}/{form_name}")
def case_form_page(request: Request, suggestion_id: int, form_name: str, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("editor")), view: str = "open", tier: str = "",
                   severity: str = "") -> Response:
    if form_name not in _CASE_FORMS:
        raise HTTPException(404, "That page does not exist.")
    card, may_link = _case_card(request, db, user, suggestion_id)
    allowed = {"update": card.get("can_edit"), "ticket": card.get("can_edit") and may_link,
               "dismiss": card["is_open"] and card["may_act"]}[form_name]
    if not allowed:
        raise HTTPException(403, "You cannot change this case.")
    keep = {"view": view if view in {k for k, _ in STATUSES} | {"ai"} else "open",
            "tier": tier if tier in _INBOX_TIERS else "", "severity": severity if severity in _INBOX_SEVERITIES else ""}
    keep.update({k: v for k in ("expr", "q") if (v := request.query_params.get(k))})
    return render(request, "suggestion_case_form.html", nav="suggestions", title=_CASE_FORMS[form_name],
                  form_name=form_name, c=card, keep=keep, cancel=_inbox_back(keep))


@router.get(PAGE + "/dismiss")
def dismiss_page(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("editor")),
                 check: str = "", kind: str = "", record_id: str = "", subject: str = "", back: str = "") -> Response:
    """DDR-015: the live check's Dismiss form as a page of its own (the sheet with script)."""
    found = None
    for item in suggestions.compute(db, user, today_utc(), utcnow()):
        if item.check == check and item.kind == kind and str(item.record_id) == record_id and (
                kind != suggestions.IDENTITY_KIND or (item.extra.get("subject") or "") == subject):
            found = item
            break
    if found is None or not suggestions.can_dismiss(db, user, found.kind):
        raise HTTPException(404, "That suggestion does not exist.")
    return render(request, "suggestion_dismiss_form.html", nav="suggestions", title="Dismiss", s=found,
                  subject=subject if kind == suggestions.IDENTITY_KIND else "", back=_back_target(back))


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
    from datetime import datetime, timezone

    back = _inbox_back(form)
    try:
        action = form.get("action")
        ticket = None
        if action == "ticket":
            updated = datetime.fromisoformat(form.get("updated", ""))
            ticket = Ticket(form.get("reference", "").strip(), form.get("url", "").strip(),
                            form.get("owner", "").strip(), form.get("state", ""),
                            updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc))
        raw = form.get("revision", "")
        revision = int(raw) if raw.isdecimal() and len(raw) <= 10 else -1
        operational_cases.change(db, user, suggestion_id, action, revision=revision,
                                 reason=form.get("reason", ""), ticket=ticket)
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
        row = suggestion_actions.accept_suggestion(db, suggestion_id, user, overrides, revision=form.get("revision"))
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
        row = suggestion_actions.dismiss_suggestion(db, suggestion_id, user, form.get("reason", ""), revision=form.get("case_revision", "0"))
    except suggestion_actions.SuggestionActionError as exc:
        return _inbox_refused(request, db, exc, back)
    db.commit()
    request.session["flash"] = ("Dismissed. It will not be suggested again for 90 days."
                                if row.rule_key == suggestion_actions.OBSERVED_RULE
                                else "Dismissed. It will not be suggested again unless the risk gets worse.")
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
        row = suggestion_actions.snooze_suggestion(db, suggestion_id, user, days, revision=form.get("case_revision", "0"))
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
        db.rollback()  # nothing is saved when any number is refused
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
