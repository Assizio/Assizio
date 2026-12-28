"""SQL filters and ordered columns shared by register tables, selection and downloads."""
from urllib.parse import urlencode

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from sqlalchemy import case, or_, select
from starlette.datastructures import QueryParams

from app import constants
from app.models import (Asset, BusinessApplication, BusinessService, Contract, Location, SoftwareRequest,
                        Supplier, Team, TeamMember, User)
from app.register.services import asset_fields, list_filters, list_views
from app.register.services.list_filters import Column, Field
from app.register.services.search_scope import scope_for

LABELS = {
    "contracts": dict(name="Name", kind="Kind", supplier="Supplier", owner="Owner", end_date="Ends",
                      status="Status", annual_cost="Annual cost"),
    "requests": dict(application_name="Application", fs_ticket="Ticket", application_type="Type", decision="Decision",
                     decision_date="Decision date", reviews="Reviews", asset="Asset"),
    "people": dict(display_name="Name", email="Email", department="Department", role="Role", is_active="Active",
                   entra_account_state="Entra account", assets="Assets owned"),
    "locations": dict(name="Name", kind="Kind", address="Address", assets="Assets"),
    "teams": dict(name="Team", source="Where it came from", members="Members", assets="Assets"),
    "business_apps": dict(name="Name", status="Status", hosting_type="Hosting", owner="Owner",
                          criticality="Criticality", flags="Governance"),
    "services": dict(name="Name", status="Status", owner="Owner", criticality="Criticality",
                     rto_minutes="RTO", rpo_minutes="RPO", flags="Gaps"),
}


# DDR-020: columns left out of a list's default set so it fits at 1440 px. They stay under Columns.
# DDR-020: columns that start under Columns, so each list fits at 1440 px with the side panel open.
HIDDEN_BY_DEFAULT = {"people": ("email", "is_active"), "contracts": ("kind",)}


def _people_team_clause(op, values):
    links = TeamMember.__table__.c
    if op in ("empty", "not_empty"):
        member = User.id.in_(select(links.user_id))
        return ~member if op == "empty" else member
    ids = {int(v) for v in values}
    in_team = User.id.in_(select(links.user_id).where(links.team_id.in_(ids)))
    return ~in_team if op in ("is_not", "none_of") else in_team


def fields(db, scope, key):
    def choice(name, label, col, values):
        return Field(name, label, "choice", col, tuple(values.items()))

    if key == "contracts":
        result = [Field("name", "Name", "text", Contract.name),
                  Field("reference", "Reference", "text", Contract.reference),
                  choice("kind", "Kind", Contract.kind, constants.CONTRACT_KINDS),
                  choice("status", "Status", Contract.status, constants.RENEWAL_STATUSES),
                  Field("start_date", "Starts", "date", Contract.start_date),
                  Field("end_date", "Ends", "date", Contract.end_date),
                  Field("annual_cost", "Annual cost", "number", Contract.annual_cost),
                  Field("auto_renew", "Auto-renew", "boolean", Contract.auto_renew)]
        for name, label, col, kind in (("owner", "Owner", Contract.owner_id, "person"),
                                       ("supplier", "Supplier", Contract.supplier_id, "supplier")):
            if scope.allows(kind):
                query = choices_query(db, scope, name)
                result.append(Field(name, label, "choice", col, choices(query), "Contract",
                                    "/contracts/filter-values/" + name, asset_fields._validator(query),
                                    resolve_labels=lambda values, query=query: asset_fields._labels(query, values)))
        return result
    if key == "requests":
        return [Field("application_name", "Application", "text", SoftwareRequest.application_name),
                Field("requester_email", "Requester email", "text", SoftwareRequest.requester_email),
                Field("fs_ticket", "Ticket", "text", SoftwareRequest.fs_ticket),
                choice("application_type", "Type", SoftwareRequest.application_type, constants.APPLICATION_TYPES),
                choice("decision", "Decision", SoftwareRequest.decision, constants.REQUEST_DECISIONS),
                Field("decision_date", "Decision date", "date", SoftwareRequest.decision_date)]
    if key == "people":
        result = [Field("display_name", "Name", "text", User.display_name), Field("email", "Email", "text", User.email),
                  Field("department", "Department", "text", User.department),
                  Field("is_active", "Active", "boolean", User.is_active)]
        if scope.allows("team"):
            query = choices_query(db, scope, "team")
            result.append(Field("team", "Team", "choice", None, choices(query), "",
                                "/people/filter-values/team", asset_fields._validator(query),
                                compile=_people_team_clause,
                                resolve_labels=lambda values, query=query: asset_fields._labels(query, values)))
        return result
    if key == "locations":
        return [Field("name", "Name", "text", Location.name), Field("kind", "Kind", "text", Location.kind),
                Field("address", "Address", "text", Location.address)]
    if key == "teams":
        # Matched only on the teams whose description the reader may read (#1008).
        words = case((scope.company_clause(Team.notes_company_id), Team.description), else_="")
        return [Field("name", "Team", "text", Team.name), Field("description", "Description", "text", words),
                Field("source", "Source", "text", Team.source)]
    if key == "business_apps":
        return [Field("name", "Name", "text", BusinessApplication.name),
                choice("status", "Status", BusinessApplication.status, constants.APP_STATUSES),
                choice("hosting_type", "Hosting", BusinessApplication.hosting_type, constants.APP_HOSTING_TYPES),
                Field("criticality", "Criticality", "number", BusinessApplication.criticality)]
    if key == "services":
        return [Field("name", "Name", "text", BusinessService.name),
                Field("description", "Description", "text", BusinessService.description),
                choice("status", "Status", BusinessService.status, constants.SERVICE_STATUSES),
                Field("criticality", "Criticality", "number", BusinessService.criticality),
                Field("rto_minutes", "RTO (minutes)", "number", BusinessService.rto_minutes),
                Field("rpo_minutes", "RPO (minutes)", "number", BusinessService.rpo_minutes)]
    raise list_filters.FilterError("Choose an available list.")


def choices_query(db, scope, key):
    if key == "supplier" and scope.allows("supplier"):
        return db.query(Supplier.id, Supplier.name)
    if key == "owner" and scope.allows("person"):
        return db.query(User.id, User.display_name).filter(User.company_id == scope.company_id)
    if key == "team" and scope.allows("team"):
        return db.query(Team.id, Team.name)
    raise HTTPException(403, "Field unavailable. Return to the list and choose another filter.")


def choices(query, q=""):
    ident, name = (c["expr"] for c in query.column_descriptions)
    if q:
        query = query.filter(name.icontains(q[:100], autoescape=True))
    return [(str(i), label) for i, label in query.order_by(name, ident).limit(50)]


def columns(scope, key):
    allowed = dict(LABELS[key])
    for name, kind in (("owner", "person"), ("supplier", "supplier"), ("asset", "asset"), ("assets", "asset")):
        if not scope.allows(kind):
            allowed.pop(name, None)
    return [Column(name, label, i == 0) for i, (name, label) in enumerate(allowed.items())]


def redirect(db, user, key, request):
    params = list_views.resolve(db, user, key, request.query_params)
    if params != request.query_params:
        return RedirectResponse(request.url.path + "?" + str(params), status_code=303)


def extra(params):
    return [(k, v) for k, v in params.multi_items() if k in ("expr", "columns")]


def apply(db, scope, key, params, query):
    if key == "people":
        query = query.filter(User.company_id == scope.company_id)
    if key == "contracts":
        query = query.filter(Contract.company_id == scope.company_id)
    if key == "requests":
        linked = SoftwareRequest.asset_id.in_(select(Asset.id).where(scope.asset_clause()))
        query = query.filter(linked if scope.tag_limit is not None else or_(SoftwareRequest.asset_id.is_(None), linked))
    if key in ("services", "business_apps"):
        model = BusinessService if key == "services" else BusinessApplication
        query = query.filter(model.company_id == scope.company_id)
    if "expr" not in params:
        return query
    try:
        registry = fields(db, scope, key)
        return query.filter(list_filters.predicate(list_filters.parse(params, registry), registry))
    except list_filters.FilterError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None


def controls(db, user, key, path, params, total, **extras):
    scope = scope_for(user)
    cols = columns(scope, key)
    active = QueryParams([(k, v) for k, v in params.multi_items() if k not in
                          ("ids", "select", "all_matching", "select_page", "projection", "query")])
    if key == "contracts":
        exports = [(k, v) for k, v in active.multi_items() if k not in ("page", "columns", "fb", "fbq", "fbop")]
        full = "/export/contracts.csv?" + urlencode(exports)
        selected = list_filters.selected_columns(active, cols, [c.key for c in cols])
        extras.update(full_export_url=full, visible_export_url=full + "&projection=visible&columns=" + ",".join(selected))
    defaults = [c.key for c in cols if c.key not in HIDDEN_BY_DEFAULT.get(key, ())]
    model = list_filters.controls(key, path, active, fields(db, scope, key), cols, defaults, total,
                                  all_url=path + "?all=1", **list_views.options(db, user, key, path), **extras)
    # Keep the chosen columns, but never reapply a personal default or a legacy filter on reset.
    if "columns" in active:
        model["clear_filters_url"] = path + "?" + urlencode({"columns": ",".join(model["selected"])})
    else:
        model["clear_filters_url"] = model["all_url"] if model.get("defaulted") else path
    return model
