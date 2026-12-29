"""My items (2.9.0 as My assets; the portal from 2.20.0): each signed-in person's own items.

FINAL: who sees what and who may confirm are services/confirmations and services/portal rules. The page
template (my_assets.html) is built on this context; see docs/OWNER-CONFIRMATION-SPEC.md and
docs/USER-PORTAL-SPEC.md. Staff accounts (the level below viewer) can open this page and nothing of the
register beyond it.

Context added in 2.20.0:
- ``in_name``: list of portal.PortalItem (``.asset``, ``.roles`` as labels such as "Assigned user") for the
  active assets where the person is the assigned user or custodian.
- ``is_staff``: the person has the staff level. Then show ``summary_fields`` instead of links to asset pages.
- ``summary_fields``: portal.STAFF_FIELDS, (label, getter name) pairs; read each value with
  ``portal.summary(asset)`` passed as ``summaries`` (asset id to a list of (label, text) pairs, text already
  formatted, "" when empty) for every asset on the page.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.models import User
from app.security import require_csrf
from app.collaboration.services import checkouts, confirmations
from app.platform.services import portal
from app.register.services import moves, verdict
from app.templating import render
from app.deps import get_db, user_dep

router = APIRouter()


@router.get("/my-assets")
def my_assets_page(request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("staff"))) -> Response:
    """The signed-in person's active assets, owned personally or through a team, due first."""
    from app.platform.services import modules

    raw_page = request.query_params.get("deliveries", "1")
    page = max(1, int(raw_page)) if raw_page.isascii() and raw_page.isdigit() and len(raw_page) < 8 else 1
    deliveries = moves.awaiting_receipt(db, user, page)
    from sqlalchemy import case, or_

    from app.models import Asset, today_utc
    from app.register.services.list_filters import Field
    from app.register.services.queue_lists import queue
    from app.register.services.search_scope import own_items_clause

    loans = modules.enabled(db, "checkouts")
    query = db.query(Asset.id).filter(Asset.company_id == user.company_id, own_items_clause(user.id, checkouts=loans))
    fields = [Field("asset_tag", "Asset ID", "text", Asset.asset_tag), Field("name", "Name", "text", Asset.name),
              Field("model", "Model", "text", Asset.model)]
    labels = dict(asset="Asset", category="Category", owned="Owned", status="Status", due="Next due",
                  last="Last confirmed", since="Since", acceptance="Acceptance", role="Your role")
    priority = case((or_(Asset.next_review.is_(None), Asset.next_review <= today_utc()), 0), else_=1)
    context = queue(db, user, request, "my_assets", query, fields, labels, [Asset.asset_tag, Asset.name, Asset.model],
                    (priority, Asset.next_review.asc().nullslast(), Asset.asset_tag, Asset.id))
    ids = [row.id for row in context.pop("rows")]
    controls = context["controls"]
    subset = bool(controls["expr"] or controls["q"] or context["queue_prev"] or context["queue_next"])
    rows = confirmations.my_assets(db, user, ids=ids)
    in_name = portal.items_in_name(db, user, ids=ids)
    if loans:
        to_accept = checkouts.awaiting_acceptance(db, user, ids=ids)
        held = checkouts.held_by(db, user, ids=ids)
    else:
        to_accept, held = [], []
    shown = [r.asset for r in rows] + [i.asset for i in in_name] + [c.asset for c in to_accept] + [c.asset for c in held]
    due = sum(1 for r in rows if r.status == confirmations.STATUS_DUE)
    due_soon = sum(1 for r in rows if r.status == confirmations.STATUS_DUE_SOON)
    return render(
        request, "my_assets.html", nav="my_assets", rows=rows, subset=subset, **context,
        teams=confirmations.user_teams(db, user),
        due_count=0 if subset else sum(1 for r in rows if r.status != confirmations.STATUS_CONFIRMED),
        status_labels=confirmations.STATUS_LABELS, due_soon_days=confirmations.DUE_SOON_DAYS,
        # Laptop check-out (2.10.0): devices checked out to this person, and those waiting for acceptance.
        to_accept=to_accept, held=held, deliveries=deliveries[:25], deliveries_page=page, more=len(deliveries) > 25,
        terms=checkouts.current_terms(db),
        # 2.20.0: the portal.
        in_name=in_name, is_staff=user.role == "staff", summary_fields=portal.STAFF_FIELDS,
        summaries=portal.summaries(db, shown),
        # 2.30.0: what the person has to do, as the record pages' verdict line (no extra query).
        todo=verdict.my_items_verdict(len(to_accept), due, due_soon),
    )


@router.post("/my-assets/confirm-all")
def confirm_all(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff")),
                _csrf: object = Depends(require_csrf)) -> Response:
    """Confirm every asset on My assets that is due or due soon."""
    count = confirmations.confirm_all_due(db, user)
    db.commit()
    request.session["flash"] = (f"{count} assets confirmed." if count != 1 else "1 asset confirmed.") if count \
        else "Nothing was due."
    return RedirectResponse("/my-assets", status_code=303)
