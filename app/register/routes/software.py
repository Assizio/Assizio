"""Software catalogue and versioned read API."""
from dataclasses import asdict
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import QueryParams

from app.deps import api_user, form_fields, get_db, user_dep
from app.models import User
from app.platform.services import permissions
from app.platform.services.api_v1 import Error, Page, bounds, page_response
from app.register.services import software_links, software_query, software_views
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


@router.get("/software/{product}")
def product_page(product: str, request: Request, db: Session = Depends(get_db),
                 user: User = Depends(user_dep("viewer"))):
    return software_views.page(request, db, user, detail=product)


@router.post("/software/{product}/decision")
def decision(product: str, request: Request, db: Session = Depends(get_db),
             user: User = Depends(user_dep("editor", unlimited=True)),
             _csrf: object = Depends(require_csrf), form: dict = Depends(form_fields)):
    from dataclasses import replace
    from datetime import date
    from app.connectors.services import software_catalogue as catalogue
    from app.platform.services.form_errors import FieldError
    scope = software_query.reader(db, user, request.query_params)
    if not (scope.unrestricted and permissions.can(db, user, "suppliers", "edit")):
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
    if not errors:
        try:
            catalogue.decide(db, replace(scope, review=True), product, choice, next_review=review,
                             personal_data=personal or None, ai_use=ai or None, notes=form.get("notes"),
                             actor=user.email)
            db.commit()
        except PermissionError:
            db.rollback()
            raise HTTPException(403, "Company-wide permission to decide software is required.")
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
