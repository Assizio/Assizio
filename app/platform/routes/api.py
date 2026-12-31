"""Read-only JSON API under /api/v1 (session cookie or Bearer API token).

Wave 23 (v4.23.0, Item 25):
- Opaque HMAC-signed cursor pagination (`?cursor=`, `X-Next-Cursor`, `next_cursor`, `has_more`)
  across `/assets`, `/contracts`, `/people`, `/suggestions` (mutually exclusive with `?page=`,
  bound to endpoint, sort order, filters, and caller scope).
- New Core endpoints: `GET /people`, `GET /people/{person_id}`, `GET /suggestions`,
  `GET /suggestions/{suggestion_id}`, powered by typed Pydantic v2 schemas and strict RBAC/tag limits.
"""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import false, func, not_, or_, select
from sqlalchemy.orm import Query as ORMQuery, Session, selectinload

from app.collaboration.services import inbox_view, suggestion_inbox, suggestion_rules
from app.connectors.services import sightings
from app.deps import api_user, get_db
from app.ids import MAX_ID
from app.models import Asset, Contract, ContractAsset, Suggestion, User, today_utc
from app.platform import extensions
from app.platform.schemas import api_v1 as schemas
from app.platform.services import access, companies, entity_hydrators, entity_registry, permissions
from app.platform.services.api_v1 import bounds, page_response
from app.register.services import (
    asset_filters,
    contract_filters,
    custom_fields,
    entra_states,
    filter_values,
    lifecycle,
    register_lists,
)
from app.register.services.search_scope import scope_for
from app.reporting.services import coverage_dates, reports

router = APIRouter(prefix="/api/v1")

_ASSETS_SORT_SPEC = "asset_tag:asc,id:asc"
_CONTRACTS_SORT_SPEC = "end_date:asc:nullslast,name:asc,id:asc"
_PEOPLE_SORT_SPEC = "lower_display_name:asc,id:asc"
_SUGGESTIONS_SORT_SPEC = "severity_rank:desc,created_at:desc,id:desc"

_PEOPLE_ALLOWED_PARAMS = frozenset({"q", "active", "department", "leaver", "expr", "page", "limit", "cursor"})
_SUGGESTIONS_ALLOWED_PARAMS = frozenset({
    "status", "severity", "tier", "entity_type", "rule_key", "page", "limit", "cursor",
})


def _iso(value: date | datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _parse_bool_param(name: str, raw: str | None) -> bool | None:
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise HTTPException(status_code=400, detail=f"Parameter '{name}' must be true or false.")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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
    return schemas.AssetOut(
        id=asset.id,
        asset_tag=asset.asset_tag,
        name=asset.name,
        category=asset.category,
        subtype=asset.subtype,
        company=names.get(asset.company_id),
        owner=_owner_json(asset.owner) if scope is None or scope.allows("person") else None,
        owner_group=asset.owner_group if scope is None or scope.allows("team") else None,
        classification=asset.classification,
        criticality=asset.criticality,
        confidentiality=asset.confidentiality,
        integrity=asset.integrity,
        availability=asset.availability,
        lifecycle_stage=asset.lifecycle_stage,
        entered_stage_at=_iso(asset.stage_changed_at),
        days_in_stage=lifecycle.days_in_stage(asset),
        merged_into=asset.merged_into_asset_id,  # #537: the asset that took this one's place, or null
        location=asset.location.name if asset.location is not None else None,
        supplier=asset.supplier.name if (scope is None or scope.allows("supplier")) and asset.supplier else None,
        purchase_date=_iso(asset.purchase_date),
        warranty_end=_iso(asset.warranty_end),
        support_end=_iso(asset.support_end),
        end_of_life=_iso(asset.end_of_life),
        next_review=_iso(asset.next_review),
        last_reviewed=_iso(asset.last_reviewed),
        serial_number=asset.serial_number,
        hostname=asset.hostname,
        manufacturer=asset.manufacturer,
        model=asset.model,
        os_name=asset.os_name,
        os_version=asset.os_version,
        source=asset.source,
        discovered=bool(asset.discovered),
        last_seen=_iso(asset.last_seen),
        tags=list(asset.tags) if asset.tags else [],
        custom=_custom_json(db, asset, scope),
        seen_by=_seen_json(seen),
    ).model_dump()


def contract_json(contract: Contract, *, scope=None) -> dict:
    """One contract as a JSON-safe dict (explicit allow-list; never asset payloads)."""
    return schemas.ContractOut(
        id=contract.id,
        name=contract.name,
        kind=contract.kind,
        reference=contract.reference,
        supplier=contract.supplier.name if (scope is None or scope.allows("supplier")) and contract.supplier else None,
        owner=_owner_json(contract.owner) if scope is None or scope.allows("person") else None,
        start_date=_iso(contract.start_date),
        end_date=_iso(contract.end_date),
        notice_days=contract.notice_days,
        notice_by=_iso(reports.renewal_notice_date(contract)),
        auto_renew=bool(contract.auto_renew),
        annual_cost=contract.annual_cost,
        currency=contract.currency,
        quantity=contract.quantity,
        status=contract.status,
        asset_ids=sorted(
            link.asset_id for link in contract.asset_links
            if scope is None or (scope.allows("asset") and link.asset is not None
                                 and link.asset.company_id == scope.company_id)
        ),
    ).model_dump()


def person_json(person: User) -> dict:
    """One person as a JSON-safe dict (explicit allow-list; never password/MFA/notes)."""
    return schemas.PersonOut(
        id=person.id,
        display_name=person.display_name,
        email=person.email,
        department=person.department,
        role=person.role,
        is_active=bool(person.is_active),
        is_leaver=entra_states.reason(person) is not None,
        entra_account_state=person.entra_account_state,
        entra_state_since=_iso(person.entra_state_since),
        last_sign_in_at=_iso(person.last_sign_in_at),
        created_at=_iso(person.created_at),
    ).model_dump()


def suggestion_json(row: Suggestion, *, scope=None, withheld: bool = False) -> dict:
    """One Governance Inbox finding as a JSON-safe dict (explicit allow-list).

    Honours #1009 withheld rationale redaction and ``people:none`` redaction of
    ``case_owner_id`` and human ``resolved_by`` email identifiers.
    """
    evidence = dict(row.evidence_json or {})
    allow_people = scope is None or scope.allows("person")
    resolved_by = row.resolved_by
    if not allow_people and resolved_by and not str(resolved_by).startswith("system:"):
        resolved_by = None
    return schemas.SuggestionOut(
        id=row.id,
        tier=row.tier,
        rule_key=row.rule_key,
        rule_label=suggestion_rules.rule_label(row.rule_key),
        severity=row.severity,
        status=row.status,
        title=row.title,
        rationale=inbox_view.WITHHELD if withheld else row.rationale,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        entity_label=evidence.get("entity_label"),
        subject_key=row.subject_key,
        case_owner_id=row.case_owner_id if allow_people else None,
        confidence=row.confidence,
        snoozed_until=_iso(row.snoozed_until),
        resolved_by=resolved_by,
        resolved_at=_iso(row.resolved_at),
        dismiss_reason=row.dismiss_reason,
        last_rechecked_at=_iso(row.last_rechecked_at),
        recheck_outcome=row.recheck_outcome,
        auto_close_policy=row.auto_close_policy,
        evidence_completeness=row.evidence_completeness,
        feed_completeness_note=str(evidence.get("feed_completeness_note") or ""),
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    ).model_dump()


def _ai_enrichment_enabled(db: Session, request: Request) -> bool:
    ai_fn = extensions.load().capability("ai.enrichment_available")
    return bool(callable(ai_fn) and ai_fn(db, request.app.state.settings))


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
    _refuse_unknown(contract_filters.unknown_params(params, ("page", "limit", "cursor", "expr")))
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
    cursor: str | None = None,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    use_cursor = schemas.check_pagination_mode(request)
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
    scope = scope_for(user)
    if use_cursor:
        sc_hash = schemas.caller_scope_hash(user, scope)
        pos, f_hash = schemas.decode_request_cursor(
            request, cursor, resource="assets", sort_spec=_ASSETS_SORT_SPEC,
            expected_key_count=1, scope_hash=sc_hash,
        )
        if pos is not None:
            last_tag = pos.keys[0]
            if not isinstance(last_tag, str):
                raise HTTPException(status_code=400, detail="Invalid cursor position.")
            query = query.filter(schemas.keyset_after_asc(Asset.asset_tag, Asset.id, last_tag, pos.last_id))
        fetched = query.limit(limit_value + 1).all()
        has_more = len(fetched) > limit_value
        items = fetched[:limit_value]
        seen = sightings.for_assets(db, [asset.id for asset in items], flt.tools.compared_at,
                                    company_id=flt.tools.company_id)
        names = company_names(db)
        rows = [asset_json(asset, db, seen.get(asset.id), names, scope=scope) for asset in items]
        next_tok = (
            schemas.encode_cursor(
                schemas.cursor_secret(request),
                resource="assets",
                sort_spec=_ASSETS_SORT_SPEC,
                filter_hash=f_hash,
                scope_hash=sc_hash,
                keys=(items[-1].asset_tag,),
                last_id=items[-1].id,
            )
            if has_more and items
            else None
        )
        return schemas.cursor_response(response, rows, limit=limit_value, next_cursor=next_tok, has_more=has_more)

    total = query.count()
    items = query.offset((page_number - 1) * limit_value).limit(limit_value).all()
    seen = sightings.for_assets(db, [asset.id for asset in items], flt.tools.compared_at,
                                company_id=flt.tools.company_id)
    names = company_names(db)  # 2.47.0: one statement for every row's company
    rows = [asset_json(asset, db, seen.get(asset.id), names, scope=scope) for asset in items]
    return page_response(response, rows, page=page_number, limit=limit_value, total=total)


@router.get("/assets/{asset_id}")
def asset_detail(
    asset_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
    response: Response = None,
) -> dict:
    if not (0 < asset_id <= MAX_ID):
        raise HTTPException(status_code=404, detail="Asset not found")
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
    cursor: str | None = None,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    use_cursor = schemas.check_pagination_mode(request)
    _refuse_not_allowed("contracts", request, user)
    scope = scope_for(user)
    query = register_lists.apply(db, scope, "contracts", request.query_params,
                                 _contract_query(db, request.query_params))
    page_number, limit_value = bounds(page, limit)
    if use_cursor:
        sc_hash = schemas.caller_scope_hash(user, scope)
        pos, f_hash = schemas.decode_request_cursor(
            request, cursor, resource="contracts", sort_spec=_CONTRACTS_SORT_SPEC,
            expected_key_count=2, scope_hash=sc_hash,
        )
        if pos is not None:
            raw_end, raw_name = pos.keys
            if raw_end is None:
                last_end: date | None = None
            elif isinstance(raw_end, str):
                try:
                    last_end = date.fromisoformat(raw_end)
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid cursor position.") from None
            else:
                raise HTTPException(status_code=400, detail="Invalid cursor position.")
            if not isinstance(raw_name, str):
                raise HTTPException(status_code=400, detail="Invalid cursor position.")
            query = query.filter(
                schemas.keyset_after_nullable_asc_nullslast(
                    Contract.end_date, Contract.name, Contract.id, last_end, raw_name, pos.last_id,
                )
            )
        fetched = query.limit(limit_value + 1).all()
        has_more = len(fetched) > limit_value
        items = fetched[:limit_value]
        rows = [contract_json(contract, scope=scope) for contract in items]
        next_tok = (
            schemas.encode_cursor(
                schemas.cursor_secret(request),
                resource="contracts",
                sort_spec=_CONTRACTS_SORT_SPEC,
                filter_hash=f_hash,
                scope_hash=sc_hash,
                keys=(items[-1].end_date, items[-1].name),
                last_id=items[-1].id,
            )
            if has_more and items
            else None
        )
        return schemas.cursor_response(response, rows, limit=limit_value, next_cursor=next_tok, has_more=has_more)

    total = query.count()
    items = query.offset((page_number - 1) * limit_value).limit(limit_value).all()
    return page_response(response, [contract_json(contract, scope=scope) for contract in items],
                         page=page_number, limit=limit_value, total=total)


@router.get("/people")
def people_list(
    request: Request,
    q: str | None = None,
    active: str | None = None,
    department: str | None = None,
    leaver: str | None = None,
    page: int = 1,
    limit: int = 100,
    cursor: str | None = None,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    use_cursor = schemas.check_pagination_mode(request)
    schemas.refuse_repeated_params(request)
    scope = scope_for(user)
    if not permissions.can(db, user, "people", "view") or not scope.allows("person"):
        raise HTTPException(status_code=403, detail="People access is not permitted for this role.")
    unknown = [k for k in request.query_params.keys() if k not in _PEOPLE_ALLOWED_PARAMS]
    _refuse_unknown(unknown)
    active_flag = _parse_bool_param("active", active)
    leaver_flag = _parse_bool_param("leaver", leaver)
    norm_q = (q or "").strip()
    norm_dept = (department or "").strip()
    norm_expr = (request.query_params.get("expr") or "").strip()

    query = db.query(User).filter(scope.company_clause(User.company_id))
    if norm_q:
        pattern = f"%{_escape_like(norm_q)}%"
        query = query.filter(
            or_(
                User.display_name.ilike(pattern, escape="\\"),
                User.email.ilike(pattern, escape="\\"),
                User.department.ilike(pattern, escape="\\"),
            )
        )
    if active_flag is not None:
        query = query.filter(User.is_active.is_(active_flag))
    if norm_dept:
        query = query.filter(User.department == norm_dept)
    if leaver_flag is True:
        query = query.filter(entra_states.leaver_clause())
    elif leaver_flag is False:
        query = query.filter(not_(entra_states.leaver_clause()))
    if "expr" in request.query_params:
        query = register_lists.apply(db, scope, "people", request.query_params, query)
    query = query.order_by(func.lower(User.display_name).asc(), User.id.asc())

    page_number, limit_value = bounds(page, limit)
    if use_cursor:
        sc_hash = schemas.caller_scope_hash(user, scope)
        norm_filters = {
            "q": norm_q, "active": active_flag, "department": norm_dept,
            "leaver": leaver_flag, "expr": norm_expr,
        }
        pos, f_hash = schemas.decode_request_cursor(
            request, cursor, resource="people", sort_spec=_PEOPLE_SORT_SPEC,
            expected_key_count=1, scope_hash=sc_hash, normalized_filters=norm_filters,
        )
        if pos is not None:
            last_name = pos.keys[0]
            if not isinstance(last_name, str):
                raise HTTPException(status_code=400, detail="Invalid cursor position.")
            # Compare PostgreSQL func.lower(col) against func.lower(raw_last_name) so Unicode collations match.
            query = query.filter(
                schemas.keyset_after_asc(func.lower(User.display_name), User.id, func.lower(last_name), pos.last_id)
            )
        fetched = query.limit(limit_value + 1).all()
        has_more = len(fetched) > limit_value
        items = fetched[:limit_value]
        rows = [person_json(p) for p in items]
        next_tok = (
            schemas.encode_cursor(
                schemas.cursor_secret(request),
                resource="people",
                sort_spec=_PEOPLE_SORT_SPEC,
                filter_hash=f_hash,
                scope_hash=sc_hash,
                keys=(items[-1].display_name or "",),
                last_id=items[-1].id,
            )
            if has_more and items
            else None
        )
        return schemas.cursor_response(response, rows, limit=limit_value, next_cursor=next_tok, has_more=has_more)

    total = query.count()
    items = query.offset((page_number - 1) * limit_value).limit(limit_value).all()
    return page_response(response, [person_json(p) for p in items], page=page_number, limit=limit_value, total=total)


@router.get("/people/{person_id}")
def person_detail(
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    scope = scope_for(user)
    if not permissions.can(db, user, "people", "view") or not scope.allows("person"):
        raise HTTPException(status_code=403, detail="People access is not permitted for this role.")
    if not (0 < person_id <= MAX_ID):
        raise HTTPException(status_code=404, detail="Person not found")
    person = db.query(User).filter(User.id == person_id, scope.company_clause(User.company_id)).first()
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")
    return person_json(person)


def _suggestion_base_clauses(
    company_id: int,
    *,
    status: str | None,
    severity: str | None,
    tier: str | None,
    entity_type: str | None,
    rule_key: str | None,
    ai_enabled: bool,
    tag_limit: frozenset[int] | None,
    today: date,
) -> list:
    clauses: list = [Suggestion.company_id == company_id]
    if not ai_enabled:
        clauses.append(Suggestion.tier == "deterministic")
    if tag_limit is not None:
        # Match inbox_view._visible: tag-limited users only ever see asset/certificate findings within their tags.
        clauses.append(Suggestion.entity_type.in_(("asset", "certificate")))
        clauses.append(Suggestion.entity_id.in_(access.visible_ids(tag_limit)))
    if status == "pending":
        clauses.append(
            or_(
                Suggestion.status == "pending",
                (Suggestion.status == "snoozed") & (Suggestion.snoozed_until <= today),
            )
        )
    elif status == "snoozed":
        clauses.append(
            (Suggestion.status == "snoozed")
            & or_(Suggestion.snoozed_until.is_(None), Suggestion.snoozed_until > today)
        )
    elif status is not None and status != "all":
        clauses.append(Suggestion.status == status)
    if tier is not None:
        clauses.append(Suggestion.tier == tier)
    if severity is not None:
        clauses.append(Suggestion.severity == severity)
    if entity_type is not None:
        clauses.append(Suggestion.entity_type == entity_type)
    if rule_key is not None:
        clauses.append(Suggestion.rule_key == rule_key)
    return clauses


@router.get("/suggestions")
def suggestions_list(
    request: Request,
    status: str | None = "pending",
    severity: str | None = None,
    tier: str | None = None,
    entity_type: str | None = None,
    rule_key: str | None = None,
    page: int = 1,
    limit: int = 100,
    cursor: str | None = None,
    response: Response = None,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    use_cursor = schemas.check_pagination_mode(request)
    schemas.refuse_repeated_params(request)
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status_code=403, detail="Suggestions access is not permitted for this role.")
    unknown = [k for k in request.query_params.keys() if k not in _SUGGESTIONS_ALLOWED_PARAMS]
    _refuse_unknown(unknown)

    valid_statuses = (*suggestion_inbox.STATUSES, "all")
    if status is not None and status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"status must be one of: {', '.join(valid_statuses)}.")
    if severity is not None and severity not in suggestion_rules.SEVERITIES:
        raise HTTPException(status_code=400, detail=f"severity must be one of: {', '.join(suggestion_rules.SEVERITIES)}.")
    if tier is not None and tier not in suggestion_inbox.TIERS:
        raise HTTPException(status_code=400, detail=f"tier must be one of: {', '.join(suggestion_inbox.TIERS)}.")
    valid_entity_types = tuple(sorted(entity_registry.REGISTRY))
    if entity_type is not None and entity_type not in valid_entity_types:
        raise HTTPException(status_code=400, detail=f"entity_type must be one of: {', '.join(valid_entity_types)}.")
    if rule_key is not None and not (0 < len(rule_key) <= 60):
        raise HTTPException(status_code=400, detail="rule_key must be a valid rule identifier.")

    page_number, limit_value = bounds(page, limit)
    scope = scope_for(user)
    sc_hash = schemas.caller_scope_hash(user, scope)
    norm_filters = {
        "status": status, "severity": severity, "tier": tier,
        "entity_type": entity_type, "rule_key": rule_key,
    }
    ai_enabled = _ai_enrichment_enabled(db, request)

    # Always validate cursor upfront (even on short-circuited empty responses)
    pos: schemas.CursorPosition | None = None
    f_hash = ""
    if use_cursor:
        pos, f_hash = schemas.decode_request_cursor(
            request, cursor, resource="suggestions", sort_spec=_SUGGESTIONS_SORT_SPEC,
            expected_key_count=2, scope_hash=sc_hash, normalized_filters=norm_filters,
        )

    company_id = scope.company_id
    empty_early = (
        company_id is None
        or scope.tag_limit == frozenset()
        or (tier == "ai_enrichment" and not ai_enabled)
        or (entity_type is not None and not entity_hydrators.type_visible(scope, entity_type))
    )
    if empty_early:
        if use_cursor:
            return schemas.cursor_response(response, [], limit=limit_value, next_cursor=None, has_more=False)
        return page_response(response, [], page=page_number, limit=limit_value, total=0)

    assert company_id is not None
    today = today_utc()
    clauses = _suggestion_base_clauses(
        company_id,
        status=status,
        severity=severity,
        tier=tier,
        entity_type=entity_type,
        rule_key=rule_key,
        ai_enabled=ai_enabled,
        tag_limit=scope.tag_limit,
        today=today,
    )
    sev_expr = suggestion_inbox.SEVERITY_ORDER

    if use_cursor:
        scan_sev: int | None = None
        scan_created: datetime | None = None
        scan_id: int | None = None
        if pos is not None:
            raw_sev, raw_created = pos.keys
            if type(raw_sev) is not int or not isinstance(raw_created, str):
                raise HTTPException(status_code=400, detail="Invalid cursor position.")
            try:
                scan_created = datetime.fromisoformat(raw_created)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid cursor position.") from None
            scan_sev = raw_sev
            scan_id = pos.last_id

        # Scan in keyset-ordered chunks and filter via inbox_view._visible so out-of-scope rows never leak.
        visible_rows: list[Suggestion] = []
        chunk_size = max(limit_value * 2, 60)
        for _ in range(100):  # bounded chunk scan guard
            if len(visible_rows) >= limit_value + 1:
                break
            stmt = select(Suggestion).where(*clauses)
            if scan_sev is not None and scan_created is not None and scan_id is not None:
                stmt = stmt.where(
                    schemas.keyset_after_desc3(
                        sev_expr, Suggestion.created_at, Suggestion.id, scan_sev, scan_created, scan_id,
                    )
                )
            batch = list(
                db.scalars(
                    stmt.order_by(sev_expr.desc(), Suggestion.created_at.desc(), Suggestion.id.desc())
                    .limit(chunk_size)
                )
            )
            if not batch:
                break
            visible_rows.extend(inbox_view._visible(db, user, batch))
            if len(batch) < chunk_size:
                break
            tail = batch[-1]
            scan_sev = suggestion_rules.SEVERITY_RANK.get(tail.severity, 0)
            scan_created = tail.created_at
            scan_id = tail.id

        has_more = len(visible_rows) > limit_value
        items = visible_rows[:limit_value]
        withheld = inbox_view.withheld_row_ids(db, user, items)
        rows = [suggestion_json(r, scope=scope, withheld=(r.id in withheld)) for r in items]
        next_tok = (
            schemas.encode_cursor(
                schemas.cursor_secret(request),
                resource="suggestions",
                sort_spec=_SUGGESTIONS_SORT_SPEC,
                filter_hash=f_hash,
                scope_hash=sc_hash,
                keys=(suggestion_rules.SEVERITY_RANK.get(items[-1].severity, 0), items[-1].created_at),
                last_id=items[-1].id,
            )
            if has_more and items
            else None
        )
        return schemas.cursor_response(response, rows, limit=limit_value, next_cursor=next_tok, has_more=has_more)

    all_candidates = list(
        db.scalars(
            select(Suggestion)
            .where(*clauses)
            .order_by(sev_expr.desc(), Suggestion.created_at.desc(), Suggestion.id.desc())
        )
    )
    visible_all = inbox_view._visible(db, user, all_candidates)
    total = len(visible_all)
    start = (page_number - 1) * limit_value
    items = visible_all[start:start + limit_value]
    withheld = inbox_view.withheld_row_ids(db, user, items)
    return page_response(
        response,
        [suggestion_json(r, scope=scope, withheld=(r.id in withheld)) for r in items],
        page=page_number,
        limit=limit_value,
        total=total,
    )


@router.get("/suggestions/{suggestion_id}")
def suggestion_detail(
    suggestion_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(status_code=403, detail="Suggestions access is not permitted for this role.")
    if not (0 < suggestion_id <= MAX_ID):
        raise HTTPException(status_code=404, detail="Suggestion not found")
    scope = scope_for(user)
    company_id = scope.company_id
    if company_id is None:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    row = db.scalar(
        select(Suggestion).where(Suggestion.id == suggestion_id, Suggestion.company_id == company_id)
    )
    if row is None or not inbox_view.visible(db, user, row):
        raise HTTPException(status_code=404, detail="Suggestion not found")
    if row.tier == "ai_enrichment" and not _ai_enrichment_enabled(db, request):
        raise HTTPException(status_code=404, detail="Suggestion not found")
    withheld = inbox_view.withheld_row_ids(db, user, [row])
    return suggestion_json(row, scope=scope, withheld=(row.id in withheld))


@router.get("/summary")
def summary(
    db: Session = Depends(get_db),
    user: User = Depends(api_user),
) -> dict:
    # 3.14.0 (#576): the shared metric definitions for this person, as Home shows them: a custom role without
    # contracts gets no renewal counts (and without assets, the route's own rule already refuses it).
    return _json_safe(reports.dashboard_metrics(db, types=reports.viewer_for(db, user).types, scope=scope_for(user)))
