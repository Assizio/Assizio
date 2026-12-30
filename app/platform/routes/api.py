"""Read-only JSON API under /api/v1 (session cookie or Bearer API token)."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import false
from sqlalchemy.orm import Query as ORMQuery, Session, selectinload

from app.models import Asset, Contract, ContractAsset, User
from app.deps import api_user, get_db
from app.platform.services import companies
from app.platform.services.api_v1 import bounds, page_response
from app.register.services import custom_fields, lifecycle
from app.reporting.services import coverage_dates, reports
from app.register.services import asset_filters, contract_filters, filter_values, register_lists
from app.connectors.services import sightings
from app.register.services.search_scope import scope_for
from app.models import today_utc

router = APIRouter(prefix="/api/v1")


def _iso(value: date | datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _owner_json(owner: User | None) -> dict | None:
    if owner is None:
        return None
    return {"id": owner.id, "display_name": owner.display_name, "email": owner.email}


def _custom_json(db: Session, asset: Asset, scope=None) -> dict[str, object]:
    """The asset's custom field values (1.5.0): active fields only, exactly as stored —
    numbers as numbers, people as user ids, tick boxes as true, dates as ISO strings."""
    stored = custom_fields.values_of(asset)
    return {field.key: stored[field.key] for field in custom_fields.active_fields(db)
            if field.key in stored and (scope is None or field.type != "person" or scope.allows("person"))}


def _seen_json(found: dict[str, sightings.Sighting] | None) -> dict[str, str | None]:
    """The tools that see the asset (2.7.0), each with when its last sync listed the asset."""
    found = found or {}
    return {kind: _iso(found[kind].listed_at) for kind in sightings.seen_kinds(found)}


def company_names(db: Session) -> dict[int, str]:
    """Every company's name by id, read once per answer (2.47.0; a short list kept by admins)."""
    from app.models import Company

    return dict(db.query(Company.id, Company.name).all())


def asset_json(asset: Asset, db: Session, seen: dict[str, sightings.Sighting] | None = None,
               names: dict[int, str] | None = None, *, scope=None) -> dict:
    """One asset as a JSON-safe dict (explicit allow-list; never notes or source payloads).

    ``seen`` is the asset's entry from sightings.for_assets (loaded once per page by the caller).
    """
    names = names if names is not None else company_names(db)  # 2.47.0: the company's name, always
    return {
        "id": asset.id,
        "asset_tag": asset.asset_tag,
        "name": asset.name,
        "category": asset.category,
        "subtype": asset.subtype,
        "company": names.get(asset.company_id),
        "owner": _owner_json(asset.owner) if scope is None or scope.allows("person") else None,
        "owner_group": asset.owner_group if scope is None or scope.allows("team") else None,
        "classification": asset.classification,
        "criticality": asset.criticality,
        "confidentiality": asset.confidentiality,
        "integrity": asset.integrity,
        "availability": asset.availability,
        "lifecycle_stage": asset.lifecycle_stage,
        "entered_stage_at": _iso(asset.stage_changed_at),
        "days_in_stage": lifecycle.days_in_stage(asset),
        "merged_into": asset.merged_into_asset_id,  # #537: the asset that took this one's place, or null
        "location": asset.location.name if asset.location is not None else None,
        "supplier": asset.supplier.name if (scope is None or scope.allows("supplier")) and asset.supplier else None,
        "purchase_date": _iso(asset.purchase_date),
        "warranty_end": _iso(asset.warranty_end),
        "support_end": _iso(asset.support_end),
        "end_of_life": _iso(asset.end_of_life),
        "next_review": _iso(asset.next_review),
        "last_reviewed": _iso(asset.last_reviewed),
        "serial_number": asset.serial_number,
        "hostname": asset.hostname,
        "manufacturer": asset.manufacturer,
        "model": asset.model,
        "os_name": asset.os_name,
        "os_version": asset.os_version,
        "source": asset.source,
        "discovered": asset.discovered,
        "last_seen": _iso(asset.last_seen),
        "tags": list(asset.tags) if asset.tags else [],
        "custom": _custom_json(db, asset, scope),
        "seen_by": _seen_json(seen),
    }


def contract_json(contract: Contract, *, scope=None) -> dict:
    """One contract as a JSON-safe dict (explicit allow-list; never asset payloads)."""
    return {
        "id": contract.id,
        "name": contract.name,
        "kind": contract.kind,
        "reference": contract.reference,
        "supplier": contract.supplier.name if (scope is None or scope.allows("supplier")) and contract.supplier else None,
        "owner": _owner_json(contract.owner) if scope is None or scope.allows("person") else None,
        "start_date": _iso(contract.start_date),
        "end_date": _iso(contract.end_date),
        "notice_days": contract.notice_days,
        "notice_by": _iso(reports.renewal_notice_date(contract)),
        "auto_renew": contract.auto_renew,
        "annual_cost": contract.annual_cost,
        "currency": contract.currency,
        "quantity": contract.quantity,
        "status": contract.status,
        "asset_ids": sorted(link.asset_id for link in contract.asset_links
                            if scope is None or (scope.allows("asset") and link.asset is not None
                                                 and link.asset.company_id == scope.company_id)),
    }


def _refuse_unknown(names: list[str]) -> None:
    """2.39.0 (FILTER-BUILDER-SPEC.md design call 17): a parameter the API does not know is a 400, so a misspelt
    operator cannot return the whole register to a script that believes it filtered."""
    if names:
        raise HTTPException(status_code=400, detail=f"Unknown parameter: {names[0][:60]}")


def _refuse_not_allowed(list_name: str, request: Request, user: User) -> None:
    """2.39.0 (design call 21): a field whose values this person may not see is a 400 naming the parameter."""
    try:
        filter_values.permitted(list_name, request.query_params, scope_for(user), strict=True)
    except filter_values.FilterRefused as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _contract_query(db: Session, params: object) -> ORMQuery:
    """Contract list query (2.39.0: services/contract_filters, the list's own rules); unknown filter values raise
    400 naming the parameter (item 15), with the 2.38.0 messages for the old parameters."""
    try:
        flt = contract_filters.parse(db, params, strict=True)
    except contract_filters.FilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _refuse_unknown(contract_filters.unknown_params(params, ("page", "limit", "expr")))
    # Same meaning as the /contracts page: open renewals only.
    query = contract_filters.apply(db.query(Contract), flt, today_utc())
    # The rows render supplier, owner and asset links: load them in fixed queries, not per row.
    query = query.options(
        selectinload(Contract.supplier),
        selectinload(Contract.owner),
        selectinload(Contract.asset_links).selectinload(ContractAsset.asset),
    )
    return query.order_by(Contract.end_date.asc().nullslast(), Contract.name.asc(), Contract.id.asc())


def _json_safe(value):
    """Make dashboard metrics JSON-safe: tuples become lists, datetimes become ISO strings."""
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


@router.get("/assets")
def assets_list(
    request: Request,
    q: str | None = None,
    category: str | None = None,
    stage: str | None = None,
    owner: str | None = None,
    classification: str | None = None,
    source: str | None = None,
    filter_name: str | None = Query(default=None, alias="filter"),
    page: int = 1,
    limit: int = 100,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    # Shared filters (2.15.0): the list's and the export's rules, parsed strictly (400 naming the parameter).
    # 2.39.0: then any parameter the filter does not know, and any field this person may not filter on, is a 400
    # (checked after the values, so a query refused by 2.38.0 keeps its message).
    try:
        _refuse_not_allowed("assets", request, user)
        params = filter_values.permitted("assets", request.query_params, scope_for(user), strict=True)
        flt = asset_filters.parse(db, params, strict=True)
    except asset_filters.FilterError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _refuse_unknown(asset_filters.unknown_params(request.query_params))
    if flt.tools:
        flt = coverage_dates.for_list(request, flt, user, scope_for(user))
    elif "comparison_at" in request.query_params:
        raise HTTPException(400, "comparison_at requires a tool filter.")
    query = asset_filters.asset_query(db, flt).options(
        # The rows render owner, location and supplier: load them in fixed queries, not per row.
        selectinload(Asset.owner), selectinload(Asset.location), selectinload(Asset.supplier))
    raw_sq = (request.query_params.get("saved_query_id") or "").strip()
    if raw_sq:
        from app.platform import extensions

        match_fn = extensions.load().capability("query.matching_asset_ids")
        if not callable(match_fn):
            raise HTTPException(status_code=400, detail="saved_query_id requires Assizio Intelligence.")
        try:
            sq_row, sq_ids = match_fn(db, user, raw_sq)
        except ValueError as exc:
            status_code = getattr(exc, "status", 403)
            raise HTTPException(status_code=status_code, detail=str(exc)) from None
        if sq_row is None or sq_ids is None:
            raise HTTPException(status_code=404, detail="Saved query not found.")
        if sq_ids:
            from sqlalchemy import Integer, any_, bindparam
            from sqlalchemy.dialects.postgresql import ARRAY

            query = query.filter(Asset.id == any_(bindparam("sq_ids", sorted(sq_ids), type_=ARRAY(Integer))))
        else:
            query = query.filter(false())
    raw_cp = (request.query_params.get("coverage_policy_id") or "").strip()
    raw_bucket = (request.query_params.get("policy_bucket") or "").strip().lower()
    if raw_cp or raw_bucket:
        from app.platform import extensions

        if not raw_cp:
            raise HTTPException(status_code=400, detail="policy_bucket requires coverage_policy_id.")
        cp_fn = extensions.load().capability("coverage.matching_policy_bucket_ids")
        if not callable(cp_fn):
            raise HTTPException(status_code=400, detail="coverage_policy_id requires Assizio Intelligence.")
        try:
            cp_policy, cp_ev, cp_ids = cp_fn(db, user, raw_cp, raw_bucket or "review_now")
        except ValueError as exc:
            status_code = getattr(exc, "status", 403)
            raise HTTPException(status_code=status_code, detail=str(exc)) from None
        if cp_policy is None or cp_ev is None or cp_ids is None:
            raise HTTPException(status_code=404, detail="Coverage policy not found.")
        if cp_ids:
            from sqlalchemy import Integer, any_, bindparam
            from sqlalchemy.dialects.postgresql import ARRAY

            query = query.filter(Asset.id == any_(bindparam("cp_ids", sorted(cp_ids), type_=ARRAY(Integer))))
        else:
            query = query.filter(false())
    page_number, limit_value = bounds(page, limit)
    total = query.count()
    items = query.offset((page_number - 1) * limit_value).limit(limit_value).all()
    seen = sightings.for_assets(db, [asset.id for asset in items], flt.tools.compared_at,
                                company_id=flt.tools.company_id)
    names = company_names(db)  # 2.47.0: one statement for every row's company
    scope = scope_for(user)
    rows = [asset_json(asset, db, seen.get(asset.id), names, scope=scope) for asset in items]
    return page_response(response, rows, page=page_number, limit=limit_value, total=total)


@router.get("/assets/{asset_id}")
def asset_detail(
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
    response: Response = None,
) -> dict:
    asset = (scope_for(user).restrict("asset", db.query(Asset))
             .filter(Asset.id == asset_id, Asset.company_id == companies.own_company(db, user)).first())
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    if response is not None:
        from app.register.services.register_conflicts import asset_etag

        response.headers["ETag"] = asset_etag(asset)
    return asset_json(asset, db, sightings.for_assets(db, [asset.id]).get(asset.id), scope=scope_for(user))


@router.get("/contracts")
def contracts_list(
    request: Request,
    q: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    owner: str | None = None,
    due: str | None = None,
    page: int = 1,
    limit: int = 100,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    _refuse_not_allowed("contracts", request, user)
    query = register_lists.apply(db, scope_for(user), "contracts", request.query_params,
                                 _contract_query(db, request.query_params))
    page_number, limit_value = bounds(page, limit)
    total = query.count()
    items = query.offset((page_number - 1) * limit_value).limit(limit_value).all()
    scope = scope_for(user)
    return page_response(response, [contract_json(contract, scope=scope) for contract in items],
                         page=page_number, limit=limit_value, total=total)


@router.get("/summary")
def summary(
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    # 3.14.0 (#576): the shared metric definitions for this person, as Home shows them: a custom role without
    # contracts gets no renewal counts (and without assets, the route's own rule already refuses it).
    return _json_safe(reports.dashboard_metrics(db, types=reports.viewer_for(db, user).types, scope=scope_for(user)))
