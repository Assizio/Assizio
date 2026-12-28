"""Business application routes (3.10.0, #520 Slice 1C): list, detail, create, edit, delete, links, owner confirmation.

The rules are in app/register/services/business_apps.py. Reading needs the Viewer level, changing the Editor level and
deleting the Admin level, as for contracts; custom roles reach these through the assets area
(app/platform/services/permissions.py).
"""
from __future__ import annotations

from math import ceil
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status as http_status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.responses import Response

from app import constants
from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import (
    Asset,
    BusinessApplication,
    BusinessApplicationAsset,
    BusinessApplicationContract,
    ClassificationLevel,
    Company,
    Contract,
    Supplier,
    Team,
    User,
    today_utc,
)
from app.platform.services import audit, companies, permissions
from app.register.services import business_apps as rules
from app.security import require_csrf
from app.templating import render
from app.register.services import register_lists
from app.register.services.search_scope import scope_for

router = APIRouter()

PER_PAGE = 50
NAV = "business_apps"


def _get_or_404(db: Session, user: User, app_id: int, eager: bool = False) -> BusinessApplication:
    query = db.query(BusinessApplication)
    if eager:
        query = query.options(
            selectinload(BusinessApplication.owner), selectinload(BusinessApplication.owner_team),
            selectinload(BusinessApplication.supplier),
            selectinload(BusinessApplication.contract_links).selectinload(BusinessApplicationContract.contract),
            selectinload(BusinessApplication.asset_links).selectinload(BusinessApplicationAsset.asset))
    found = query.filter(BusinessApplication.id == app_id, BusinessApplication.company_id == user.company_id).first()
    if found is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Business application not found")
    return found


def _after_save(user: User, app: BusinessApplication) -> str:
    """The record's page, or the list when an Owner has put it in a company other than the one they work in (#851),
    where its page would be not found."""
    return f"/business-apps/{app.id}" if app.company_id == user.company_id else "/business-apps"


def _form_context(db: Session, user: User, values: dict, errors: list, owner: int | None) -> dict:
    several = companies.several(db)
    return {
        "values": values,
        "errors": errors,
        "users": companies.choosable_people(db, user, keep=[owner]),
        "teams": db.query(Team).order_by(Team.name).all(),
        "suppliers": db.query(Supplier).order_by(Supplier.name).all(),
        "classification_levels": db.query(ClassificationLevel).order_by(ClassificationLevel.rank).all(),
        "companies": companies.choosable(db, user) if several else [],
    }


def _render_form(request: Request, db: Session, user: User, title: str, action: str, back: str, submit: str,
                 values: dict, errors: list, status_code: int = 200, owner: int | None = None) -> Response:
    return render(request, "business_app_form.html", status_code=status_code, nav=NAV, title=title,
                  form_action=action, back_url=back, submit_label=submit, **_form_context(db, user, values, errors, owner))


# ------------------------------------------------------------------ list
@router.get("/business-apps")
def business_app_list(
    request: Request,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    today = today_utc()
    redirect = register_lists.redirect(db, user, "business_apps", request)
    if redirect:
        return redirect
    scope = scope_for(user)
    flt = rules.parse_filters(request.query_params)
    query = rules.apply_filters(
        db.query(BusinessApplication).options(selectinload(BusinessApplication.owner),
                                              selectinload(BusinessApplication.owner_team),
                                              selectinload(BusinessApplication.supplier)), flt, today)
    query = register_lists.apply(db, scope, "business_apps", request.query_params, query)
    total = query.count()
    controls = register_lists.controls(db, user, "business_apps", request.url.path, request.query_params, total)
    pages = max(1, ceil(total / PER_PAGE))
    page_number = min(max(1, parse_id(page) or 1), pages)
    items = (query.order_by(BusinessApplication.name_key.asc(), BusinessApplication.id.asc())
             .offset((page_number - 1) * PER_PAGE).limit(PER_PAGE).all())
    expiring = rules.expiring_ids(db, [a.id for a in items], today)

    def url(**change) -> str:
        pairs = dict(flt.pairs())
        pairs.update(register_lists.extra(request.query_params))
        pairs.update({k: v for k, v in change.items()})
        return "/business-apps?" + urlencode([(k, v) for k, v in pairs.items() if v])

    return render(
        request, "business_apps_list.html", nav=NAV,
        apps=items, total=total, page=page_number, pages=pages,
        prev_url=url(page=str(page_number - 1)) if page_number > 1 else None,
        next_url=url(page=str(page_number + 1)) if page_number < pages else None,
        flt=flt, flags={a.id: rules.flags_for(a, expiring) for a in items}, flag_labels=rules.FLAGS,
        controls=controls, flag_counts=rules.flag_counts(db, today, query), flag_url=lambda key: url(flag=key, page=""),
        companies=[], company_names={},
    )


# ------------------------------------------------------------------ create
@router.get("/business-apps/new")
def new_business_app_page(request: Request, db: Session = Depends(get_db),
                          user: User = Depends(user_dep("editor"))) -> Response:
    return _render_form(request, db, user, "New business application", "/business-apps/new", "/business-apps",
                        "Create business application", {"status": "active"}, [])


@router.post("/business-apps/new")
def create_business_app(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    app = BusinessApplication()
    errors = rules.apply_form(db, app, form, user)
    if errors:
        db.rollback()
        return _render_form(request, db, user, "New business application", "/business-apps/new", "/business-apps",
                            "Create business application", form, errors, status_code=400)
    db.add(app)
    try:
        db.flush()
    except IntegrityError:  # the same name or Entra app ID saved twice at once: the first stands
        db.rollback()
        request.session["flash"] = "A business application with that name or Entra app ID already exists."
        return RedirectResponse("/business-apps", status_code=303)
    audit.record(db, user.email, "create", "business_application", app.id, f"Created business application {app.name}",
                 changes=audit.diff({}, rules.snapshot(app)))
    db.commit()
    request.session["flash"] = f"Business application {app.name} created."
    return RedirectResponse(_after_save(user, app), status_code=303)


# ------------------------------------------------------------------ detail
def _detail_context(db: Session, app: BusinessApplication, user: User, error: str | None = None) -> dict:
    today = today_utc()
    can_view_contracts = permissions.can(db, user, "contracts", "view")
    can_edit_contracts = permissions.can(db, user, "contracts", "edit")
    contract_ids = {link.contract_id for link in app.contract_links} if can_view_contracts else set()
    asset_ids = {link.asset_id for link in app.asset_links}
    contracts_for_select: list[Contract] = []
    if can_view_contracts and can_edit_contracts:
        contracts_query = db.query(Contract).filter(Contract.company_id == app.company_id)
        if contract_ids:
            contracts_query = contracts_query.filter(Contract.id.not_in(contract_ids))
        contracts_for_select = contracts_query.order_by(Contract.name.asc(), Contract.id.asc()).limit(500).all()
    assets_query = db.query(Asset).filter(Asset.company_id == app.company_id,
                                          Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))
    if asset_ids:
        assets_query = assets_query.filter(Asset.id.not_in(asset_ids))
    company = db.get(Company, app.company_id) if companies.several(db) else None
    return {
        "app": app,
        "error": error,
        "flags": rules.flags_for(app, rules.expiring_ids(db, [app.id], today)),
        "flag_labels": rules.FLAGS,
        "can_view_contracts": can_view_contracts,
        "can_edit_contracts": can_edit_contracts,
        "contract_links": (sorted(app.contract_links, key=lambda l: (l.contract.name.lower(), l.contract_id))
                           if can_view_contracts else []),
        "asset_links": sorted(app.asset_links, key=lambda l: (l.asset.asset_tag, l.asset_id)),
        "contracts_for_select": contracts_for_select,
        "assets_for_select": assets_query.order_by(Asset.asset_tag.asc(), Asset.id.asc()).limit(500).all(),
        "company_name": company.name if company else None,
    }


@router.get("/business-apps/{app_id}")
def business_app_detail(request: Request, app_id: int, db: Session = Depends(get_db),
                        user: User = Depends(user_dep("viewer"))) -> Response:
    app = _get_or_404(db, user, app_id, eager=True)
    return render(request, "business_app_detail.html", nav=NAV, **_detail_context(db, app, user))


# ------------------------------------------------------------------ edit
@router.get("/business-apps/{app_id}/edit")
def edit_business_app_page(request: Request, app_id: int, db: Session = Depends(get_db),
                           user: User = Depends(user_dep("editor"))) -> Response:
    app = _get_or_404(db, user, app_id)
    return _render_form(request, db, user, f"Edit {app.name}", f"/business-apps/{app.id}/edit", f"/business-apps/{app.id}",
                        "Save changes", rules.to_form(app), [], owner=app.owner_id)


@router.post("/business-apps/{app_id}/edit")
def update_business_app(
    request: Request,
    app_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    app = _get_or_404(db, user, app_id)
    before = rules.snapshot(app)
    errors = rules.apply_form(db, app, form, user)
    if errors:
        db.rollback()
        return _render_form(request, db, user, f"Edit {app.name}", f"/business-apps/{app.id}/edit",
                            f"/business-apps/{app.id}", "Save changes", form, errors, status_code=400,
                            owner=app.owner_id)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return _render_form(request, db, user, f"Edit {before['name']}", f"/business-apps/{app_id}/edit",
                            f"/business-apps/{app_id}", "Save changes", form,
                            ["Another business application in this company has that name or Entra app ID."],
                            status_code=400, owner=before["owner_id"])
    changes = audit.diff(before, rules.snapshot(app))
    if changes:
        audit.record(db, user.email, "update", "business_application", app.id,
                     f"Updated business application {app.name}", changes=changes)
    db.commit()
    request.session["flash"] = f"Business application {app.name} saved."
    return RedirectResponse(_after_save(user, app), status_code=303)


@router.post("/business-apps/{app_id}/delete")
def delete_business_app(
    request: Request,
    app_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    app = _get_or_404(db, user, app_id)
    name = app.name
    audit.record(db, user.email, "delete", "business_application", app.id, f"Deleted business application {name}",
                 changes=audit.diff(rules.snapshot(app), {}))
    db.delete(app)
    db.commit()
    request.session["flash"] = f"Business application {name} deleted."
    return RedirectResponse("/business-apps", status_code=303)


@router.post("/business-apps/{app_id}/confirm-owner")
def confirm_business_app_owner(
    request: Request,
    app_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    app = _get_or_404(db, user, app_id)
    if app.is_unowned:
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, "Assign an owner or team before confirming.")
    rules.confirm_owner(app)
    audit.record(db, user.email, "confirm_owner", "business_application", app.id,
                 f"Confirmed the owner of business application {app.name}")
    db.commit()
    request.session["flash"] = "Owner confirmed."
    return RedirectResponse(f"/business-apps/{app.id}", status_code=303)


# ------------------------------------------------------------------ links
def _link_error(request: Request, db: Session, app_id: int, user: User, message: str) -> Response:
    db.rollback()
    app = _get_or_404(db, user, app_id, eager=True)
    return render(request, "business_app_detail.html", status_code=400, nav=NAV,
                  **_detail_context(db, app, user, error=message))


@router.post("/business-apps/{app_id}/contracts")
def link_business_app_contract(
    request: Request,
    app_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    if not permissions.can(db, user, "contracts", "edit"):
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "Insufficient role")
    app = _get_or_404(db, user, app_id)
    contract_id = parse_id(form.get("contract_id"))
    contract = db.get(Contract, contract_id) if contract_id is not None else None
    if contract is None or (contract.company_id != user.company_id and not companies.may_switch(user)):  # #851
        return _link_error(request, db, app_id, user, "Choose an existing contract.")
    try:
        added = rules.link_contract(db, app, contract)
    except rules.CompanyMismatch as exc:
        return _link_error(request, db, app_id, user, str(exc))
    except IntegrityError:
        db.rollback()
        return RedirectResponse(f"/business-apps/{app_id}", status_code=303)
    if added:
        audit.record(db, user.email, "link", "business_application", app.id,
                     f"Linked contract {contract.name} to business application {app.name}")
    db.commit()
    return RedirectResponse(f"/business-apps/{app.id}", status_code=303)


@router.post("/business-apps/{app_id}/contracts/{link_id}/delete")
def unlink_business_app_contract(
    request: Request,
    app_id: int,
    link_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    if not permissions.can(db, user, "contracts", "edit"):
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, "Insufficient role")
    app = _get_or_404(db, user, app_id)
    link = db.query(BusinessApplicationContract).filter_by(id=link_id, application_id=app.id).first()
    if link is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Link not found")
    audit.record(db, user.email, "unlink", "business_application", app.id,
                 f"Removed contract {link.contract.name} from business application {app.name}")
    db.delete(link)
    db.commit()
    return RedirectResponse(f"/business-apps/{app.id}", status_code=303)


@router.post("/business-apps/{app_id}/assets")
def link_business_app_asset(
    request: Request,
    app_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    app = _get_or_404(db, user, app_id)
    asset_id = parse_id(form.get("asset_id"))
    asset = db.get(Asset, asset_id) if asset_id is not None else None
    if asset is None or (asset.company_id != user.company_id and not companies.may_switch(user)):  # #851
        return _link_error(request, db, app_id, user, "Choose an existing asset.")
    try:
        added = rules.link_asset(db, app, asset)
    except rules.CompanyMismatch as exc:
        return _link_error(request, db, app_id, user, str(exc))
    except IntegrityError:
        db.rollback()
        return RedirectResponse(f"/business-apps/{app_id}", status_code=303)
    if added:
        audit.record(db, user.email, "link", "business_application", app.id,
                     f"Linked asset {asset.asset_tag} to business application {app.name}")
    db.commit()
    return RedirectResponse(f"/business-apps/{app.id}", status_code=303)


@router.post("/business-apps/{app_id}/assets/{link_id}/delete")
def unlink_business_app_asset(
    request: Request,
    app_id: int,
    link_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    app = _get_or_404(db, user, app_id)
    link = db.query(BusinessApplicationAsset).filter_by(id=link_id, application_id=app.id).first()
    if link is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Link not found")
    audit.record(db, user.email, "unlink", "business_application", app.id,
                 f"Removed asset {link.asset.asset_tag} from business application {app.name}")
    db.delete(link)
    db.commit()
    return RedirectResponse(f"/business-apps/{app.id}", status_code=303)
