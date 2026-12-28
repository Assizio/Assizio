"""Licences from Microsoft 365 (2.38.0, FINAL; trimmed to a read-only view in 3.6.0, issue #418): the licences
list with the leavers who still hold one, a product's page with who holds it, and Import now.

Editors and admins see licences, because they show who holds what and who has left (docs/M365-LICENCES-SPEC.md,
design call 22); Import now is Admin only (or a custom role with the run-connectors action). The price form, the
prices setting and the reclaim CSV were removed in 3.6.0, so their addresses answer 404. Everything that changes
data is in app/m365/services/licences.py; templates (licences.html, licence_product.html) are built on the context
here.
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import User
from app.security import require_csrf
from app.platform.services import access, jobs, permissions
from app.m365.services import licences
from app.register.services import teams
from app.templating import render
from app.collaboration.routes import discussion
from app.deps import get_db, user_dep

router = APIRouter()
PAGE = "/licences"


def _when(record: dict | None) -> dict | None:
    if not record:
        return None
    try:
        at = datetime.fromisoformat(str(record.get("at")))
    except ValueError:
        at = None
    return {"at": at, "ok": record.get("ok") is True, "message": str(record.get("message") or "")}


def _list_page(request: Request, db: Session, user: User) -> Response:
    config = teams.directory_config(db)
    from sqlalchemy import func
    from app.models import LicenceProduct as Product
    from app.m365.services import listing_guard
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue

    query = db.query(Product).filter(Product.tenant_id.in_([t for t in licences.tenants(db) if t]),
                                     listing_guard.tenant(db, user, Product.tenant_id))
    # The leaver review covers the whole authorised list, independent of product filters and paging.
    listed = query.filter(Product.gone_at.is_(None), Product.holders.any())
    leavers = licences.leaver_licences(db, listed, user.company_id)
    name = func.coalesce(func.nullif(Product.product_name, ""), func.nullif(Product.sku_part_number, ""), Product.sku_id)
    fields = [Field("name", "Product", "text", name), Field("part", "Part number", "text", Product.sku_part_number),
              Field("status", "Status", "text", Product.capability_status)]
    context = queue(db, user, request, "licences", query, fields,
                    dict(name="Product", part="Part number", status="Status"), [name, Product.sku_part_number],
                    [Product.gone_at.is_not(None), func.lower(name), Product.id])
    items = context.pop("rows")
    return render(
        request, "licences.html", nav="licences",
        products=[p for p in items if p.gone_at is None], gone=[p for p in items if p.gone_at is not None],
        **context, leaver_licences=leavers, is_admin=user.role == "admin" and access.current(db) is None,
        can_import=permissions.may_run_connectors(db, user),  # 2.47.0: a custom role with the action too
        connected=bool(config.tenant_id and config.client_id and config.has_secret),
        last_import=_when(licences.last_import(db)), label=licences.label,
    )


@router.get(PAGE)
def licences_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(user_dep("editor"))) -> Response:
    return _list_page(request, db, user)


@router.get(PAGE + "/{product_id}")
def licence_product_page(product_id: str, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(user_dep("editor"))) -> Response:
    item = licences.product(db, product_id)
    if item is None:
        raise HTTPException(status_code=404)
    from sqlalchemy import func, or_
    from sqlalchemy.orm import joinedload
    from app.models import LicenceHolder as Holder, LicenceProduct
    from app.m365.services import listing_guard
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue

    if not db.query(LicenceProduct.id).filter(LicenceProduct.id == item.id,
            listing_guard.tenant(db, user, LicenceProduct.tenant_id)).first():
        raise HTTPException(status_code=404)
    query = db.query(Holder).options(joinedload(Holder.user)).filter(
        Holder.product_id == item.id, or_(Holder.user_id.is_(None), Holder.user.has(User.company_id == user.company_id)))
    fields = [Field("name", "Person", "text", Holder.display_name), Field("email", "Address", "text", Holder.email),
              Field("enabled", "Account enabled", "boolean", Holder.account_enabled),
              Field("group", "Assigned through a group", "boolean", Holder.via_group)]
    context = queue(db, user, request, "licence_assignments", query, fields,
                    dict(name="Person", group="Assigned through", enabled="Account", left="Left"),
                    [Holder.display_name, Holder.email], [func.lower(Holder.display_name), Holder.email, Holder.id])
    holders = context.pop("rows")
    return render(
        request, "licence_product.html", nav="licences", product=item, title=licences.label(item), holders=holders, **context,
        reasons={h.id: licences.holder_reason(h) for h in holders}, reason_labels=licences.REASON_LABELS,
        **discussion.thread_context(db, request, user, "licence_product", item.id),
    )


@router.post(PAGE + "/import")
def run_licence_import(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("admin")),
                       _csrf: object = Depends(require_csrf)) -> Response:
    request.session["flash"] = jobs.request_run(db, "import.licences", "The licence import", actor=user.email)
    db.commit()
    return RedirectResponse(PAGE, status_code=303)
