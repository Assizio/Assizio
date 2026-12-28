"""API routes that make changes (2.23.0, FINAL; docs/WRITE-TOKENS-SPEC.md). Bearer API tokens only.

POST  /api/v1/assets                   scope assets:create   201 and the asset (as GET /api/v1/assets/{id})
PATCH /api/v1/assets/{asset_id}        scope assets:update   200 and the asset; only the fields sent change
POST  /api/v1/assets/{asset_id}/retire scope assets:retire   200 and the asset
POST  /api/v1/requests                 scope requests:create 201 and {"id", "application_name"}

Rules:
- The body is one JSON object of the asset form's field names (or the software request form's), with string,
  number, true/false, null or list-of-strings values. An unknown field, asset_tag, or any other value type is a
  400 naming it. Values go through the same validation as the web forms (services.assets.apply_asset_form,
  services.requests.validate_request_form); its messages come back as a 400 with "errors".
- Moving an asset into or out of an inactive stage (retired, disposed, lost or stolen) also needs assets:retire,
  whichever route does it. Creating an asset straight into an inactive stage needs it too.
- Every change is audit-logged with the actor "api token <name> (<owner email>)".
"""
from __future__ import annotations

import json
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, SoftwareRequest, User
from app.register.services import assets as asset_service, register_conflicts
from app.register.services import asset_api_fields, custom_fields, lifecycle
from app.platform.services import audit, companies, modules
from app.collaboration.services import checkouts
from app.connectors.services import sightings
from app.collaboration.services import requests as request_service
from app.register.services.categories import registry
from app.register.services.search_scope import scope_for
from app.platform.routes.api import asset_json
from app.deps import api_actor, api_writer, get_db

router = APIRouter(prefix="/api/v1")

MAX_FIELDS = 200
MAX_VALUE = 20000


async def json_object(request: Request) -> dict:
    """Dependency: the request body as one JSON object, or a 400. Async only to read the body; the handlers
    are plain functions, so their database work runs in the thread pool, never on the event loop."""
    try:
        body = json.loads(await request.body() or b"null")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="The body must be a JSON object.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="The body must be a JSON object.")
    if len(body) > MAX_FIELDS:
        raise HTTPException(status_code=400, detail=f"At most {MAX_FIELDS} fields.")
    return body


def _as_form_value(name: str, value: object) -> str:
    """One JSON value as the string the web form would have sent."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else ""
    if isinstance(value, (int, float, Decimal)):
        text = str(value)
    elif isinstance(value, str):
        text = value
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        text = ", ".join(value)
    else:
        raise HTTPException(status_code=400, detail=f"Field {name[:60]}: use a string, number, true/false, null "
                                                    f"or a list of strings.")
    if len(text) > MAX_VALUE:
        raise HTTPException(status_code=400, detail=f"Field {name[:60]} is too long.")
    return text


def _check_names(body: dict, allowed: set[str]) -> None:
    unknown = sorted(str(k) for k in body if k not in allowed)
    if unknown:
        raise HTTPException(status_code=400, detail=f"Unknown field: {unknown[0][:60]}")


def asset_fields(db: Session, category: str | None = None) -> set[str]:
    """The field names a token may send for an asset: the asset form's, without the tag.

    With ``category``, also that category's ``detail_<key>`` fields and the ``custom_<key>`` fields of
    the custom fields active for it, as the web form shows them for an asset in that category.
    """
    names = set(asset_api_fields.API_ASSET_FIELDS)
    if category and registry(db).is_known(category):
        names |= {asset_service.DETAIL_PREFIX + detail[0] for detail in registry(db).details(category)}
        names |= {field.form_key for field in custom_fields.active_for(db, category)}
    return names | {"stage_reason"}  # 3.13.0 (#201): why the stage changes, kept in the stage history


def _category_of(body: dict, current: str | None = None) -> str | None:
    value = body.get("category", current)
    return value if isinstance(value, str) else current


def _crosses_inactive(before: str | None, after: str | None) -> bool:
    return (before in constants.INACTIVE_STAGES) != (after in constants.INACTIVE_STAGES)


def _refuse(errors: list[str]) -> JSONResponse:
    return JSONResponse({"detail": "The values were refused.", "errors": errors}, status_code=400)


def _detail(db: Session, asset: Asset, user: User) -> dict:
    return asset_json(asset, db, sightings.for_assets(db, [asset.id]).get(asset.id), scope=scope_for(user))


def _needs_retire(request: Request) -> None:
    if not request.state.api_token.allows("assets:retire"):
        raise HTTPException(status_code=403, detail="This token is not allowed to retire assets, or bring "
                                                    "retired ones back.")


@router.post("/assets", status_code=201)
def create_asset(request: Request, db: Session = Depends(get_db), user=Depends(api_writer("assets:create")),
                 body: dict = Depends(json_object)):
    _check_names(body, asset_fields(db, _category_of(body)))
    form = {name: _as_form_value(name, value) for name, value in body.items()}
    form.setdefault("lifecycle_stage", "in_use")  # the defaults the New asset form shows
    form.setdefault("currency", "GBP")
    company_id = companies.own_company(db, user)
    if company_id is None:
        raise HTTPException(403, "This service account has no company. An Owner must allocate it first.")
    asset = Asset(company_id=company_id)  # #851: the token's own company, never the first one
    lifecycle.set_actor(db, api_actor(request))  # #201: the history names the token, as the audit log does
    errors = asset_service.apply_asset_form(asset, form, db, request.app.state.settings)
    errors.extend(register_conflicts.check_people(db, asset))
    if errors:
        db.rollback()
        return _refuse(errors)
    if asset.lifecycle_stage in constants.INACTIVE_STAGES:
        try:
            _needs_retire(request)
        except HTTPException:
            db.rollback()
            raise
    asset.asset_tag = asset_service.next_asset_tag(db, asset.category)
    db.add(asset)
    db.flush()
    audit.record(db, api_actor(request), "create", "asset", asset.id, f"Created {asset.asset_tag} ({asset.name})",
                 changes=audit.diff({}, asset_service.asset_snapshot(asset)))
    db.commit()
    return JSONResponse(_detail(db, asset, user), status_code=201, headers={
        "Location": f"/api/v1/assets/{asset.id}", "ETag": register_conflicts.asset_etag(asset)})


def _check_revision(request, asset):
    supplied = request.headers.get("If-Match")
    if supplied is None:
        raise HTTPException(428, "Read the asset first and send its ETag in If-Match.")
    if supplied != register_conflicts.asset_etag(asset):
        raise HTTPException(412, "Record changed. Read the latest asset and compare your changes before retrying.")


@router.patch("/assets/{asset_id}")
def update_asset(asset_id: int, request: Request, db: Session = Depends(get_db),
                 user=Depends(api_writer("assets:update")), body: dict = Depends(json_object)):
    asset = register_conflicts.lock_asset(db, asset_id, companies.own_company(db, user))
    _check_names(body, asset_fields(db, _category_of(body, asset.category)))
    if not body:
        raise HTTPException(status_code=400, detail="Send at least one field to change.")
    _check_revision(request, asset)
    form = asset_api_fields.form_values(asset, db)
    form.update({name: _as_form_value(name, value) for name, value in body.items()})
    before_stage = asset.lifecycle_stage
    old = asset_service.asset_snapshot(asset)
    lifecycle.set_actor(db, api_actor(request))
    errors = asset_service.apply_asset_form(asset, form, db, request.app.state.settings)
    errors.extend(register_conflicts.check_people(db, asset))
    if errors:
        db.rollback()
        return _refuse(errors)
    if _crosses_inactive(before_stage, asset.lifecycle_stage):
        try:
            _needs_retire(request)
        except HTTPException:
            db.rollback()
            raise
    changes = audit.diff(old, asset_service.asset_snapshot(asset))
    if changes:
        audit.record(db, api_actor(request), "update", "asset", asset.id, f"Updated {asset.asset_tag}",
                     changes=changes)
    db.commit()
    return JSONResponse(_detail(db, asset, user), headers={"ETag": register_conflicts.asset_etag(asset)})


@router.post("/assets/{asset_id}/retire")
def retire_asset(asset_id: int, request: Request, db: Session = Depends(get_db),
                 user=Depends(api_writer("assets:retire"))):
    asset = register_conflicts.lock_asset(db, asset_id, companies.own_company(db, user))
    if "If-Match" in request.headers:
        _check_revision(request, asset)
    if asset.lifecycle_stage != "retired":
        # The web form's rule (services/assets.apply_asset_form): a checked-out device stays active
        # until its return is recorded, so the check-out record and the asset never disagree.
        holding = checkouts.open_checkout(db, asset.id)
        if holding is not None and asset.lifecycle_stage not in constants.INACTIVE_STAGES:
            return _refuse([f"This device is checked out to {holding.recipient_name}. Record its return "
                            "before retiring or disposing of it."])
        problem = lifecycle.transition_error(asset.lifecycle_stage, "retired")  # #201: the same map as the form
        if problem:
            return _refuse([problem])
        old = asset_service.asset_snapshot(asset)
        with lifecycle.stage_context(db, api_actor(request), "Retired through the API"):
            asset.lifecycle_stage = "retired"
            db.flush()
        audit.record(db, api_actor(request), "retire", "asset", asset.id, f"Retired {asset.asset_tag} ({asset.name})",
                     changes=audit.diff(old, asset_service.asset_snapshot(asset)))
        db.commit()
    return JSONResponse(_detail(db, asset, user), headers={"ETag": register_conflicts.asset_etag(asset)})


def request_fields() -> set[str]:
    """The field names a token may send for a software request: the request form's, without the asset link."""
    reviews = {request_service.review_field(stage, part) for stage in constants.REVIEW_STAGES
               for part in ("outcome", "date", *request_service.REVIEW_TEXT_LIMITS)}
    return (set(request_service.SNAPSHOT_FIELDS) - {"asset_id"}) | reviews


@router.post("/requests", status_code=201)
def create_request(request: Request, db: Session = Depends(get_db), user=Depends(api_writer("requests:create")),
                   body: dict = Depends(json_object)):
    if not modules.enabled(db, "software_requests"):  # 3.10.0 (#520): the module is turned off in Settings
        raise HTTPException(403, modules.DISABLED_MESSAGE)
    _check_names(body, request_fields())
    form = {name: _as_form_value(name, value) for name, value in body.items()}
    values, reviews, errors = request_service.validate_request_form(form, db, None, user)
    if errors:
        db.rollback()
        return _refuse(errors)
    values["asset_id"] = None  # the asset link is set only by create-asset, never by a submitted form
    req = SoftwareRequest()
    request_service.apply_request(req, values, reviews)
    req.created_by = api_actor(request)
    db.add(req)
    db.flush()
    audit.record(db, api_actor(request), "create", "software_request", req.id,
                 f"Created software request {req.application_name}",
                 changes=audit.diff({}, request_service.request_snapshot(req)))
    db.commit()
    return JSONResponse({"id": req.id, "application_name": req.application_name}, status_code=201,
                        headers={"Location": f"/requests/{req.id}"})
