"""Keep list preferences private and expand a view before the adapter validates its filters."""
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import or_, select
from starlette.datastructures import QueryParams

from app.ids import parse_id
from app.models import ListView, SignInAccount, Team, TeamMember, User
from app.platform.services import access, permissions
from app.register.services import areas, asset_filters, filter_values, list_filters, saved_filters
from app.register.services.search_scope import scope_for

STAFF = {"notifications", "my_assets", "search"}
ASSETS = {"assets", *("assets_" + area for area in areas.AREAS)}
KINDS = {"renewals": "contract", "contracts": "contract", "requests": "request", "teams": "team", "people": "person",
         "locations": "location", "suppliers": "supplier", "licences": "licence", "licence_assignments": "licence"}
PRIVATE = {"missing_vcenter", "missing_azure", "missing_configmgr",
           "account_assistants", "audit", "access_reviews", "my_assets", "notifications"}
OTHER = {"trends", "audit_pack", "supplier_devices", "service_gaps", "explorer_start",
         "home", "suggestions", "software", "software_devices", "software_report", "software_usage",
         "discovery", "coverage", "coverage_gaps", "report_results", "explorer", "leavers", "business_apps",
         "services", "confirmations", "checkouts", "repairs", "moves", "stock", "stock_takes", "stock_results",
         "disposals", "mailboxes", "directory", "sharepoint", "team_members"}
ADMIN = {"admin_email_log", "admin_integration_runs", "admin_observed_connections", "admin_users", "admin_service_accounts", "admin_tokens", "admin_integrations", "admin_assistants",
         "admin_end_users", "admin_problem_reports"}


def _allowed(db, user, key):
    if not isinstance(user, User) or not user.is_active or not user.id or user.id < 0:
        return False
    if key in STAFF:
        return True
    if user.role == "staff":
        return False
    if key in ADMIN:
        return user.role == "admin" and not access.is_limited(db, user)
    if key in ASSETS or key in KINDS:
        return scope_for(user).allows(KINDS.get(key, "asset"))
    if key == "print_register":
        return user.role in ("admin", "editor", "viewer")
    if key == "audit":
        return user.role in ("admin", "editor") and not access.is_limited(db, user)
    if key == "access_reviews":
        return user.role == "admin" and not access.is_limited(db, user)
    if key.startswith("missing_") and key in PRIVATE:
        if user.role == "custom":
            grants = permissions.grants_of(db, user)
            return bool(grants and "see_reports" in grants.actions and permissions.can(db, user, "assets"))
        return user.role in ("admin", "editor")
    if key in {"report_results", "audit_pack", "service_gaps", "checkouts", "confirmations", "leavers"}:
        if user.role == "custom":
            grants = permissions.grants_of(db, user)
            return (grants is not None and "see_reports" in grants.actions
                    and (key != "leavers" or permissions.can(db, user, "people")))
        return key != "leavers" or user.role in ("editor", "admin")
    if key in {"directory", "mailboxes", "sharepoint"}:
        return user.role in ("custom", "admin", "editor") and permissions.can(
            db, user, "sites" if key == "sharepoint" else "apps")
    if key == "team_members":
        return scope_for(user).allows("team")
    if key == "supplier_devices":
        return scope_for(user).allows("supplier") and scope_for(user).allows("asset")
    if key in {"account_assistants", "explorer_start", "explorer"}:
        return True
    return key in OTHER and scope_for(user).allows("asset")


_DEFAULTED = "list_views.defaulted"


def _mine(db, user, key):
    return db.query(ListView).filter_by(user_id=user.id, company_id=user.company_id, list_key=key)


def _shareable(key):
    return key not in ADMIN | PRIVATE


def _visible(db, user, key):
    query = db.query(ListView).filter_by(company_id=user.company_id, list_key=key).filter(ListView.name_key != "")
    own = ListView.user_id == user.id
    if not _shareable(key):
        return query.filter(own)
    member = select(TeamMember.team_id).where(TeamMember.user_id == user.id)
    # A past grant lapses immediately if the sender leaves the team, company or sharing role.
    grant = (select(TeamMember.id).join(User, User.id == TeamMember.user_id)
             .join(SignInAccount, SignInAccount.person_id == User.id)
             .where(TeamMember.user_id == ListView.user_id, TeamMember.team_id == ListView.team_id,
                    User.company_id == user.company_id, User.is_active, SignInAccount.role.in_(("admin", "editor"))))
    return query.filter(or_(own, ListView.team_id.in_(member) & grant.exists()))


def explicit(db, user, key, params):
    """An export or bulk operation never inherits a personal default."""
    if "saved_view" not in params:
        return params
    if key == "assets" and params.get("area"):
        key = "assets_" + params["area"]
    return resolve(db, user, key, params)


def resolve(db, user, key, params):
    db.info.get(_DEFAULTED, {}).pop((user.id, key), None)  # only this call's answer may be reused
    params = QueryParams(params)
    if not _allowed(db, user, key):
        if "saved_view" in params:
            raise HTTPException(404, "View unavailable. Go to Home and choose another list.")
        return params
    if "saved_view" in params:
        ident = parse_id(params["saved_view"])
        row = _visible(db, user, key).filter(ListView.id == ident).one_or_none() if ident else None
        if not row or set(params) - {"saved_view", "area", "page", "projection"} or len(params.getlist("saved_view")) != 1:
            raise HTTPException(404, "View unavailable. Choose All to start again.")
        return QueryParams(QueryParams(row.query).multi_items() +
                           [(k, v) for k, v in params.multi_items() if k in ("page", "projection")])
    if "all" in params or "columns" in params:
        return params
    rows = _mine(db, user, key).filter(or_(ListView.is_default, ListView.name_key == "")).all()
    # options() asks the same question for the same request; keep the answer on the session for it.
    db.info.setdefault(_DEFAULTED, {})[(user.id, key)] = bool(rows)
    if not params:
        default = next((item for item in rows if item.is_default), None)
        if default:
            return QueryParams(default.query)
    preference = next((item for item in rows if not item.name_key), None)
    return QueryParams(params.multi_items() + QueryParams(preference.query).multi_items()) if preference else params


def _teams(db, user, key):
    if not _shareable(key) or user.role not in ("admin", "editor"):
        return []
    return (db.query(Team.id, Team.name).join(TeamMember).filter(TeamMember.user_id == user.id)
            .order_by(Team.name_key, Team.id).limit(100).all())


def options(db, user, key, action):
    if not _allowed(db, user, key):
        return {}
    teams = [{"value": str(i), "label": label} for i, label in _teams(db, user, key)]
    area = {"area": key[7:]} if key in ASSETS and key != "assets" else {}
    views = [{"label": row.name, "id": row.id, "shared": row.user_id != user.id,
              "href": action + "?" + urlencode(dict(area, saved_view=row.id))}
             for row in _visible(db, user, key).order_by(ListView.name_key, ListView.id).limit(100)]
    # A default view or column preference changes the bare list, so All must say all=1 to bypass it.
    defaulted = db.info.get(_DEFAULTED, {}).pop((user.id, key), None)
    if defaulted is None:
        defaulted = _mine(db, user, key).filter(or_(ListView.is_default, ListView.name_key == "")).first() is not None
    return dict(views=views, teams=teams, can_share=bool(teams), defaulted=defaulted,
                save_url="/list-views?" + urlencode({"action": action}))


def save(db, user, key, form):
    if not _allowed(db, user, key):
        raise HTTPException(403, "This list is unavailable. Go to Home and choose another list.")
    raw = form.get("query", "")
    if len(raw) > 24000 or len(raw.split("&")) > 250:
        raise ValueError("Shorten the view before saving.")
    params = QueryParams(raw)
    if any(chr(0) in k + v for k, v in params.multi_items()) or set(params) & {
        "saved_view", "csrf_token", "select", "selected", "alert", "coverage", "projection"
    }:
        raise ValueError("Remove one-off actions before saving a view.")
    params = QueryParams([(k, v) for k, v in params.multi_items() if k not in ("page", "all")])
    preference = form.get("preference") == "1"
    default = not preference and form.get("default") == "1"
    name = "" if preference else saved_filters.clean_name(form.get("name"))
    team = parse_id(form.get("team_id"))
    if form.get("team_id") and (preference or team not in dict(_teams(db, user, key))):
        raise HTTPException(403, "Choose a team you can share with.")
    if key in ASSETS:
        if (asset_filters.unknown_params(params, ("columns", "sort", "dir", "area", "comparison_at"))
                or key != ("assets_" + params["area"] if params.get("area") else "assets")):
            raise ValueError("Check the asset area and filter names.")
        scoped = filter_values.permitted("assets", params, scope_for(user), strict=True)
        asset_filters.parse(db, scoped, strict=True)
    elif "expr" in params:
        list_filters.parse(params, None)
    if preference and not params.get("columns"):
        raise ValueError("Choose columns first.")
    if not params:
        raise ValueError("Choose a filter or columns first.")
    # Serialise replacements and the per-person cap, including the first save.
    db.query(User.id).filter(User.id == user.id).with_for_update().one()
    mine = _mine(db, user, key)
    row = mine.filter_by(name_key=name.lower()).one_or_none()
    if default:
        mine.filter_by(is_default=True).update({"is_default": False})
    if row is None:
        if not preference and mine.filter(ListView.name_key != "").count() >= saved_filters.MAX_PER_PERSON:
            raise ValueError("Replace an existing view or remove one first.")
        row = ListView(company_id=user.company_id, user_id=user.id, list_key=key, name_key=name.lower())
        db.add(row)
    row.name, row.team_id, row.is_default = name, team, default
    row.query = urlencode({"columns": params["columns"]}) if preference else str(params)
    db.flush()
    return params
