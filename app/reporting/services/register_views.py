"""Renewal bands and printable register, using the same controls as their source lists."""
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy.orm import joinedload, selectinload
from starlette.datastructures import QueryParams

from app import constants
from app.ids import parse_id
from app.models import Asset, Contract, today_utc
from app.register.services import asset_filters, categories, evidence_lists, filter_values, list_filters as lf
from app.register.services.assets import like_pattern
from app.register.services.search_scope import scope_for
from app.reporting.services import metrics, reports
from app.templating import render

RENEWALS_PAGE = 100  # contracts to a page, across the bands


def renewals(request, db, user):
    from app.register.routes.contracts import group_renewals
    from app.register.services import list_views

    scope = scope_for(user)
    if not scope.allows("contract"):
        raise HTTPException(403, "Contract access required.")
    params = evidence_lists.resolve(db, user, "renewals", request.query_params)
    today = today_utc()
    fields = [lf.Field("name", "Contract", "text", Contract.name),
              lf.Field("kind", "Kind", "choice", Contract.kind, tuple(constants.CONTRACT_KINDS.items())),
              lf.Field("status", "Status", "choice", Contract.status, tuple(constants.RENEWAL_STATUSES.items())),
              lf.Field("auto_renew", "Auto-renew", "boolean", Contract.auto_renew),
              lf.Field("end_date", "Ends", "date", Contract.end_date),
              lf.Field("annual_cost", "Annual cost", "number", Contract.annual_cost)]
    labels = {"name": "Contract", "kind": "Kind"}
    if scope.allows("person"):
        labels["owner"] = "Owner"
    labels.update(end_date="Ends", notice="Notice by", annual_cost="Annual cost")
    columns = [lf.Column(k, v, k == "name") for k, v in labels.items()]
    try:
        expression = lf.predicate(lf.parse(params, fields), fields)
    except lf.FilterError as exc:
        raise HTTPException(400, "View paused. " + str(exc)) from None
    query = db.query(Contract).filter(Contract.company_id == user.company_id,
                                      metrics.renewal_window_clause(365, today), expression)
    if params.get("q"):
        query = query.filter(Contract.name.ilike(like_pattern(params["q"]), escape=chr(92)))
    if "owner" in labels:
        query = query.options(joinedload(Contract.owner))
    contracts = query.order_by(Contract.end_date, Contract.name, Contract.id).all()
    groups = group_renewals(contracts, today)
    # A page at a time, in the order shown; each band's count and subtotal still cover the whole band.
    pages = max(1, -(-len(contracts) // RENEWALS_PAGE))
    page = min(parse_id(request.query_params.get("page", "")) or 1, pages)
    left, room = (page - 1) * RENEWALS_PAGE, RENEWALS_PAGE
    for group in groups:
        found = group["contracts"][left:left + room]
        left, room = max(0, left - len(group["contracts"])), room - len(found)
        group["rows"] = [{"contract": c, "notice": reports.renewal_notice_date(c)} for c in found]
    groups = [group for group in groups if group["rows"] or not group["contracts"]]
    options = list_views.options(db, user, "renewals", "/renewals")
    controls = lf.controls("renewals", "/renewals", params, fields, columns, list(labels), len(contracts), **options)
    def page_url(number):
        return evidence_lists.page_url("/renewals", params, number)

    return render(request, "renewals.html", nav="renewals", groups=groups, controls=controls, labels=labels,
                  page=page, pages=pages, prev_url=page_url(page - 1) if page > 1 else "",
                  next_url=page_url(page + 1) if page < pages else "")


def print_register(request, db, user, include_disposed=""):
    from app.reporting.routes.exports import _register_sections, estate_slices

    scope = scope_for(user)
    if not scope.allows("asset"):
        raise HTTPException(403, "Asset access required.")
    params = evidence_lists.resolve(db, user, "print_register", request.query_params)
    include = params.get("include_disposed", include_disposed)
    if include not in ("", "1") or any(len(params.getlist(k)) > 1 for k in params):
        raise HTTPException(400, "Choose one register selection.")
    filters = {k: params[k] for k in ("expr", "q") if k in params}
    if include != "1":
        filters["not_stage"] = "disposed"
    try:
        allowed = filter_values.permitted("assets", QueryParams(filters), scope, strict=True)
        parsed = asset_filters.parse(db, allowed, strict=True)
    except (asset_filters.FilterError, filter_values.FilterRefused) as exc:
        raise HTTPException(400, "View paused. " + str(exc)) from None
    query = asset_filters.asset_query(db, parsed).filter(scope.asset_clause(), Asset.company_id == user.company_id)
    if include != "1":
        query = query.filter(Asset.lifecycle_stage != "disposed")
    labels = {"asset_tag": "Tag", "name": "Name"}
    if scope.allows("person"):
        labels["owner"] = "Owner"
        query = query.options(selectinload(Asset.owner))
    labels.update(classification="Classification", ratings="C / I / A", stage="Lifecycle stage")
    if scope.allows("location"):
        labels["location"] = "Location"
        query = query.options(selectinload(Asset.location))
    labels["next_review"] = "Next review"
    assets = query.order_by(None).order_by(Asset.category, Asset.asset_tag, Asset.id).all()
    sections = _register_sections(categories.registry(db), assets)
    controls = evidence_lists.model(db, user, "print_register", "/export/register", params, labels, len(assets),
                                    required=("asset_tag",))
    return render(request, "register.html", nav="export", generated=today_utc(), total=len(assets),
                  sections=sections, estate=estate_slices(sections, len(assets)), labels=labels,
                  controls=controls, register_csv="/export/assets.csv?" + urlencode(filters))
