"""CSV exports, the printable ISO/IEC 27001 asset register and the two-step asset import."""
from __future__ import annotations

import functools

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.datastructures import UploadFile
from sqlalchemy import false
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Asset,
    Company,
    Contract,
    ContractAsset,
    ReconciliationQueueItem,
    User,
    today_utc,
    utcnow,
)
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.register.services import asset_filters, contract_filters
from app.register.services import csv_import_service
from app.platform.services import companies, permissions
from app.register.services import custom_fields
from app.platform.services import csvio
from app.register.services import filter_values, list_filters, register_lists
from app.reporting.services import coverage_dates, reports
from app.register.services.categories import Registry
from app.register.services.search_scope import scope_for
from app.config import Settings
from app.templating import render

router = APIRouter()

# (column key, header) for /export/assets.csv. The headers are the keys themselves so
# that an exported register re-imports unchanged (machine-readable names).
ASSET_COLUMNS: tuple[tuple[str, str], ...] = (
    ("asset_tag", "asset_tag"),
    ("name", "name"),
    ("category", "category"),
    ("subtype", "subtype"),
    ("owner_email", "owner_email"),
    ("owner_group", "owner_group"),
    ("custodian_email", "custodian_email"),
    ("classification", "classification"),
    ("criticality", "criticality"),
    ("confidentiality", "confidentiality"),
    ("integrity", "integrity"),
    ("availability", "availability"),
    ("lifecycle_stage", "lifecycle_stage"),
    ("location", "location"),
    ("supplier", "supplier"),
    ("purchase_date", "purchase_date"),
    ("warranty_end", "warranty_end"),
    ("support_end", "support_end"),
    ("end_of_life", "end_of_life"),
    ("next_review", "next_review"),
    ("last_reviewed", "last_reviewed"),
    ("serial_number", "serial_number"),
    ("hostname", "hostname"),
    ("source", "source"),
    ("last_seen", "last_seen"),
)
# #273 (3.1.0): the asset's company, by name. Written after the custom fields, so the earlier columns of an export
# stay where they were; the import matches it by name.
COMPANY_COLUMN = ("company", "company")


def custom_export_columns(db: Session) -> list[custom_fields.FieldInfo]:
    """The custom field definitions the CSV export writes a column for: the active ones."""
    return custom_fields.active_fields(db)


def import_columns(db: Session) -> list[tuple[str, str]]:
    """The columns an upload may carry: the standard ones plus custom.<key> for every
    defined field, active or not, so a register exported before a field was switched off
    still imports (the service ignores a value for an inactive field)."""
    standard = list(ASSET_COLUMNS)
    custom = [(field.csv_column, field.csv_column) for field in custom_fields.definitions(db)]
    return standard + custom + [COMPANY_COLUMN]


def custom_row_values(db: Session, asset: Asset, fields: list[custom_fields.FieldInfo]) -> list[str]:
    """The custom part of an export row, in `fields` order (people as emails, ticks as yes)."""
    stored = custom_fields.values_of(asset)
    return [custom_fields.to_csv_value(db, field, stored.get(field.key)) for field in fields]

CONTRACT_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "kind",
    "reference",
    "supplier",
    "owner_email",
    "start_date",
    "end_date",
    "notice_days",
    "notice_by",
    "auto_renew",
    "annual_cost",
    "currency",
    "quantity",
    "status",
    "asset_tags",
)


# ---------------------------------------------------------------------------
# Shared list filters and row builders
# ---------------------------------------------------------------------------

def asset_row_values(asset: Asset) -> list[object]:
    """One asset as an export row, in ASSET_COLUMNS order."""
    return [
        asset.asset_tag,
        asset.name,
        asset.category,
        asset.subtype,
        asset.owner.email if asset.owner else None,
        asset.owner_group,
        asset.custodian.email if asset.custodian else None,
        asset.classification,
        asset.criticality,
        asset.confidentiality,
        asset.integrity,
        asset.availability,
        asset.lifecycle_stage,
        asset.location.name if asset.location else None,
        asset.supplier.name if asset.supplier else None,
        asset.purchase_date,
        asset.warranty_end,
        asset.support_end,
        asset.end_of_life,
        asset.next_review,
        asset.last_reviewed,
        asset.serial_number,
        asset.hostname,
        asset.source,
        asset.last_seen,
    ]


def asset_export_rows(db, items, fields, scope):
    """Load person-type custom values once per batch, in the same company as the asset."""
    from itertools import batched

    people = [f.key for f in fields if f.type == "person"]
    for batch in batched(items, 250):
        stored = [custom_fields.values_of(asset) for asset in batch]
        ids = {values[key] for values in stored for key in people if isinstance(values.get(key), int)}
        emails = {}
        if ids and (scope is None or scope.allows("person")):
            emails = {(company, ident): email for company, ident, email in
                      db.query(User.company_id, User.id, User.email).filter(User.id.in_(ids))}
        for asset, values in zip(batch, stored):
            custom = []
            for field in fields:
                value = values.get(field.key)
                if field.type == "person":
                    custom.append(emails.get((asset.company_id, value), "") if isinstance(value, int) else "")
                else:
                    custom.append(custom_fields.to_csv_value(db, field, value))
            yield asset, asset_row_values(asset) + custom


def contract_row_values(contract: Contract) -> list[object]:
    """One contract as an export row, in CONTRACT_COLUMNS order."""
    tags = [a.asset_tag for a in sorted((link.asset for link in contract.asset_links
                                       if link.asset and link.asset.company_id == contract.company_id),
                                      key=lambda a: a.asset_tag)]
    return [
        contract.id,
        contract.name,
        contract.kind,
        contract.reference,
        contract.supplier.name if contract.supplier else None,
        contract.owner.email if contract.owner else None,
        contract.start_date,
        contract.end_date,
        contract.notice_days,
        reports.renewal_notice_date(contract),
        contract.auto_renew,
        contract.annual_cost,
        contract.currency,
        contract.quantity,
        contract.status,
        tags,
    ]


# ---------------------------------------------------------------------------
# CSV downloads
# ---------------------------------------------------------------------------

@router.get("/export/assets.csv")
def export_assets_csv(
    request: Request,
    q: str | None = None,
    category: str | None = None,
    stage: str | None = None,
    owner: str | None = None,
    classification: str | None = None,
    source: str | None = None,
    department: str | None = None,
    filter: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    """Every asset matching the /assets filters as a CSV download."""
    today = utcnow().date()
    # Shared filters (2.15.0): exactly the /assets list's rules, so the download matches the list.
    # #342: the same permitted step as the list, so a role that may not see people cannot filter by owner.
    from app.register.services import list_views

    params = list_views.explicit(db, user, "assets", request.query_params)
    scope = scope_for(user)
    flt = asset_filters.parse(db, filter_values.permitted("assets", params, scope))
    if flt.problem:
        raise HTTPException(400, f"Filter paused. {flt.problem}")
    flt = coverage_dates.for_list(request, flt, user, scope)
    sq_ids: list[int] | None = None
    raw_sq = (params.get("saved_query_id") or "").strip()
    if raw_sq:
        from app.platform import extensions

        match_fn = extensions.load().capability("query.matching_asset_ids")
        if not callable(match_fn):
            raise HTTPException(400, "saved_query_id requires Assizio Intelligence.")
        try:
            sq_row, sq_ids = match_fn(db, user, raw_sq)
        except ValueError as exc:
            raise HTTPException(getattr(exc, "status", 403), str(exc)) from None
        if sq_row is None or sq_ids is None:
            raise HTTPException(404, "Saved query not found.")

    cp_ids: frozenset[int] | None = None
    raw_cp = (params.get("coverage_policy_id") or "").strip()
    raw_bucket = (params.get("policy_bucket") or "").strip().lower()
    if raw_cp or raw_bucket:
        from app.platform import extensions

        if not raw_cp:
            raise HTTPException(400, "policy_bucket requires coverage_policy_id.")
        cp_fn = extensions.load().capability("coverage.matching_policy_bucket_ids")
        if not callable(cp_fn):
            raise HTTPException(400, "coverage_policy_id requires Assizio Intelligence.")
        try:
            cp_policy, cp_ev, cp_ids = cp_fn(db, user, raw_cp, raw_bucket or "review_now")
        except ValueError as exc:
            raise HTTPException(getattr(exc, "status", 403), str(exc)) from None
        if cp_policy is None or cp_ev is None or cp_ids is None:
            raise HTTPException(404, "Coverage policy not found.")

    def _apply_sq(q):
        from sqlalchemy import Integer, any_, bindparam
        from sqlalchemy.dialects.postgresql import ARRAY

        if sq_ids is not None:
            if not sq_ids:
                return q.filter(false())
            q = q.filter(Asset.id == any_(bindparam("sq_ids", sorted(sq_ids), type_=ARRAY(Integer))))
        if cp_ids is not None:
            if not cp_ids:
                return q.filter(false())
            q = q.filter(Asset.id == any_(bindparam("cp_ids", sorted(cp_ids), type_=ARRAY(Integer))))
        return q

    if params.get("evidence") == "coverage":
        if not flt.tools:
            raise HTTPException(400, "Choose a tool filter for the coverage download.")
        assets = (_apply_sq(asset_filters.asset_query(db, flt, today))
                  .with_entities(Asset.id, Asset.asset_tag, Asset.name).yield_per(500))
        return Response(content=coverage_dates.evidence_csv(db, flt, assets), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="coverage-evidence.csv"'})
    if params.get("projection") == "visible":
        from app.register.services import asset_columns

        columns, _, selected = asset_columns.configuration(db, scope, params.get("area"),
                                                            params)
        labels = {c.key: c.label for c in columns}
        query = _apply_sq(asset_filters.asset_query(db, flt, today))
        filename = f"assizio-evidence-{today.isoformat()}.csv" if params.get("evidence") == "pack" else "visible-assets.csv"
        return Response(content=csvio.to_csv([labels[k] for k in selected],
                                              asset_columns.export_rows(db, query, selected, flt.tools)),
                        media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    query = asset_filters.asset_query(db, flt, today).options(
        # The four relationships asset_row_values reads, in one batch each instead of
        # one lazy load per row.
        selectinload(Asset.owner),
        selectinload(Asset.custodian),
        selectinload(Asset.location),
        selectinload(Asset.supplier),
    )
    query = _apply_sq(query)
    fields = custom_export_columns(db)
    company_names = {company.id: company.name for company in db.query(Company)}
    rows = [row + [company_names.get(asset.company_id)]
            for asset, row in asset_export_rows(db, query.yield_per(250), fields, scope)]
    columns = list(ASSET_COLUMNS) + [(field.csv_column, field.csv_column) for field in fields] + [COMPANY_COLUMN]
    if not scope.allows("person") or not scope.allows("supplier"):
        # #342: leave out the people columns (owner, custodian, person-type custom fields) for a role without people.
        person_keys = set()
        if not scope.allows("person"):
            person_keys = {"owner_email", "custodian_email", "owner_group"} | {f.csv_column for f in fields if f.type == "person"}
        if not scope.allows("supplier"):
            person_keys.add("supplier")
        keep = [i for i, (key, _) in enumerate(columns) if key not in person_keys]
        columns = [columns[i] for i in keep]
        rows = [[row[i] for i in keep] for row in rows]
    return Response(
        content=csvio.to_csv([header for _, header in columns], rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="assets-{today.isoformat()}.csv"'},
    )


def contract_export_columns(scope) -> list[str]:
    """Contract export columns allowed for ``scope`` (#448): strip owner_email without person, asset_tags without asset."""
    hidden: set[str] = set()
    if not scope.allows("person"):
        hidden.add("owner_email")
    if not scope.allows("asset"):
        hidden.add("asset_tags")
    if not scope.allows("supplier"):
        hidden.add("supplier")
    return [col for col in CONTRACT_COLUMNS if col not in hidden]


@router.get("/export/contracts.csv")
def export_contracts_csv(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    """The contracts as a CSV download: all of them, or those the contract list's filters choose.

    3.14.0 (#578): the same filters as the list and the API (services/contract_filters), so an export of
    ``/contracts?due=overdue`` holds exactly the contracts that list and Home's Renewals overdue count. Parameters of a
    field this person may not filter on are dropped first, as on the list."""
    from app.register.services import list_views

    scope = scope_for(user)
    try:
        params = list_views.explicit(db, user, "contracts", request.query_params)
        params = filter_values.permitted("contracts", params, scope, strict=True)
        flt = contract_filters.parse(db, params, strict=True)
    except ValueError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None
    query = register_lists.apply(db, scope, "contracts", params,
                                 contract_filters.apply(db.query(Contract), flt, today_utc()))
    if params.get("projection") == "visible":
        cols = register_lists.columns(scope, "contracts")
        labels = {c.key: c.label for c in cols}
        keys = list_filters.selected_columns(params, cols, labels)
        def row(item):
            values = {"name": item.name, "kind": item.kind, "status": item.status, "end_date": item.end_date,
                      "annual_cost": item.annual_cost, "owner": item.owner.display_name if item.owner else "",
                      "supplier": item.supplier.name if item.supplier else item.raw_vendor_name}
            return [values[k] for k in keys]
        items = query.options(selectinload(Contract.owner), selectinload(Contract.supplier)).order_by(
            Contract.end_date.asc().nullslast(), Contract.name, Contract.id)
        return Response(content=csvio.to_csv([labels[k] for k in keys], [row(c) for c in items.yield_per(200)]),
                        media_type="text/csv", headers={"Content-Disposition": "attachment; filename=contracts.csv"})
    contracts = (
        query
        .options(
            # Relationships contract_row_values reads: supplier, owner, and the linked
            # assets through asset_links (the links, then the assets, in one batch each).
            selectinload(Contract.supplier),
            selectinload(Contract.owner),
            selectinload(Contract.asset_links).selectinload(ContractAsset.asset),
        )
        .order_by(Contract.name.asc())
        .all()
    )
    columns = contract_export_columns(scope)
    keep = [i for i, col in enumerate(CONTRACT_COLUMNS) if col in columns]
    rows = [[row[i] for i in keep] for row in (contract_row_values(contract) for contract in contracts)]
    return Response(
        content=csvio.to_csv(columns, rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="contracts-{utcnow().date().isoformat()}.csv"'},
    )


# ---------------------------------------------------------------------------
# Printable register
# ---------------------------------------------------------------------------

def _register_sections(registry: Registry, assets: list[Asset]) -> list[dict]:
    """One section per category in registry order, hidden ones included when they hold
    assets; assets in a category the registry does not know get a final section each,
    labelled with the raw key (an old or imported category the admin never seeded)."""
    sections: list[dict] = []
    known = set(registry.categories)
    for key in registry.categories:
        group = [asset for asset in assets if asset.category == key]
        if group:
            sections.append({"key": key, "label": registry.label(key), "assets": group})
    stray: dict[str, list[Asset]] = {}
    for asset in assets:
        if asset.category not in known:
            stray.setdefault(asset.category, []).append(asset)
    for key, group in stray.items():
        sections.append({"key": key, "label": registry.label(key), "assets": group})
    return sections


# The estate bar on the register (2.29.0): the three largest categories in accent shades, the rest together.
ESTATE_SHADES = ("s1", "s2", "s3")


def estate_slices(sections: list[dict], total: int) -> list[dict]:
    """The register's categories as slices of one bar: the three largest by count, then "Other categories".

    Proportions, so accent shades and never status colours (DESIGN.md section 3). Each slice carries its count
    and its x and width in percent of the bar, for SVG attributes (the CSP allows no inline styles)."""
    if not total:
        return []
    ordered = sorted(sections, key=lambda s: (-len(s["assets"]), s["label"]))
    slices = [{"label": s["label"], "count": len(s["assets"]), "shade": shade}
              for s, shade in zip(ordered, ESTATE_SHADES)]
    rest = sum(len(s["assets"]) for s in ordered[len(ESTATE_SHADES):])
    if rest:
        others = len(ordered) - len(ESTATE_SHADES)
        slices.append({"label": f"Other categories ({others})", "count": rest, "shade": "s4"})
    x = 0.0
    for piece in slices:
        piece["x"] = round(x, 3)
        piece["width"] = round(piece["count"] * 100 / total, 3)
        x += piece["count"] * 100 / total
    return slices


@router.get("/export/register")
def export_register(
    request: Request,
    include_disposed: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    from app.reporting.services import register_views

    return register_views.print_register(request, db, user, include_disposed)


# ---------------------------------------------------------------------------
# Unified CSV/spreadsheet asset import (mapping, dry-run preview, sync/worker apply)
# ---------------------------------------------------------------------------

def _can_auto_create_lookups(db: Session, user: User) -> bool:
    return permissions.can(db, user, "assets", "edit") or permissions.can(db, user, "suppliers", "edit")


def _render_import(
    request: Request,
    db: Session,
    user: User,
    *,
    error: str | None = None,
    job=None,
    unknown_headers: list[str] | None = None,
    summary: dict | None = None,
    token: str | None = None,
) -> Response:
    return render(
        request,
        "import_wizard.html",
        nav="assets",
        columns=import_columns(db),
        can_auto_create_lookups=_can_auto_create_lookups(db, user),
        sync_threshold=csv_import_service.SYNC_APPLY_THRESHOLD,
        error=error,
        job=job,
        unknown_headers=unknown_headers or [],
        summary=summary,
        token=token,
    )


def _plan_row(
    db: Session,
    settings: Settings,
    row_number: int,
    row: dict[str, str],
    *,
    targets=None,
    user: User | None = None,
) -> tuple[dict, str, list[str]]:
    """Backwards-compatible single-row planner delegating to ``csv_import_service._plan_row_form``."""
    tag = (row.get("asset_tag") or "").strip()
    existing = None
    if tag:
        existing = (
            targets.get(tag)
            if targets is not None
            else db.query(Asset).filter(Asset.asset_tag == tag).first()
        )
        if existing is None:
            return {}, "update", [f"Row {row_number}: Unknown asset tag '{tag}'."]
    mode = "update" if existing else "create"
    form_values, errors = csv_import_service._plan_row_form(
        db,
        row_number,
        row,
        existing,
        user=user,
        auto_create_lookups=False,
        pending_suppliers={},
        pending_locations={},
    )
    return form_values, mode, errors


@router.get("/import/assets")
def import_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    """The CSV import wizard: upload, map columns if needed, preview, then apply."""
    return _render_import(request, db, user)


@router.post("/import/assets")
async def import_assets(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """POST a file for column-mapping / dry-run preview, or a preview token + confirm to apply."""
    form = await request.form()
    file = form.get("file")
    if isinstance(file, UploadFile) and file.filename:
        data = await file.read(csvio.MAX_BACKGROUND_UPLOAD_BYTES + 1)
        auto_create = str(form.get("auto_create_lookups") or "") == "1"
        return await anyio.to_thread.run_sync(
            functools.partial(_dry_run, request, db, user, data, file.filename, auto_create)
        )
    token = str(form.get("token") or "").strip()
    if token and form.get("confirm"):
        force_bg = str(form.get("background") or "") == "1"
        return await anyio.to_thread.run_sync(
            functools.partial(_apply, request, db, user, token, force_bg)
        )
    return _render_import(request, db, user, error="Choose a CSV file to import.")


@router.post("/import/assets/map")
def import_assets_map(
    request: Request,
    form: dict[str, str] = Depends(form_fields),
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """Save/apply a column mapping (or toggle opt-in lookup auto-creation) and compute the dry-run preview."""
    submitted = {str(k): str(v) for k, v in form.items()}
    return _map_and_preview(request, db, user, submitted)


@router.get("/import/assets/jobs/{token}")
def import_job_status_page(
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    """Progress and duplicate-review page for a CSV import job (works with or without JS)."""
    job = csv_import_service.get_owned_job(db, token, user)
    if job is None:
        raise HTTPException(404, "Import job not found.")
    queue_q = db.query(ReconciliationQueueItem).filter(
        ReconciliationQueueItem.import_job_id == job.id,
    )
    if not companies.may_switch(user):
        queue_q = queue_q.filter(ReconciliationQueueItem.company_id == user.company_id)
    queued_items = queue_q.order_by(ReconciliationQueueItem.id.asc()).limit(200).all()
    return render(
        request,
        "import_job_status.html",
        nav="assets",
        job=job,
        queued_items=queued_items,
    )


@router.get("/import/assets/jobs/{token}/status")
def import_job_status_json(
    token: str,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> JSONResponse:
    """Live JSON status endpoint polled by ``import-progress.js``."""
    job = csv_import_service.get_owned_job(db, token, user)
    if job is None:
        raise HTTPException(404, "Import job not found.")
    return JSONResponse(
        {
            "status": job.status,
            "total_rows": job.total_rows,
            "processed_rows": job.processed_rows,
            "created_count": job.created_count,
            "updated_count": job.updated_count,
            "unchanged_count": job.unchanged_count,
            "ambiguous_count": job.ambiguous_count,
            "error_count": job.error_count,
            "error_message": job.error_message,
        }
    )


def _dry_run(
    request: Request,
    db: Session,
    user: User,
    data: bytes,
    filename: str,
    auto_create_lookups: bool,
) -> Response:
    columns = [key for key, _ in import_columns(db)]
    if len(data) > csvio.MAX_BACKGROUND_UPLOAD_BYTES:
        return _render_import(request, db, user, error="The file is larger than 50 MB.")
    try:
        job, unknown_headers = csv_import_service.create_or_update_job_from_upload(
            db,
            request.app.state.settings,
            user,
            data,
            filename,
            columns,
            auto_create_lookups=auto_create_lookups,
        )
    except csvio.CsvImportError as exc:
        db.rollback()
        return _render_import(request, db, user, error=str(exc))

    csv_import_service.remember_session_token(request.session, job.token)
    if job.status == "mapping":
        return _render_import(request, db, user, job=job, unknown_headers=unknown_headers)

    summary = job.summary_json or {}
    token = job.token if not summary.get("error_rows") else None
    return _render_import(request, db, user, job=job, summary=summary, token=token)


def _map_and_preview(
    request: Request,
    db: Session,
    user: User,
    submitted: dict[str, str],
) -> Response:
    job_token = (submitted.get("job_token") or "").strip()
    if not csv_import_service.owns_session_token(request.session, job_token):
        return _render_import(
            request,
            db,
            user,
            error="This import has expired or does not belong to you. Upload the file again.",
        )
    job = csv_import_service.get_owned_job(db, job_token, user)
    if job is None or job.status not in ("mapping", "preview") or job.expires_at <= utcnow():
        csv_import_service.discard_session_token(request.session, job_token)
        return _render_import(
            request,
            db,
            user,
            error="This import has expired or does not belong to you. Upload the file again.",
        )

    if submitted.get("edit_mapping") == "1":
        if not job.payload_gzip:
            return _render_import(
                request,
                db,
                user,
                error="This import's file payload is no longer available. Upload the file again.",
            )
        job.status = "mapping"
        job.updated_at = utcnow()
        db.commit()
        return _render_import(request, db, user, job=job)

    columns = [key for key, _ in import_columns(db)]
    keep_mapping = submitted.get("keep_mapping") == "1"
    if keep_mapping:
        col_map = dict(job.column_map or {})
        remember = False
    else:
        col_map, map_errors = csv_import_service.validate_submitted_mapping(
            list(job.raw_headers or []), submitted, columns
        )
        if map_errors:
            return _render_import(request, db, user, job=job, error=" ".join(map_errors))
        remember = submitted.get("remember_mapping") == "1"

    auto_create = submitted.get("auto_create_lookups") == "1"
    try:
        preview = csv_import_service.update_mapping_and_preview(
            db,
            request.app.state.settings,
            job,
            user,
            column_map=col_map,
            auto_create_lookups=auto_create,
            remember_mapping=remember,
        )
    except csvio.CsvImportError as exc:
        db.rollback()
        return _render_import(request, db, user, error=str(exc))

    token = job.token if not preview.has_errors else None
    return _render_import(request, db, user, job=job, summary=preview.summary, token=token)


def _apply(
    request: Request,
    db: Session,
    user: User,
    token: str,
    force_background: bool = False,
) -> Response:
    if not csv_import_service.owns_session_token(request.session, token):
        return _render_import(
            request,
            db,
            user,
            error="This import has expired or does not belong to you. Upload the file again.",
        )

    job = csv_import_service.get_owned_job(db, token, user)
    if job is None or job.status != "preview" or job.expires_at <= utcnow():
        csv_import_service.discard_session_token(request.session, token)
        return _render_import(
            request,
            db,
            user,
            error="This import has expired or does not belong to you. Upload the file again.",
        )

    run_in_bg = force_background or job.total_rows > csv_import_service.SYNC_APPLY_THRESHOLD
    claimed = csv_import_service.claim_preview_job(
        db,
        token,
        user,
        target_status="queued" if run_in_bg else "running",
        enqueue_worker=run_in_bg,
    )
    if claimed is None:
        csv_import_service.discard_session_token(request.session, token)
        return _render_import(
            request,
            db,
            user,
            error="This import has expired or does not belong to you. Upload the file again.",
        )
    csv_import_service.discard_session_token(request.session, token)

    if run_in_bg:
        return RedirectResponse(f"/import/assets/jobs/{claimed.token}", status_code=303)

    ok, message, stats = csv_import_service.execute_import_job(
        db, request.app.state.settings, claimed.id, atomic_single_tx=True
    )
    if not ok:
        refreshed = db.get(type(claimed), claimed.id)
        summary = (refreshed.summary_json if refreshed else None) or (stats if "row_errors" in stats else None)
        return _render_import(
            request,
            db,
            user,
            error=None if summary and summary.get("row_errors") else message,
            summary=summary,
        )

    if stats.get("queued"):
        request.session["flash"] = message
        return RedirectResponse(f"/import/assets/jobs/{claimed.token}", status_code=303)

    request.session["flash"] = message
    return RedirectResponse("/assets", status_code=303)
