"""Software request routes: list, record, edit, detail, create-asset and delete (1.1).

Requests are raised and reviewed in the organisation's service desk (#432); editors record the decision and
the review outcomes here so approved software traces back to its approval.
"""
from __future__ import annotations

from math import ceil
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status as http_status
from fastapi.responses import RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app import constants
from app.models import Asset, AuditEvent, SoftwareRequest, Supplier, User
from app.platform.services import modules
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.register.services import assets as asset_service, register_conflicts
from app.platform.services import access, audit
from app.register.services import filter_builder, filter_values, register_lists
from app.collaboration.services import request_filters
from app.register.services.search_scope import scope_for
from app.platform.services import permissions
from app.collaboration.services import requests as request_service
from app.register.services import verdict as verdict_service
from app.templating import render

router = APIRouter()

PER_PAGE = 50

_FORM_TITLE = "Record a decision"


def _ref(req: SoftwareRequest) -> str:
    """Human reference for audit summaries: the service desk ticket or '#id'."""
    return req.fs_ticket or "#" + str(req.id)




def _form_context(db: Session, user: User, values: dict, errors: list[str],
                  stored: SoftwareRequest | None = None) -> dict:
    # #851: people of the person's own company, and the owner the stored request already names.
    return {
        "values": values,
        "errors": errors,
        "users": db.query(User).filter(User.is_active.is_(True), or_(
            User.company_id == user.company_id, User.id == (stored.owner_id if stored is not None else None)))
            .order_by(User.display_name).all(),
        "suppliers": db.query(Supplier).order_by(Supplier.name).all(),
    }


def _get_request_or_404(db: Session, request_id: int, user: User) -> SoftwareRequest:
    """A request by id, or 404. A request has no company until its asset is made; from then it follows the asset's
    (#851). The asset is read with no tag limit: a limit hides the asset, not the decision."""
    req = db.get(SoftwareRequest, request_id)
    if req is not None and req.asset_id is not None:
        with access.unlimited(db):
            company_id = db.query(Asset.company_id).filter(Asset.id == req.asset_id).scalar()
        if company_id != user.company_id:
            req = None
    if req is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Software request not found")
    return req


@router.get("/requests")
def list_requests(
    request: Request,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
    _module: None = Depends(modules.require("software_requests")),
):
    # 2.39.0: the list's own parser (services/request_filters); unknown values are dropped.
    scope = scope_for(user)
    redirect = register_lists.redirect(db, user, "requests", request)
    if redirect:
        return redirect
    try:
        scoped = filter_values.permitted("requests", request.query_params, scope, strict=True)
        flt = request_filters.parse(db, scoped, strict=True)
    except ValueError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None
    keep = register_lists.extra(request.query_params)
    q = flt.q
    decision = (flt.selected("decision") or ("",))[0]
    application_type = (flt.selected("application_type") or ("",))[0]
    query = request_filters.apply(db.query(SoftwareRequest), flt)
    query = register_lists.apply(db, scope, "requests", request.query_params, query)
    query = query.order_by(SoftwareRequest.decision_date.desc().nullslast(), SoftwareRequest.id.desc())

    total = query.count()
    pages = max(1, ceil(total / PER_PAGE))
    try:
        page_number = int(page)
    except ValueError:
        page_number = 1
    current_page = min(max(1, page_number), pages)
    # The list rows show the linked asset and review outcomes: load them in fixed queries.
    requests_ = (
        query.options(selectinload(SoftwareRequest.reviews), selectinload(SoftwareRequest.asset))
        .offset((current_page - 1) * PER_PAGE)
        .limit(PER_PAGE)
        .all()
    )

    builder = filter_builder.build(db, "requests", "/requests", flt.query_pairs(), request.query_params, scope, keep=keep)

    def pager_url(target_page: int) -> str:
        """Every chosen filter and the page (2.39.0: from the parsed filter)."""
        return "/requests?" + urlencode(flt.query_pairs() + keep + [("page", str(target_page))])

    return render(
        request,
        "requests_list.html",
        nav="requests",
        requests=requests_,
        q=q or "",
        decision=decision or "",
        application_type=application_type or "",
        page=current_page,
        pages=pages,
        total=total,
        prev_url=pager_url(current_page - 1) if current_page > 1 else None,
        next_url=pager_url(current_page + 1) if current_page < pages else None,
        builder=builder,
        controls=register_lists.controls(db, user, "requests", "/requests", request.query_params, total),
    )


@router.get("/requests/new")
def new_request_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _module: None = Depends(modules.require("software_requests")),
):
    return render(
        request,
        "request_form.html",
        nav="requests",
        title=_FORM_TITLE,
        form_action="/requests/new",
        back_url="/requests",
        submit_label="Create request",
        **_form_context(db, user, {}, []),
    )


@router.post("/requests/new")
def create_request(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: str = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    _module: None = Depends(modules.require("software_requests")),
):
    values, reviews, errors = request_service.validate_request_form(form, db, None, user)
    if errors:
        return render(
            request,
            "request_form.html",
            nav="requests",
            title=_FORM_TITLE,
            form_action="/requests/new",
            back_url="/requests",
            submit_label="Create request",
            **_form_context(db, user, form, errors),
        )
    values["asset_id"] = None  # the asset link is set only by create-asset, never by a submitted form
    req = SoftwareRequest()
    request_service.apply_request(req, values, reviews)
    req.created_by = user.email
    db.add(req)
    db.flush()
    audit.record(
        db,
        user.email,
        "create",
        "software_request",
        req.id,
        f"Created software request {_ref(req)}",
        changes=audit.diff({}, request_service.request_snapshot(req)),
    )
    db.commit()
    request.session["flash"] = f"Software request {req.application_name} recorded."
    return RedirectResponse(f"/requests/{req.id}", status_code=303)


@router.get("/requests/{request_id}")
def request_detail(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
    _module: None = Depends(modules.require("software_requests")),
):
    req = _get_request_or_404(db, request_id, user)
    events = (
        db.query(AuditEvent)
        .filter(AuditEvent.entity_type == "software_request", AuditEvent.entity_id == req.id)
        .order_by(AuditEvent.id.desc())
        .all()
    )
    reviews_by_stage = {review.stage: review for review in req.reviews}
    return render(
        request,
        "request_detail.html",
        nav="requests",
        req=req,
        reviews_by_stage=reviews_by_stage,
        events=events,
        verdict=verdict_service.request_verdict(req, reviews_by_stage),  # record header (2.26.0)
        # #376: creating the asset needs edit on assets too, and no tag limit on the person.
        can_create_asset=permissions.can(db, user, "assets", "edit") and access.current(db) is None,
    )


@router.get("/requests/{request_id}/edit")
def edit_request_page(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _module: None = Depends(modules.require("software_requests")),
):
    req = _get_request_or_404(db, request_id, user)
    return render(
        request,
        "request_form.html",
        nav="requests",
        title=f"Edit request {_ref(req)}",
        form_action=f"/requests/{req.id}/edit",
        back_url=f"/requests/{req.id}",
        submit_label="Save changes",
        **_form_context(db, user, request_service.request_to_form(req), [], req),
    )


@router.post("/requests/{request_id}/edit")
def update_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: str = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    _module: None = Depends(modules.require("software_requests")),
):
    req = _get_request_or_404(db, request_id, user)
    old = request_service.request_snapshot(req)
    values, reviews, errors = request_service.validate_request_form(form, db, req, user)
    if errors:
        return render(
            request,
            "request_form.html",
            nav="requests",
            title=f"Edit request {_ref(req)}",
            form_action=f"/requests/{req.id}/edit",
            back_url=f"/requests/{req.id}",
            submit_label="Save changes",
            **_form_context(db, user, form, errors, req),
        )
    values["asset_id"] = req.asset_id  # the asset link is set only by create-asset, never by the edit form
    request_service.apply_request(req, values, reviews)
    changes = audit.diff(old, request_service.request_snapshot(req))
    if changes:
        audit.record(
            db,
            user.email,
            "update",
            "software_request",
            req.id,
            f"Updated software request {_ref(req)}",
            changes=changes,
        )
    db.commit()
    request.session["flash"] = f"Software request {_ref(req)} updated."
    return RedirectResponse(f"/requests/{req.id}", status_code=303)


@router.post("/requests/{request_id}/create-asset")
def create_asset_from_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: str = Depends(require_csrf),
    _module: None = Depends(modules.require("software_requests")),
):
    req = _get_request_or_404(db, request_id, user)
    ref = _ref(req)
    # #376: this makes a new asset, so it needs edit on assets as well as on requests (a custom role may have only
    # the second), and someone limited to some tags cannot make an asset they would not then be allowed to see.
    if not permissions.can(db, user, "assets", "edit"):
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail="You cannot create assets.")
    if access.current(db) is not None:
        request.session["flash"] = "Your access is limited to some tags, so you cannot create an asset from a request."
        return RedirectResponse(f"/requests/{req.id}", status_code=303)
    if req.decision not in constants.APPROVED_DECISIONS:
        request.session["flash"] = "Only approved or conditionally approved requests can create an asset."
        return RedirectResponse(f"/requests/{req.id}", status_code=303)
    if req.asset_id is not None:
        request.session["flash"] = "This request is already linked to an asset."
        return RedirectResponse(f"/requests/{req.id}", status_code=303)
    asset = request_service.asset_from_request(req)
    asset.company_id = user.company_id  # #851: the company of the person creating it
    if register_conflicts.check_people(db, asset):
        request.session["flash"] = ("The owner of this request is in another company. Change the owner, then create "
                                    "the asset.")
        return RedirectResponse(f"/requests/{req.id}", status_code=303)
    asset.asset_tag = asset_service.next_asset_tag(db, asset.category)
    db.add(asset)
    db.flush()
    old = request_service.request_snapshot(req)
    # Approval and link availability can both change while the asset is being prepared.
    claimed = (
        db.query(SoftwareRequest)
        .filter(
            SoftwareRequest.id == req.id,
            SoftwareRequest.decision.in_(constants.APPROVED_DECISIONS),
            SoftwareRequest.asset_id.is_(None),
        )
        .update({SoftwareRequest.asset_id: asset.id}, synchronize_session=False)
    )
    if claimed == 0:
        db.rollback()
        current = _get_request_or_404(db, request_id, user)
        if current.asset_id is not None:
            request.session["flash"] = "This request is already linked to an asset."
            return RedirectResponse(f"/assets/{current.asset_id}", status_code=303)
        request.session["flash"] = "Approval changed before the asset could be linked. Review the request."
        return RedirectResponse(f"/requests/{request_id}", status_code=303)
    db.refresh(req)
    audit.record(
        db,
        user.email,
        "create",
        "asset",
        asset.id,
        f"Created {asset.asset_tag} from software request {ref}",
        changes=audit.diff({}, asset_service.asset_snapshot(asset)),
    )
    audit.record(
        db,
        user.email,
        "update",
        "software_request",
        req.id,
        f"Linked {asset.asset_tag} to software request {ref}",
        changes=audit.diff(old, request_service.request_snapshot(req)),
    )
    db.commit()
    request.session["flash"] = f"Asset {asset.asset_tag} created from {ref}."
    return RedirectResponse(f"/assets/{asset.id}", status_code=303)


@router.post("/requests/{request_id}/delete")
def delete_request(
    request: Request,
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: str = Depends(require_csrf),
    _module: None = Depends(modules.require("software_requests")),
):
    req = _get_request_or_404(db, request_id, user)
    ref = _ref(req)
    audit.record(
        db,
        user.email,
        "delete",
        "software_request",
        req.id,
        f"Deleted software request {ref}",
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff(request_service.request_snapshot(req), {}),
    )
    db.delete(req)
    db.commit()
    request.session["flash"] = f"Software request {ref} deleted."
    return RedirectResponse("/requests", status_code=303)
