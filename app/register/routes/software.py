"""Software catalogue and versioned read API."""
from dataclasses import asdict
from urllib.parse import urlencode
from typing import Literal

from itsdangerous import BadData, URLSafeTimedSerializer

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import QueryParams

from app.deps import api_user, form_fields, get_db, user_dep
from app.models import User
from app.platform.services import permissions
from app.platform.services.api_v1 import Error, Page, bounds, page_response
from app.register.services import software_corrections, software_links, software_query, software_views
from app.security import require_csrf

router = APIRouter()
ERRORS = {code: {"model": Error} for code in (400, 403, 404, 422)}


@router.get("/software")
def software(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    return software_views.page(request, db, user)


@router.get("/software.csv")
def software_csv(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    return software_views.page(request, db, user, csv=True)


@router.get("/software/reports/usage")
@router.get("/software/reports/usage.csv")
def usage_report(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    from urllib.parse import urlencode
    from app.platform.services import audit, csvio
    from app.register.services.supplier_directory import _positive_id
    from app.reporting.services import software_insights
    from app.templating import render

    from app.register.services import evidence_lists as lists
    if not request.url.path.endswith(".csv"):
        request = lists.resolved_request(request, db, user, "software_usage")
    if set(request.query_params) - {"expr", "columns", "company_id", "context", "q", "product", "asset_id", "comparison_at", "page"}:
        raise HTTPException(400, "Choose an installed product or device. Usage needs all reporting sources.")
    scope, params, items, _ = software_views.selection(request, db, user)
    number = _positive_id(params.pop("page", "1"))
    rows = list(software_insights.results(items, params))
    labels = {"title": "Product", "device": "Asset ID", "status": "Usage", "source": "Source",
              "metric": "Metric", "value": "Value", "unit": "Unit", "start": "Start (UTC)",
              "end": "End excluded (UTC)", "last": "Last activity"}
    controls = lists.model(db, user, "software_usage", "/software/reports/usage", params, labels,
                           len(rows), required=("title", "device"))
    if request.url.path.endswith(".csv"):
        fields = ["product", "title", "asset_id", "device", "status", "source", "metric", "unit",
                  "value", "start", "end", "last", "href"]
        if "columns" in params:
            fields = controls["selected"]
        text = csvio.to_csv(fields, ([r[k] for k in fields] for r in rows))
        audit.record(db, user.email, "export", "software", None,
                     f"Usage report for company {scope.company} · {len(rows)} rows")
        db.commit()
        return Response(text, media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="software-usage.csv"'})
    return render(request, "software_insights.html", nav="area_software", query=urlencode(params),
                  labels=labels, controls=controls,
                  rows=rows[(number-1)*100:number*100], page=number, more=number*100 < len(rows),
                  count=len({(r["product"], r["asset_id"]) for r in rows}))


@router.get("/software/decisions/new")
def new_pre_install_decision_form(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
):
    from datetime import timedelta
    from sqlalchemy import select
    from app.models import BusinessApplication, Supplier, today_utc
    from app.templating import render

    scope = software_query.reader(db, user, request.query_params)
    if not (
        scope.unrestricted
        and permissions.can(db, user, "suppliers", "edit")
        and permissions.can(db, user, "assets", "edit")
    ):
        raise HTTPException(403, "Company-wide permission to decide software is required.")
    apps = db.scalars(
        select(BusinessApplication)
        .join(User, User.id == BusinessApplication.owner_id)
        .where(
            BusinessApplication.company_id == scope.company,
            User.company_id == scope.company,
            User.is_active.is_(True),
        )
        .order_by(BusinessApplication.name_key)
    ).all()
    suppliers = db.scalars(select(Supplier).order_by(Supplier.name)).all()
    default_review = (today_utc() + timedelta(days=365)).isoformat()
    return render(
        request,
        "software_decision_new.html",
        nav="area_software",
        scope=scope,
        apps=apps,
        suppliers=suppliers,
        errors=[],
        values={
            "title": "",
            "publisher": "",
            "decision": "approved",
            "next_review": default_review,
            "personal_data": "",
            "ai_use": "",
            "conditions": "",
            "service_desk_ref": "",
            "service_desk_url": "",
            "business_app_id": "",
            "supplier_id": "",
            "notes": "",
        },
    )


def _optional_int(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.isascii() and text.isdecimal():
        val = int(text)
        return val if 0 < val <= 2_147_483_647 else -1
    return -1


@router.post("/software/decisions/new")
def create_pre_install_decision(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
    form: dict = Depends(form_fields),
):
    from dataclasses import replace
    from datetime import date
    from sqlalchemy import select
    from app.connectors.services import software_catalogue as catalogue
    from app.models import BusinessApplication, Supplier
    from app.platform.services.form_errors import FieldError
    from app.templating import render

    scope = software_query.reader(db, user, request.query_params)
    if not (
        scope.unrestricted
        and permissions.can(db, user, "suppliers", "edit")
        and permissions.can(db, user, "assets", "edit")
    ):
        raise HTTPException(403, "Company-wide permission to decide software is required.")

    errors = []
    title = (form.get("title") or "").strip()
    publisher = (form.get("publisher") or "").strip()
    if not title:
        errors.append(FieldError("Enter the software title.", "title"))
    elif len(title) > 300:
        errors.append(FieldError("Keep the title to 300 characters.", "title"))
    if not publisher:
        errors.append(FieldError("Enter the publisher or vendor name.", "publisher"))
    elif len(publisher) > 300:
        errors.append(FieldError("Keep the publisher name to 300 characters.", "publisher"))
    choice = form.get("decision", "")
    if choice not in ("approved", "denied"):
        errors.append(FieldError("Choose approved or not approved.", "decision"))
    review = None
    if form.get("next_review", "").strip():
        try:
            review = date.fromisoformat(form["next_review"].strip())
        except ValueError:
            errors.append(FieldError("Enter the next review as a date.", "next_review"))
    personal, ai = form.get("personal_data", ""), form.get("ai_use", "")
    if personal not in ("", *catalogue.PERSONAL_DATA):
        errors.append(FieldError("Choose not assessed, yes or no.", "personal_data"))
    if ai not in ("", *catalogue.AI_USE):
        errors.append(FieldError("Choose not assessed, none, AI feature or AI service.", "ai_use"))
    if len(form.get("notes", "")) > 2000:
        errors.append(FieldError("Keep notes to 2,000 characters.", "notes"))
    if len(form.get("conditions", "")) > 2000:
        errors.append(FieldError("Keep conditions to 2,000 characters.", "conditions"))
    if len(form.get("service_desk_ref", "")) > 120:
        errors.append(FieldError("Keep service desk reference to 120 characters.", "service_desk_ref"))
    app_id = _optional_int(form.get("business_app_id"))
    if app_id == -1:
        errors.append(FieldError("Choose a valid business application.", "business_app_id"))
    sup_id = _optional_int(form.get("supplier_id"))
    if sup_id == -1:
        errors.append(FieldError("Choose a valid supplier.", "supplier_id"))

    created = None
    if not errors:
        try:
            created = catalogue.create_pre_install_decision(
                db,
                replace(scope, review=True),
                title=title,
                publisher=publisher,
                decision=choice,
                next_review=review,
                personal_data=personal or None,
                ai_use=ai or None,
                notes=form.get("notes"),
                conditions=form.get("conditions"),
                reviewer_id=user.id,
                business_app_id=app_id,
                supplier_id=sup_id,
                service_desk_ref=form.get("service_desk_ref"),
                service_desk_url=form.get("service_desk_url"),
                actor=user.email,
            )
            db.commit()
        except PermissionError:
            db.rollback()
            raise HTTPException(403, "Company-wide permission to decide software is required.")
        except catalogue.DecisionValidationError as exc:
            db.rollback()
            errors.append(FieldError(str(exc), exc.field))
        except ValueError as exc:
            db.rollback()
            errors.append(FieldError(str(exc), "decision"))

    if errors or created is None:
        apps = db.scalars(
            select(BusinessApplication)
            .join(User, User.id == BusinessApplication.owner_id)
            .where(
                BusinessApplication.company_id == scope.company,
                User.company_id == scope.company,
                User.is_active.is_(True),
            )
            .order_by(BusinessApplication.name_key)
        ).all()
        suppliers = db.scalars(select(Supplier).order_by(Supplier.name)).all()
        return render(
            request,
            "software_decision_new.html",
            status_code=422,
            nav="area_software",
            scope=scope,
            apps=apps,
            suppliers=suppliers,
            errors=errors,
            values=form,
        )

    request.session["flash"] = f"Pre-install software decision saved for {created.title}."
    query = urlencode({"company_id": scope.company})
    return RedirectResponse(f"/software/{created.product}?{query}#decision", status_code=303)


@router.get("/software/{product}")
def product_page(product: str, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer"))):
    return software_views.page(request, db, user, detail=product)


@router.post("/software/{product}/correction/{step}")
def correct_name(product: str, step: Literal["preview", "apply"], request: Request,
                 db: Session = Depends(get_db), user: User = Depends(user_dep("editor", unlimited=True)),
                 _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)):
    from app.platform.services.form_errors import FieldError

    scope = software_query.reader(db, user, request.query_params)
    context = software_views.product_context(request.query_params)
    if context["delivery"] != "installed" or not software_corrections.permitted(db, scope, user):
        raise HTTPException(403, "Company-wide permission to review installed software is required.")
    signer = URLSafeTimedSerializer(request.app.state.settings.secret_key, salt="software-correction")
    identity = [user.id, scope.company, product]
    expected = None
    if step == "apply":
        try:
            bound, proposal, expected = signer.loads(form.get("preview", ""), max_age=1800)
        except BadData:
            raise HTTPException(400, "The preview is invalid or has expired. Preview again.") from None
        if bound != identity:
            raise HTTPException(403, "Preview this product with your own account.")
    else:
        proposal = [form.get("kind", ""), form.get("name", "").strip(), form.get("undo", "")]
    values = dict(kind=proposal[0], name=proposal[1])
    try:
        result = software_corrections.review(db, scope, user, product, proposal, expected=expected)
    except PermissionError:
        raise HTTPException(403, "Company-wide reconciliation access is required.") from None
    except (software_corrections.Changed, ValueError) as exc:
        db.rollback()
        if expected is not None or isinstance(exc, software_corrections.Changed):
            raise HTTPException(409, "This correction has changed. Review the current evidence and preview again.") from None
        values["errors"] = [FieldError(str(exc), "name")]
    else:
        if step == "apply":
            db.commit()
            request.session["flash"] = "Name correction undone." if result["undo"] else "Name correction applied."
            query = urlencode({"company_id": scope.company, "context": context["context"]})
            if result["undo"]:
                # Removing an alias can split the last observation off this URL.
                return RedirectResponse(f"/software?{query}", status_code=303)
            return RedirectResponse(f"/software/{product}?{query}#corrections", status_code=303)
        values.update(result=result, token=signer.dumps((identity, proposal, result["version"])))
    return software_views.page(request, db, user, detail=product, correction=values)


@router.post("/software/{product}/decision")
def decision(product: str, request: Request, db: Session = Depends(get_db),
             user: User = Depends(user_dep("editor", unlimited=True)),
             _csrf: object = Depends(require_csrf), form: dict = Depends(form_fields)):
    from dataclasses import replace
    from datetime import date
    from app.connectors.services import software_catalogue as catalogue
    from app.platform.services.form_errors import FieldError
    scope = software_query.reader(db, user, request.query_params)
    if not (
        scope.unrestricted
        and permissions.can(db, user, "suppliers", "edit")
        and permissions.can(db, user, "assets", "edit")
    ):
        raise HTTPException(403, "Company-wide permission to decide software is required.")
    selection = software_views.product_context(request.query_params)
    errors = []
    choice = form.get("decision", "")
    if choice not in ("approved", "denied"):
        errors.append(FieldError("Choose approved or not approved.", "decision"))
    review = None
    if form.get("next_review", "").strip():
        try:
            review = date.fromisoformat(form["next_review"].strip())
        except ValueError:
            errors.append(FieldError("Enter the next review as a date.", "next_review"))
    personal, ai = form.get("personal_data", ""), form.get("ai_use", "")
    if personal not in ("", *catalogue.PERSONAL_DATA):
        errors.append(FieldError("Choose not assessed, yes or no.", "personal_data"))
    if ai not in ("", *catalogue.AI_USE):
        errors.append(FieldError("Choose not assessed, none, AI feature or AI service.", "ai_use"))
    if len(form.get("notes", "")) > 2000:
        errors.append(FieldError("Keep notes to 2,000 characters.", "notes"))
    if len(form.get("conditions", "")) > 2000:
        errors.append(FieldError("Keep conditions to 2,000 characters.", "conditions"))
    if len(form.get("service_desk_ref", "")) > 120:
        errors.append(FieldError("Keep service desk reference to 120 characters.", "service_desk_ref"))
    app_id = _optional_int(form.get("business_app_id"))
    if app_id == -1:
        errors.append(FieldError("Choose a valid business application.", "business_app_id"))
    sup_id = _optional_int(form.get("supplier_id"))
    if sup_id == -1:
        errors.append(FieldError("Choose a valid supplier.", "supplier_id"))
    if not errors:
        try:
            catalogue.decide(
                db,
                replace(scope, review=True),
                product,
                choice,
                next_review=review,
                personal_data=personal or None,
                ai_use=ai or None,
                notes=form.get("notes"),
                conditions=form.get("conditions"),
                reviewer_id=user.id,
                business_app_id=app_id,
                supplier_id=sup_id,
                service_desk_ref=form.get("service_desk_ref"),
                service_desk_url=form.get("service_desk_url"),
                actor=user.email,
            )
            db.commit()
        except PermissionError:
            db.rollback()
            raise HTTPException(403, "Company-wide permission to decide software is required.")
        except catalogue.DecisionValidationError as exc:
            db.rollback()
            errors.append(FieldError(str(exc), exc.field))
        except ValueError as exc:
            db.rollback()
            errors.append(FieldError(str(exc), "decision"))
    if errors:
        return software_views.page(request, db, user, detail=product, decision_errors=errors, decision_values=form)
    request.session["flash"] = "Software decision saved."
    query = urlencode(dict(company_id=scope.company, **selection))
    return RedirectResponse(f"/software/{product}?{query}#decision", status_code=303)


@router.post("/software/{product}/applications")
def application(product: str, request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("editor", unlimited=True)),
                _csrf: object = Depends(require_csrf), form: dict = Depends(form_fields)):
    scope = software_query.reader(db, user, form)
    if form.get("action") == "create" and not permissions.can(db, user, "people"):
        raise HTTPException(403, "People access is required to select an owner.")
    params = QueryParams(dict(company_id=scope.company, **software_views.product_context(form)))
    try:
        software_links.change(db, scope, product, user.email, form)
        db.commit()
    except (HTTPException, IntegrityError) as exc:
        db.rollback()
        if isinstance(exc, HTTPException) and exc.status_code not in (400, 409):
            raise
        error = exc if isinstance(exc, HTTPException) else HTTPException(
            409, "The application changed. Reload the product before linking it.")
        return software_views.page(request, db, user, detail=product, application_error=error, application_params=params)
    request.session["flash"] = "Business application links saved."
    return RedirectResponse(f"/software/{product}?{params}#applications", status_code=303)


@router.get("/api/v1/software", responses=ERRORS)
def products(request: Request, response: Response, page: int = 1, limit: int = 100,
             db: Session = Depends(get_db), user: User = Depends(api_user)) -> Page[dict]:
    scope, params, items, _ = software_views.selection(request, db, user, compact=True)
    page, limit = bounds(page, limit)
    fields = software_views.api_columns(params)
    recorded = software_views.decisions_for(db, scope)
    rows = [software_views.summary(p, params, recorded) for p in items[(page-1)*limit:page*limit]]
    if fields:
        rows = [{k: row[k] for k in fields} for row in rows]
    return page_response(response, rows, page=page, limit=limit, total=len(items))


@router.get("/api/v1/software/{product}/devices", responses=ERRORS)
def devices(product: str, request: Request, response: Response, page: int = 1, limit: int = 100,
            db: Session = Depends(get_db), user: User = Depends(api_user)) -> Page[dict]:
    scope, params, items, _ = software_views.selection(request, db, user, detail=product)
    page, limit = bounds(page, limit)
    matches = software_views.device_rows(items[0], params.get("search", ""))
    rows = [dict(company_id=scope.company, product=product, asset_id=key, decision=items[0].outcome,
                 comparison_at=params["comparison_at"], evidence=[asdict(r) for r in evidence])
            for key, evidence in matches[(page-1)*limit:page*limit]]
    fields = software_views.api_columns(params, devices=True)
    if fields:
        keys = {"device": "tag", "source": "source", "version": "version", "observed": "observed",
                "imported": "imported", "freshness": "state"}
        rows = [{"evidence": [{k: r[keys[k]] for k in fields} for r in row["evidence"]]} for row in rows]
    return page_response(response, rows, page=page, limit=limit, total=len(matches))
