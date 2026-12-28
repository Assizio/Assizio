"""Teams (/teams) and the owner confirmations report (/reports/confirmations), 2.9.0 task W3.

Reading is for every signed-in person; changing a team needs an editor (docs/OWNER-CONFIRMATION-SPEC.md).
The rules (who owns what, who may confirm, what is due) are in app/collaboration/services/confirmations.py and
app/register/services/teams.py, which are FINAL: this module reads the form, calls a service, commits, flashes and
redirects. It runs no query per row: the service functions return what the pages show in a fixed
number of statements.
"""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.ids import parse_id
from app.models import Team, User
from app.security import require_csrf
from app.platform.services import access, companies, entitlements, permissions
from app.register.services import tags as tag_service
from app.collaboration.services import confirmations, records
from app.platform.services import csvio
from app.connectors.services import sightings
from app.register.services import teams, link_picker, list_filters, register_lists
from app.register.services.search_scope import scope_for
from app.register.services import verdict as verdict_service
from app.templating import render
from app.collaboration.routes import discussion
from app.deps import form_fields, get_db, user_dep
from app.models import today_utc

from app.collaboration.services.report_lists import ReportView

router = APIRouter()

TEAMS_PAGE = "/teams"
REPORT_PAGE = "/reports/confirmations"

# Where a team came from, in words (models.Team.source).
SOURCE_LABELS = {
    "manual": "Added by hand",
    "csv": "CSV import",
    "entra": "Entra department",
    "existing": "From an owner group already in use",
}
# How a person came to the team (models.TeamMember.source).
MEMBER_SOURCE_LABELS = {"manual": "By hand", "csv": "CSV import", "entra": "Entra import"}

# The badge classes per confirmation status.
STATUS_TONES = {
    confirmations.STATUS_DUE: "badge warn",
    confirmations.STATUS_DUE_SOON: "badge warn",
    confirmations.STATUS_CONFIRMED: "badge ok",
}


def _team_or_404(db: Session, team_id: int) -> Team:
    team = db.get(Team, team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such team")
    return team


def _back(where: str) -> RedirectResponse:
    return RedirectResponse(where, status_code=303)


def _filtered_href(path: str, field: str, value: str) -> str:
    expr = list_filters.encode({"v": 1, "root": {"match": "all", "children": [{"field": field, "op": "is", "values": [value]}]}})
    return f"{path}?{urlencode([('expr', expr)])}"


# ------------------------------------------------------------------ the teams pages
@router.get("/teams")
def teams_page(request: Request, db: Session = Depends(get_db),
               user: User = Depends(user_dep("viewer"))) -> Response:
    """Every team, where it came from, and how many members and assets it has."""
    # #403: edit on people (a custom role too), and nobody limited by tag: the add forms are refused for them.
    redirect = register_lists.redirect(db, user, "teams", request)
    if redirect:
        return redirect
    params = request.query_params
    scope = scope_for(user)
    query = register_lists.apply(db, scope, "teams", params, db.query(Team))
    if params.get("q"):
        query = query.filter(Team.name.icontains(params["q"].strip(), autoescape=True))
    total = query.count()
    page = min(max(1, parse_id(params.get("page")) or 1), max(1, (total + 49) // 50))
    items = query.order_by(Team.name_key, Team.id).offset((page - 1) * 50).limit(50).all()
    controls = register_lists.controls(db, user, "teams", "/teams", params, total)
    can_view_people = scope.allows("person") and scope.allows("team")
    can_view_assets = scope.allows("asset") and scope.allows("team")
    member_links = {t.id: _filtered_href("/people", "team", str(t.id)) for t in items} if can_view_people else {}
    asset_links = {t.id: _filtered_href("/assets", "team", t.name) for t in items} if can_view_assets else {}
    return render(request, "teams_list.html", nav="teams", rows=teams.team_counts(db, items, scope),
                  controls=controls, source_labels=SOURCE_LABELS, page=page, total=total,
                  member_links=member_links, asset_links=asset_links, can_view_assets=can_view_assets,
                  prev_url=request.url.include_query_params(page=page-1) if page > 1 else None,
                  next_url=request.url.include_query_params(page=page+1) if page * 50 < total else None,
                  is_editor=permissions.can(db, user, "people", "edit") and access.current(db) is None)


@router.get("/teams/new")
def new_team_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor", unlimited=True))) -> Response:
    """Standalone New team form (no-JS path for the New team sheet on /teams)."""
    return render(request, "team_form.html", nav="teams")


@router.post("/teams/new")
def create_team(request: Request, db: Session = Depends(get_db), form: dict = Depends(form_fields),
                user: User = Depends(user_dep("editor", unlimited=True)), _csrf: object = Depends(require_csrf)) -> Response:
    """Add a team by hand."""
    team, errors = teams.create(db, form.get("name", ""), user.email, company_id=companies.own_company(db, user))
    if errors:
        db.rollback()
        request.session["flash"] = errors[0]
        return _back(TEAMS_PAGE)
    assert team is not None
    db.commit()
    request.session["flash"] = f"Team {team.name} added."
    return _back(f"{TEAMS_PAGE}/{team.id}")


@router.get("/teams/{team_id}")
def team_page(team_id: int, request: Request, db: Session = Depends(get_db),
              user: User = Depends(user_dep("viewer"))) -> Response:
    """One team: its members, the assets it owns, and the forms to change it."""
    team = _team_or_404(db, team_id)
    from sqlalchemy import func
    from sqlalchemy.orm import contains_eager

    from app.models import Asset, TeamMember
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue

    scope = scope_for(user)
    query = (db.query(TeamMember).join(TeamMember.user).options(contains_eager(TeamMember.user))
             .filter(TeamMember.team_id == team.id, User.company_id == user.company_id))
    fields = [Field("name", "Name", "text", User.display_name), Field("email", "Email", "text", User.email),
              Field("source", "How they joined", "choice", TeamMember.source, tuple(MEMBER_SOURCE_LABELS.items()))]
    members = queue(db, user, request, "team_members", query, fields,
                    dict(name="Name", email="Email", source="How they joined"), [User.display_name, User.email],
                    (User.display_name, User.email, User.id))
    member_count = query.count()
    asset_count = (scope.restrict("asset", db.query(Asset))
                   .filter(func.lower(func.btrim(Asset.owner_group)) == team.name_key).count())
    limited = access.current(db) is not None
    return render(request, "team_detail.html", nav="teams", team=team, members=members.pop("rows"), member_count=member_count, **members,
                  assets=asset_count,
                  **(link_picker.people_for(db, user, request.query_params, team)
                     if permissions.can(db, user, "people", "edit") and not limited else {}),
                  verdict=verdict_service.team_verdict(member_count, asset_count),  # record header (2.26.0)
                  source_labels=SOURCE_LABELS, member_source_labels=MEMBER_SOURCE_LABELS,
                  is_editor=permissions.can(db, user, "people", "edit") and not limited,
                  # 2.44.0: the team's limit tags; unlimited Admins set them (docs/TAG-ACCESS-SPEC.md, design call 14).
                  team_limits=tag_service.limits_of(db, team=team), all_tags=tag_service.all_tags(db),
                  can_set_limits=(
                      user.role == "admin"
                      and not limited
                      and request.app.state.extensions.has("ee.intelligence")
                      and entitlements.active_can_write(entitlements.INTELLIGENCE)
                  ),
                  **discussion.thread_context(db, request, user, "team", team.id))


@router.post("/teams/{team_id}/members")
def add_member(team_id: int, request: Request, db: Session = Depends(get_db), form: dict = Depends(form_fields),
               user: User = Depends(user_dep("editor", unlimited=True)), _csrf: object = Depends(require_csrf)) -> Response:
    """Add a person to the team."""
    team = _team_or_404(db, team_id)
    chosen = parse_id(form.get("user_id"))
    person = db.get(User, chosen) if chosen else None
    if person is None or not person.is_active or person.company_id != user.company_id:
        request.session["flash"] = "Choose a person from the list."
        return _back(f"{TEAMS_PAGE}/{team.id}")
    try:
        added = teams.add_member(db, team, person, user.email, actor_user=user)
    except teams.LimitedTeamError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    if added:
        request.session["flash"] = f"{person.email} added to {team.name}."
    else:
        request.session["flash"] = f"{person.email} is already a member."
    db.commit()
    return _back(f"{TEAMS_PAGE}/{team.id}")


@router.post("/teams/{team_id}/members/{user_id}/delete")
def remove_member(team_id: int, user_id: int, request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor", unlimited=True)), _csrf: object = Depends(require_csrf)) -> Response:
    """Take a person out of the team."""
    team = _team_or_404(db, team_id)
    person = db.query(User).filter_by(id=user_id, company_id=user.company_id).first()
    try:
        removed = person is not None and teams.remove_member(db, team, user_id, user.email, user)
    except teams.LimitedTeamError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return _back(f"{TEAMS_PAGE}/{team.id}")
    if not removed:
        db.rollback()
        request.session["flash"] = "That person is not a member of this team."
        return _back(f"{TEAMS_PAGE}/{team.id}")
    assert person is not None
    db.commit()
    request.session["flash"] = f"{person.email} removed from {team.name}."
    return _back(f"{TEAMS_PAGE}/{team.id}")


def _refuse_shared(request: Request, team: Team) -> Response:
    """#1008: a team is every company's to use, but not one company's to rename or delete under another."""
    request.session["flash"] = (f"{team.name} is not your company's alone, so it cannot be renamed or deleted here.")
    return _back(f"{TEAMS_PAGE}/{team.id}")


@router.post("/teams/{team_id}/rename")
def rename_team(team_id: int, request: Request, db: Session = Depends(get_db), form: dict = Depends(form_fields),
                user: User = Depends(user_dep("editor", unlimited=True)), _csrf: object = Depends(require_csrf)) -> Response:
    """Rename the team; its assets move with it."""
    team = _team_or_404(db, team_id)
    if records.others_team(db, user, team):
        return _refuse_shared(request, team)
    try:
        errors = teams.rename(db, team, form.get("name", ""), user.email, actor_user=user)
    except teams.LimitedTeamError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from None
    if errors:
        db.rollback()
        request.session["flash"] = errors[0]
        return _back(f"{TEAMS_PAGE}/{team.id}")
    db.commit()
    request.session["flash"] = f"Team {team.name} renamed."
    return _back(f"{TEAMS_PAGE}/{team.id}")


@router.post("/teams/{team_id}/delete")
def delete_team(team_id: int, request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("editor", unlimited=True)), _csrf: object = Depends(require_csrf)) -> Response:
    """Delete a team that owns no assets."""
    team = _team_or_404(db, team_id)
    if records.others_team(db, user, team):
        return _refuse_shared(request, team)
    errors = teams.delete(db, team, user.email)
    if errors:
        db.rollback()
        request.session["flash"] = errors[0]
        return _back(f"{TEAMS_PAGE}/{team.id}")
    db.commit()
    request.session["flash"] = f"Team {team.name} deleted."
    return _back(TEAMS_PAGE)


# ------------------------------------------------------------------ the owner confirmations report
def _status_filter(request: Request) -> str:
    """The status query parameter, or "" when it is absent or unknown."""
    value = request.query_params.get("status", "")
    return value if value in confirmations.STATUS_LABELS else ""


def _confirmations_csv(rows: list[confirmations.ReportRow], *, include_people: bool = True) -> str:
    """The report rows as CSV (dates ISO). csvio.to_csv neutralises formula-like cells (review fix)."""
    header = ["asset_tag", "name", "owner", "owner_type", "status", "next_due", "last_confirmed", "confirmed_by", "how"]
    table = []
    for row in rows:
        last = row.last
        owner = row.owner_label if (include_people or row.owner_kind != "person") else ""
        actor = last.actor if (last and (include_people or last.kind == confirmations.KIND_AUTOMATIC)) else ""
        table.append([
            row.asset.asset_tag, row.asset.name, owner, row.owner_kind, row.status,
            row.asset.next_review.isoformat() if row.asset.next_review else "",
            last.confirmed_at.date().isoformat() if last else "",
            actor,
            confirmations.KIND_LABELS.get(last.kind, last.kind) if last else "",
        ])
    return csvio.to_csv(header, table)


def _csv_download(text: str, filename: str) -> Response:
    """A CSV download as an attachment (the pattern in app/reporting/routes/reports.py)."""
    return Response(
        content=text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _redact_confirmations(rows: list[confirmations.ReportRow], owners: list[confirmations.OwnerSummary]):
    from dataclasses import replace
    from types import SimpleNamespace
    from typing import Any

    redacted_rows = []
    for row in rows:
        last = row.last
        redacted_last: Any = last
        if last is not None and last.kind != confirmations.KIND_AUTOMATIC:
            redacted_last = SimpleNamespace(confirmed_at=last.confirmed_at, kind=last.kind, tool=last.tool,
                                            actor="Restricted")
        redacted_rows.append(replace(
            row,
            owner_label="Restricted" if row.owner_kind == "person" else row.owner_label,
            last=redacted_last,
        ))
    redacted_owners = [owner for owner in owners if owner.kind != "person"]
    return redacted_rows, redacted_owners


@router.get("/reports/confirmations")
def confirmations_report(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("viewer"))) -> Response:
    """Who has and has not confirmed they still hold their assets."""
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This report is not available to you.")
    view = ReportView(db, user, request, "confirmations", confirmations.STATUS_LABELS)
    chosen = view.chosen
    page = parse_id(view.params.get("page")) or 1
    owners_page = parse_id(request.query_params.get("owners")) or 1
    rows, owners, counts, owners_more = confirmations.report_page(
        db, today_utc(), chosen, page=page, owners_page=owners_page, scope=scope_for(user), clause=view.clause)
    if not permissions.can(db, user, "people", "view"):
        rows, owners = _redact_confirmations(rows, owners)
    total = sum(counts.values())
    # The tab counts come from the unfiltered rows, so each tab shows what the others counted.
    tabs = [{"href": REPORT_PAGE, "label": "All", "count": total, "current": chosen == ""}]
    for key in (confirmations.STATUS_DUE, confirmations.STATUS_DUE_SOON, confirmations.STATUS_CONFIRMED):
        tabs.append({"href": f"{REPORT_PAGE}?status={key}", "label": confirmations.STATUS_LABELS[key],
                     "count": counts.get(key, 0), "current": chosen == key})
    return render(request, "report_confirmations.html", nav="confirmations_report",
                  rows=rows, page=page, more=page * confirmations.REPORT_PAGE < (counts.get(chosen, 0) if chosen else total),
                  owners_page=owners_page, owners_more=owners_more,
                  owners=owners, tabs=tabs,
                  **view.context(db, user, tabs, counts.get(chosen, 0) if chosen else total),
                  status_labels=confirmations.STATUS_LABELS, kind_labels=confirmations.KIND_LABELS,
                  status_tones=STATUS_TONES, tool_labels=sightings.TOOL_LABELS)


@router.get("/reports/confirmations.csv")
def confirmations_csv(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(user_dep("viewer"))) -> Response:
    """The same report as a CSV download; the status filter carries over."""
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This report is not available to you.")
    view = ReportView(db, user, request, "confirmations", confirmations.STATUS_LABELS)
    rows, _, _, _ = confirmations.report_page(db, today_utc(), view.chosen, clause=view.clause,
                                               scope=scope_for(user), summary=False)
    return _csv_download(
        _confirmations_csv(rows, include_people=permissions.can(db, user, "people", "view")),
        f"confirmations-{today_utc().isoformat()}.csv",
    )
