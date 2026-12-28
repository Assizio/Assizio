"""Preview the exact company decision before applying it to the reviewed portfolio."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.deps import form_fields, form_values, get_db, user_dep
from app.models import Company, User
from app.register.services import supplier_directory, supplier_policy as policy
from app.security import require_csrf
from app.templating import render

router = APIRouter()


def _proposal(form, values):
    try:
        company = int(form.get("company_id", ""))
    except ValueError:
        raise HTTPException(400, "Choose a company.") from None
    if not 1 <= company <= 2_147_483_647:
        raise HTTPException(400, "Choose a company.")
    context, delivery = form.get("context"), form.get("delivery")
    if context not in policy.CONTEXTS or delivery not in policy.DELIVERIES:
        raise HTTPException(400, "Choose a use context and a delivery type.")
    options = {key: form.get(key, "").strip() for key in (
        "version", "mode", "outcome", "reason", "conditions", "owner", "review_date")}
    if options["mode"] == "acknowledge" and not options["reason"]:
        options["reason"] = "Acknowledged a new product."
    options["products"] = values.get("products", [])
    return company, form.get("key", ""), context, delivery, options


@router.post("/suppliers/decisions/{step}")
def supplier_decision(
    request: Request,
    step: Literal["preview", "apply"],
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    values: dict[str, list[str]] = Depends(form_values),
):
    # Only the proposal that this reviewer previewed can be confirmed. Permissions
    # and the portfolio version are checked again on every save.
    signer = URLSafeTimedSerializer(request.app.state.settings.secret_key, salt="supplier-decision")
    apply = step == "apply"
    if apply:
        try:
            reviewer, proposal = signer.loads(form.get("preview", ""), max_age=1800)
        except BadData:
            raise HTTPException(400, "This preview is invalid or has expired. Preview the decision again.") from None
        if reviewer != user.id:
            raise HTTPException(403, "Preview this decision using your own account.")
    else:
        proposal = _proposal(form, values)
    company, key, context, delivery, options = proposal
    scope = supplier_directory.scope_for_user(db, user, company)
    if not scope.review:
        raise HTTPException(403, "Company-wide supplier review permission is required.")
    error = None
    changes = []
    status = 200
    try:
        changes = policy.decide(db, scope, key, context, delivery, actor=user.email, apply=apply, **options)
    except policy.Conflict as exc:
        error, status = str(exc), 409
    except ValueError as exc:
        error, status = str(exc), 422
    except PermissionError:
        raise HTTPException(403, "Company-wide supplier review permission is required.") from None
    except LookupError:
        raise HTTPException(404, "Supplier or product unavailable.") from None
    else:
        if apply:
            db.commit()
            request.session["flash"] = "Acknowledgement saved." if options["mode"] == "acknowledge" else "Decision saved."
            return RedirectResponse(supplier_directory.profile_url(key, company, context, delivery), status_code=303)
    if error:
        db.rollback()
    profile = policy.directory(db, scope, context, delivery).get(key)
    if profile is None and status != 409:
        raise HTTPException(404, "Supplier or publisher unavailable.")
    return render(
        request, "supplier_preview.html", status_code=status, nav="suppliers",
        policy=policy, scope=scope, profile=profile, company=db.get(Company, company),
        profile_url=supplier_directory.profile_url(key, company, context, delivery) if profile else "/suppliers",
        context=context, delivery=delivery, options=options, changes=changes, error=error,
        preview=None if error else signer.dumps((user.id, proposal)),
    )
