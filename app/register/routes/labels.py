"""QR labels and the short link (#95, docs/RECS-LABELS-SPEC.md calls 8 to 12, Task X2).

Routes: GET /a/{tag} (the short link), POST /a/{tag}/confirm (Staff confirm their own device), GET /labels (the
designer), GET /labels/preview.pdf (the first sheet, inline) and POST /labels.pdf (the download). The router is
``labels`` in ROUTER_MODULES. Assets are reloaded under the reader's scope on every request; a posted id is never
trusted. Every POST keeps require_csrf. A service error is a page message or a flash, never a 500.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import QueryParams

from app.constants import INACTIVE_STAGES
from app.models import Asset, User, today_utc
from app.security import require_csrf
from app.register.services import asset_filters, asset_merge, filter_values, labels, search_scope
from app.platform.services import branding, permissions
from app.collaboration.services import confirmations, records
from app.collaboration.services import selection, service_desk
from app.platform.services import site
from app.reporting.services import report_export
from app.templating import busy_page, fmt_date, render
from app.deps import form_values, get_db, user_dep

router = APIRouter()
log = logging.getLogger(__name__)
NO_HEADERS = {"Cache-Control": "no-store"}
NOT_FOUND = "Asset not found"  # the asset page's own words, so a short link answers as the asset page does
MAX_TAG = 40
MAX_ID = 2_147_483_647
Params = dict  # name -> list of strings


# ------------------------------------------------------------------ the short link

def _asset_by_tag(db: Session, tag: str) -> Asset | None:
    """The asset with this tag (case-insensitive), under the reader's limit. None for anything that cannot exist."""
    if not tag or len(tag) > MAX_TAG or "\x00" in tag:
        return None
    return db.query(Asset).filter(func.lower(Asset.asset_tag) == tag.lower()).first()


def _staff_owns(db: Session, asset: Asset, user: User) -> bool:
    """Staff may confirm an asset only as its owner (a person or a member of the owning team)."""
    role = confirmations.owner_role(db, asset, user)
    return role is not None and role[0] == confirmations.KIND_OWNER


@router.get("/a/{tag}")
def short_link(request: Request, tag: str, db: Session = Depends(get_db),
               user: User = Depends(user_dep("staff"))) -> Response:
    """The register's short link. Signed out, the sign-in redirect comes from user_dep before this runs. A reader who
    can see the asset goes to its page; a Staff owner gets the confirmation page; everyone else gets not found."""
    asset = _asset_by_tag(db, tag)
    merged_tag = None
    if asset is not None:  # #537: a printed label of a merged-away asset opens the asset that took its place
        went = asset_merge.visible_survivor(db, asset)
        if went is not None:
            merged_tag, asset = asset.asset_tag, went
    if asset is not None:
        if user.role != "staff":
            if records.can_see(db, user, "asset", asset.id):
                if merged_tag:
                    request.session["flash"] = f"{merged_tag} was merged into {asset.asset_tag}."
                return RedirectResponse(f"/assets/{asset.id}", status_code=303)
        elif _staff_owns(db, asset, user):
            active = asset.lifecycle_stage not in INACTIVE_STAGES
            return render(request, "short_link_confirm.html", nav="my_assets", title="Do you have this device?",
                          asset=asset, can_confirm=active, stage=asset.lifecycle_stage.replace("_", " "),
                          action=f"/a/{quote(asset.asset_tag, safe='')}/confirm")
    raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)


@router.post("/a/{tag}/confirm")
def short_link_confirm(request: Request, tag: str, db: Session = Depends(get_db),
                       user: User = Depends(user_dep("staff")), _csrf: object = Depends(require_csrf)) -> Response:
    """Staff confirm their own device: confirmations.confirm records it (audited). Anyone else gets not found."""
    asset = _asset_by_tag(db, tag)
    if asset is None or user.role != "staff" or not _staff_owns(db, asset, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    try:
        confirmations.confirm(db, asset, user)
    except confirmations.ConfirmationError as exc:
        db.rollback()
        request.session["flash"] = str(exc)
        return RedirectResponse("/my-assets", status_code=303)
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} confirmed. Next confirmation due {fmt_date(asset.next_review)}."
    return RedirectResponse("/my-assets", status_code=303)


# ------------------------------------------------------------------ what is chosen

@dataclass
class Plan:
    pairs: list  # the selection as asked, for the forms and the redirects: [(name, value), ...]
    assets: list
    dropped: int
    too_many: bool


@dataclass
class Options:
    key: str
    preset: labels.Preset
    fields: list
    start: int


def _one(params: Params, name: str, default: str = "") -> str:
    values = params.get(name) or []
    return str(values[0]) if values else default


def _query(request: Request) -> Params:
    out: Params = {}
    for key, value in request.query_params.multi_items():
        out.setdefault(key, []).append(value)
    return out


def _posted_ids(values: list) -> list:
    """Distinct positive ids from the raw values; anything that is not a plausible id is ignored."""
    out: list[int] = []
    for raw in values[:5000]:
        text = str(raw).strip()
        if text.isascii() and text.isdigit() and len(text) <= 10 and 0 < int(text) <= MAX_ID and int(text) not in out:
            out.append(int(text))
    return out


def _reload(db: Session, user: User, ids: list) -> tuple[list, int]:
    """The posted ids reloaded under the reader's scope (services/service_desk.reload). That service takes at most
    MAX_SELECTION ids a call, so the ids go in chunks: the designer's own cap is labels.MAX_LABELS."""
    found: dict[int, Asset] = {}
    dropped = 0
    step = service_desk.MAX_SELECTION
    for start in range(0, len(ids), step):
        part = service_desk.reload(db, user, "asset", ids[start:start + step])
        dropped += part.dropped
        for asset in part.records:
            found.setdefault(asset.id, asset)
    return sorted(found.values(), key=lambda a: a.asset_tag), dropped


def _filtered(db: Session, user: User, query: str, limit: int) -> list:
    """The assets the list's filter finds for ``user``: the filter selection.matching_ids runs, without its cap of
    MAX_SELECTION, read at most ``limit`` rows deep (the caller passes MAX_LABELS + 1 to see when it is over)."""
    scope = search_scope.scope_for(user)
    flt = asset_filters.parse(db, filter_values.permitted("assets", QueryParams(query), scope))
    # The label reads each asset's location: one batch for all of them, not one query a label (#402).
    query_ = scope.restrict("asset", db.query(Asset)).options(selectinload(Asset.location))
    return (asset_filters.apply(query_, flt, db, today_utc())
            .order_by(Asset.asset_tag).limit(limit).all())


def _plan(db: Session, user: User, params: Params) -> Plan:
    """Ids (ticked records), then one asset, then the list's filter. Only what the reader may see is kept."""
    cap = labels.MAX_LABELS
    ids = _posted_ids(params.get("ids", []))
    if ids:
        pairs = [("ids", str(i)) for i in ids]
        if len(ids) > cap:
            return Plan(pairs, [], 0, True)
        assets, dropped = _reload(db, user, ids)
        return Plan(pairs, assets, dropped, False)
    one = _posted_ids(params.get("asset", []))[:1]
    if one:
        assets, dropped = _reload(db, user, one)
        return Plan([("asset", str(one[0]))], assets, dropped, False)
    place = _posted_ids(params.get("location", []))[:1]
    if place:
        # A location is shared between companies, its assets are not (#1008): the scope keeps to the reader's.
        found = (search_scope.scope_for(user).restrict("asset", db.query(Asset))
                 .options(selectinload(Asset.location)).filter(Asset.location_id == place[0])
                 .order_by(Asset.asset_tag).limit(cap + 1).all())
        if len(found) > cap:
            return Plan([("location", str(place[0]))], [], 0, True)
        return Plan([("location", str(place[0]))], found, 0, False)
    query = selection.clean_query(_one(params, "query"))
    if query:
        found = _filtered(db, user, query, cap + 1)
        if len(found) > cap:
            return Plan([("query", query)], [], 0, True)
        return Plan([("query", query)], found, 0, False)
    return Plan([], [], 0, False)


def _start(params: Params, preset: labels.Preset) -> int:
    if not preset.sheet:
        return 1
    try:
        value = int(_one(params, "start", "1"))
    except ValueError:
        value = 1
    return max(1, min(value, preset.per_page))


def _options(db: Session, user: User, params: Params) -> Options:
    """The designer's choice: from the form when it was submitted (it always carries ``preset``), else the person's
    saved choice. The fields a preset cannot fit are dropped, as labels_for drops them."""
    if "preset" in params:
        key = _one(params, "preset")
        fields = labels.clean_fields(params.get("fields", []))
    else:
        key, fields = labels.preference(db, user)
    if key not in labels.PRESETS:
        key = labels.DEFAULT_PRESET
    preset = labels.PRESETS[key]
    return Options(key, preset, fields[:preset.max_fields], _start(params, preset))


def _option_pairs(opts: Options) -> list:
    return [("preset", opts.key), ("start", str(opts.start))] + [("fields", f) for f in opts.fields]


def _first_sheet(opts: Options) -> int:
    """How many labels the first sheet holds from the chosen start position (one for a roll or a single label)."""
    return opts.preset.per_page - opts.start + 1 if opts.preset.sheet else 1


# ------------------------------------------------------------------ the designer

@router.get("/labels")
def designer(request: Request, db: Session = Depends(get_db),
             user: User = Depends(user_dep("viewer"))) -> Response:
    params = _query(request)
    plan = _plan(db, user, params)
    opts = _options(db, user, params)
    count = len(plan.assets)
    state = plan.pairs + _option_pairs(opts)
    return render(
        request, "labels.html", nav="assets", title="Print labels",
        has_selection=bool(plan.pairs), too_many=plan.too_many, max_labels=labels.MAX_LABELS,
        has_address=bool(site.register_address(db)),
        dropped=plan.dropped, count=count, can_print=bool(plan.pairs) and not plan.too_many and count > 0,
        presets=list(labels.PRESETS.values()), preset=opts.preset, preset_key=opts.key, start=opts.start,
        fields=opts.fields, field_labels=list(labels.FIELDS.items()), selection_pairs=plan.pairs,
        state_pairs=state, preview_href="/labels/preview.pdf?" + urlencode(state),
        preview_count=min(count, _first_sheet(opts)),
    )


def _refuse(request: Request, pairs: list, message: str) -> RedirectResponse:
    request.session["flash"] = message
    return RedirectResponse("/labels" + ("?" + urlencode(pairs) if pairs else ""), status_code=303)


def _pdf(request: Request, db: Session, user: User, params: Params, *, preview: bool) -> Response:
    plan = _plan(db, user, params)
    opts = _options(db, user, params)
    back = plan.pairs + _option_pairs(opts)
    if plan.too_many:
        return _refuse(request, back, f"More than {labels.MAX_LABELS} labels are chosen, so nothing is printed. "
                                      "Choose fewer records.")
    if not plan.assets:
        return _refuse(request, back, "There is nothing to print. Choose records you can see first.")
    chosen = plan.assets[:_first_sheet(opts)] if preview else plan.assets
    items = labels.labels_for(chosen, opts.preset, opts.fields, site.register_address(db),
                              branding.for_request(request).organisation_name)
    try:
        data = labels.pdf(items, opts.preset, opts.start)
    except report_export.PdfBusy:  # every render slot is in use: 503 and Retry-After, not a queue (#494)
        return busy_page(request, "Other PDFs are being made right now. Try again in a few seconds.",
                         report_export.PDF_RETRY_AFTER_SECONDS)
    except Exception:  # noqa: BLE001 - WeasyPrint failing is a page message, never a 500
        log.exception("labels: the PDF could not be made")
        return _refuse(request, back, "The labels could not be made into a PDF. Try again, or print fewer labels.")
    if preview:
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": 'inline; filename="labels-preview.pdf"', **NO_HEADERS})
    labels.save_preference(db, user, opts.key, opts.fields)
    db.commit()
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{labels.filename()}"', **NO_HEADERS})


@router.get("/labels/preview.pdf")
def preview_pdf(request: Request, db: Session = Depends(get_db),
                user: User = Depends(user_dep("viewer"))) -> Response:
    """The first sheet only, inline. Nothing is saved."""
    return _pdf(request, db, user, _query(request), preview=True)


@router.post("/labels.pdf")
def download_pdf(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("viewer")),
                 _csrf: object = Depends(require_csrf), values: Params = Depends(form_values)) -> Response:
    """Every label chosen, as a download; the person's preset and fields are remembered."""
    if not permissions.can(db, user, "assets", "view"):
        raise HTTPException(403, "Insufficient role")
    return _pdf(request, db, user, values, preview=False)
