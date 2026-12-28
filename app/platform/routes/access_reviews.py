"""Review evidence and administrative ownership, separate from access changes."""

from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import AccessDecision, Company, Integration, ServiceAccount, User, utcnow
from app.platform.services import access, access_reviews as reviews, audit, entitlements, review_auth, review_register as register, sso
from app.platform.services.review_auth import PATH
from app.security import require_csrf
from app.templating import render

router = APIRouter()


def _unassigned(db, actor):
    if not actor.is_owner:
        raise HTTPException(403, "Only an Owner may allocate a service account.")
    return db.query(ServiceAccount).filter(ServiceAccount.company_id.is_(None))


def _detail_url(company, kind, ident):
    return PATH + "?" + urlencode(dict(company_id=company, kind=kind, id=ident))


def _selection(request, db, actor, now):
    params = request.query_params
    if any(len(params.getlist(k)) > 1 for k in ("company_id", "kind", "id")):
        raise HTTPException(400, "Select one company and one record.")
    if "kind" in params or "id" in params:
        if set(params) != {"company_id", "kind", "id"}:
            raise HTTPException(400, "Open one record without list filters.")
        company = reviews.review_company(db, actor, params.get("company_id"))
        kind, ident = params.get("kind"), parse_id(params.get("id"))
        row, profile = register.load(db, request.app, actor, company, kind, ident, now)
        return company, row, profile, _detail_url(company, kind, ident)
    return None


@router.get(PATH)
def index(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin"))):
    now = utcnow()
    detail = _selection(request, db, user, now)
    shared = dict(nav="users", kinds=register.KINDS, outcomes=register.OUTCOMES, today=now.date())
    if detail:
        company, row, profile, url = detail
        revision = register.revision(row, profile)
        history = (db.query(AccessDecision).filter_by(review_id=profile.id)
                   .order_by(AccessDecision.revision.desc()).all()) if profile else []
        owners = db.query(User.id, User.display_name, User.email).filter_by(
            company_id=company, is_active=True).order_by(User.display_name, User.id).all()
        return render(request, "access_review.html", company=company, row=row, history=history, url=url,
                      owners=owners, revision=revision, earliest=now.date() + timedelta(days=1),
                      auth=review_auth.context(request, user, ["decision", revision]), **shared)
    company, items, listing = register.register(db, user, request.query_params, now)
    rows = []
    for item in items:
        review = register.listed(db, request.app, user, company, item, now)
        rows.append((review, item.owner, _detail_url(company, item.kind, item.subject_id)))
    choices = db.query(Company.id, Company.name)
    if not user.is_owner:
        choices = choices.filter(Company.id == company)
    legacy = (_unassigned(db, user).order_by(ServiceAccount.name).all()
              if user.is_owner and entitlements.active_can_write(entitlements.INTELLIGENCE)
              and not listing["controls"].get("error") else [])
    pending = request.session.get("review_service")
    confirmed = review_auth.context(request, user, ["assign", company, pending])
    return render(request, "access_reviews.html", company=company, companies=choices.order_by(Company.name).all(),
                  rows=rows, legacy=legacy, exports=[
                      (action, label, review_auth.context(request, user, [action, company, listing["selection"]]))
                      for action, label in (("export", "Download evidence CSV"),
                                            ("export_visible", "Download visible columns CSV"))],
                  assign_auth=confirmed, service_id=pending if confirmed["checked"] else None, **listing, **shared)


@router.post(PATH)
def submit(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
           form: dict[str, str] = Depends(form_fields), csrf: bool = Depends(require_csrf)):
    now = utcnow()
    action = form.get("action")
    detail = _selection(request, db, user, now)
    if detail and action == "decision":
        company, row, profile, back = detail
        target = [action, register.revision(row, profile)]
    elif not detail and action in ("assign", "export", "export_visible"):
        company, _, listing = register.register(db, user, request.query_params, now)
        if listing["controls"].get("error"):
            raise HTTPException(400, "Repair this view before continuing.")
        back = PATH + ("?" + request.url.query if request.url.query else "")
        if action == "assign":
            if not entitlements.active_can_write(entitlements.INTELLIGENCE):
                raise HTTPException(403, "Assigning service accounts requires Assizio Intelligence write access.")
            ident = parse_id(form.get("service_id"))
            if not _unassigned(db, user).filter_by(id=ident).first():
                raise HTTPException(409, "Choose an unallocated service account.")
            target = [action, company, ident]
        else:
            target = [action, company, listing["selection"]]
    else:
        raise HTTPException(400, "Choose a supported review action.")
    if form.get("verify") == "1":
        if sso.safe_next(back) != back:
            raise HTTPException(400, "Save this view and reopen it by name before confirming.")
        if action == "assign":
            request.session["review_service"] = ident
        return review_auth.begin(request, db, user, target, back)
    review_auth.require(request, db, user, target, form)
    request.session.pop("review_service", None)
    access.install(db, user)
    reviews.review_company(db, user, company)
    if action == "decision":
        if row.subject.kind == "integration":
            kind = db.query(Integration.kind).filter_by(id=row.subject.id, company_id=company).scalar()
            required = entitlements.connector_entitlement(kind)
        else:
            required = entitlements.INTELLIGENCE if row.subject.kind in ("assistant", "service") else ""
        if required and not entitlements.active_can_write(required):
            raise HTTPException(403, f"{entitlements.MODULE_LABELS[required]} write access is required for this review.")
        row, profile = register.load(db, request.app, user, company, row.subject.kind, row.subject.id, utcnow())
        try:
            register.save(db, user, row, profile, form, utcnow())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        request.session["flash"] = "Decision recorded. Access has not changed."
    elif action == "assign":
        service = _unassigned(db, user).filter_by(id=ident).with_for_update().one_or_none()
        if service is None:
            raise HTTPException(409, "Choose an unallocated service account.")
        service.company_id = company
        audit.record(db, user.email, "update", "service_account", service.id,
                     f"Allocated service account to company {company} for administration")
        db.commit()
        request.session["flash"] = "Service account allocated. Review its access and purpose."
    else:
        current, items, listing = register.register(db, user, request.query_params, now, export=True)
        if current != company or listing["controls"].get("error") or target[-1] != listing["selection"]:
            raise HTTPException(409, "Reload the review selection.")
        if action == "export_visible":
            data = register.visible_csv(db, request.app, user, company, items, now, listing)
        else:
            rows = (register.listed(db, request.app, user, company, item, now) for item in items)
            data = reviews.evidence_csv(db, user, company, rows, now)
        audit.record(db, user.email, "export", "access_review", None,
                     f"Company {company}, generated review evidence for {listing['total']} records, "
                     f"{action} selection {listing['selection']}")
        db.commit()
        suffix = "-visible" if action == "export_visible" else ""
        name = f"access-reviews-{company}-{now.date()}{suffix}.csv"
        return Response(data, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})
    return RedirectResponse(back, status_code=303)
