"""CSV exports, the printable ISO/IEC 27001 asset register and the two-step asset import."""
from __future__ import annotations

import functools

import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from starlette.datastructures import UploadFile
from sqlalchemy import false
from sqlalchemy.orm import Query, Session, selectinload

from app.models import Asset, Company, Contract, ContractAsset, Location, Supplier, User, today_utc, utcnow
from app.connectors.reconcile import _TagAllocator
from app.register.routes.assets import _asset_to_form
from app.deps import get_db, user_dep
from app.security import require_csrf
from app.register.services import asset_filters, contract_filters
from app.register.services import assets as asset_service
from app.platform.services import audit
from app.platform.services import companies
from app.platform.services import permissions
from app.register.services import custom_fields
from app.register.services import register_conflicts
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
# Two-step asset import (dry run, then apply)
# ---------------------------------------------------------------------------

@router.get("/import/assets")
def import_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
) -> Response:
    """The CSV import form: upload for a dry run, then apply with the confirm checkbox."""
    return render(request, "import.html", nav="assets", columns=import_columns(db))


@router.post("/import/assets")
async def import_assets(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor", unlimited=True)),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """POST a file for the dry run, or the stored token with confirm to apply it.

    Stays async for the body: the form and, for an upload, the first MAX_UPLOAD_BYTES+1
    bytes are read on the loop; planning, applying and all database work then run in a
    worker thread (anyio.to_thread), never on the event loop.
    """
    form = await request.form()
    file = form.get("file")
    if isinstance(file, UploadFile) and file.filename:
        data = await file.read(csvio.MAX_UPLOAD_BYTES + 1)  # never pull more than the limit into memory
        return await anyio.to_thread.run_sync(functools.partial(_dry_run, request, db, user, data))
    token = str(form.get("token") or "").strip()
    if token and form.get("confirm"):
        return await anyio.to_thread.run_sync(functools.partial(_apply, request, db, user, token))
    return render(
        request,
        "import.html",
        nav="assets",
        columns=import_columns(db),
        error="Choose a CSV file to import.",
    )


def _lookup(db: Session, key: str, query: Query, field: str) -> dict[str, int]:
    """Lower-cased value to id map for import matching, cached on the session for the request."""
    cache = db.info.setdefault("import_lookups", {})
    if key not in cache:
        cache[key] = {str(getattr(row, field)).lower(): row.id for row in query.all()}
    return cache[key]


def _changes_person(users: dict[str, int], email: str, current: int | None) -> bool:
    """Whether a person cell says anything but the stored person (a blank cell clears, an unknown address is a change)."""
    if not email:
        return current is not None
    return users.get(email.lower()) is None or users[email.lower()] != current


def _plan_row(db: Session, settings: Settings, row_number: int, row: dict[str, str], *, targets=None,
              user: User | None = None) -> tuple[dict, str, list[str]]:
    """Build the form values for one import row.

    Returns (form, mode, errors) where mode is 'update' when asset_tag matches an
    existing asset and 'create' when it is blank. Emails and location/supplier names
    are mapped to ids; unknown values are row errors. source and last_seen are ignored.
    """
    errors: list[str] = []
    tag = (row.get("asset_tag") or "").strip()
    existing = None
    if tag:
        existing = (targets.get(tag) if targets is not None else
                    db.query(Asset).filter(Asset.asset_tag == tag).first())
        if existing is None:
            return {}, "update", [f"Row {row_number}: Unknown asset tag '{tag}'."]
    mode = "update" if existing else "create"
    form_values = _asset_to_form(existing, db) if existing else {"currency": "GBP", "lifecycle_stage": "in_use"}

    # Without People access the person columns may only repeat what is stored, as the asset form keeps them (after
    # 3.19.1). Refused before anything about the address is looked up or said.
    may_people = user is None or permissions.can(db, user, "people")
    users = _lookup(db, "user_email", db.query(User).order_by(User.id), "email")
    locations = _lookup(db, "location_name", db.query(Location).order_by(Location.id), "name")
    suppliers = _lookup(db, "supplier_name", db.query(Supplier).order_by(Supplier.id), "name")

    for key, value in row.items():
        value = (value or "").strip()
        if key in ("asset_tag", "source", "last_seen"):
            continue  # the tag is handled above; source and last_seen are never imported
        if key == "company":
            # #273: matched by name; a blank cell leaves the company as it is (a new asset gets the importer's own).
            if value:
                company_id = _lookup(db, "company_name", db.query(Company).order_by(Company.id), "name_key").get(
                    value.lower())
                if company_id is None:
                    errors.append(f"Row {row_number}: Company '{value}' is not a known company.")
                elif user is not None and company_id != user.company_id and not companies.may_switch(user):
                    errors.append(f"Row {row_number}: Only an Owner can choose another company.")  # #851
                else:
                    form_values["company_id"] = str(company_id)
            continue
        if key in ("owner_email", "custodian_email"):
            field = "owner_id" if key == "owner_email" else "custodian_id"
            label = "Owner email" if key == "owner_email" else "Custodian email"
            if not may_people and _changes_person(users, value, getattr(existing, field, None)):
                errors.append(f"Row {row_number}: {label}: {asset_service.PEOPLE_REFUSED}")
            elif not value:
                form_values[field] = ""
            else:
                user_id = users.get(value.lower())
                current = getattr(existing, field, None) if existing else None
                if user_id is None:
                    errors.append(f"Row {row_number}: {label} '{value}' is not a known user.")
                else:
                    matched_user = db.get(User, user_id) if user_id != current else None
                    if (user is not None and matched_user is not None
                            and not companies.person_in_reach(db, user, matched_user)):  # #851
                        errors.append(f"Row {row_number}: {label} '{value}' is not a known user.")
                    elif user_id != current and (matched_user is None or not matched_user.is_active):
                        # Same rule as discovered-asset triage. An unchanged row naming a former
                        # owner still imports, so an export can always be re-imported.
                        errors.append(f"Row {row_number}: {label} '{value}' belongs to a deactivated user.")
                    else:
                        form_values[field] = str(user_id)
        elif key in ("location", "supplier"):
            field = "location_id" if key == "location" else "supplier_id"
            names = locations if key == "location" else suppliers
            if not value:
                form_values[field] = ""
            else:
                entity_id = names.get(value.lower())
                if entity_id is None:
                    errors.append(f"Row {row_number}: {key.capitalize()} '{value}' is not a known {key}.")
                else:
                    form_values[field] = str(entity_id)
        elif key.startswith(custom_fields.CSV_PREFIX):
            # Custom field (1.5.0): people are given by email address, a tick box cell of
            # yes/true/1/on means ticked (app/register/services/custom_fields.py applies that reading),
            # and a blank cell clears the value. apply_asset_form validates and stores it.
            field_def = custom_fields.get(db, key[len(custom_fields.CSV_PREFIX):])
            if field_def is None:
                continue  # parse_upload only ever hands back columns of defined fields
            current = custom_fields.values_of(existing).get(field_def.key) if existing else None
            if field_def.type == "person" and not may_people and _changes_person(users, value, current):
                errors.append(f"Row {row_number}: {field_def.label}: {asset_service.PEOPLE_REFUSED}")
                continue
            converted, message = custom_fields.from_csv_value(db, field_def, value)
            if message:
                errors.append(f"Row {row_number}: {message}")
            elif (field_def.type == "person" and converted and user is not None and int(converted) != current
                    and not companies.person_in_reach(db, user, db.get(User, int(converted)))):  # #851, as for owner
                errors.append(f"Row {row_number}: {field_def.label}: '{value}' is not a known user.")
            else:
                form_values[field_def.form_key] = converted
        else:
            form_values[key] = value
    return form_values, mode, errors


def _plan_rows(db: Session, settings: Settings, rows: list[dict[str, str]],
               user: User) -> tuple[list[tuple], list[str]]:
    """Plan every row without committing: each plan is (row, mode, form, target, before). Only assets of the
    person's own company are matched by tag, and a new one joins it (#851).

    New rows are planned on throwaway Asset objects; existing rows are planned on the
    real asset (the caller must roll back afterwards so nothing is saved).
    """
    plans: list[tuple] = []
    errors: list[str] = []
    first_row_for_tag: dict[str, int] = {}
    wanted = sorted({tag for row in rows if (tag := (row.get("asset_tag") or "").strip())})
    targets = {}
    for start in range(0, len(wanted), 500):
        batch = db.query(Asset).filter(Asset.asset_tag.in_(wanted[start:start + 500]),
                                       Asset.company_id == user.company_id).order_by(Asset.asset_tag)
        targets.update((a.asset_tag, a) for a in batch.with_for_update())
    for row_number, row in enumerate(rows, start=2):
        tag = (row.get("asset_tag") or "").strip()
        if tag:
            if tag in first_row_for_tag:
                errors.append(f"Row {row_number}: asset tag '{tag}' already appears on row {first_row_for_tag[tag]}.")
                continue
            first_row_for_tag[tag] = row_number
        form_values, mode, row_errors = _plan_row(db, settings, row_number, row, targets=targets, user=user)
        if row_errors:
            errors.extend(row_errors)
            continue
        if mode == "update":
            target = targets[tag]
            assert target is not None
            before = asset_service.asset_snapshot(target)
        else:
            target = Asset(company_id=user.company_id)
            before = None
        protected = asset_service.person_values(db, target)
        apply_errors = asset_service.apply_asset_form(target, form_values, db, settings)
        # The asset form's two rules on people (after 3.19.1): only People access changes an assignment (a change of
        # category can clear one), and owner, custodian and assigned user belong to the asset's company.
        if not permissions.can(db, user, "people") and asset_service.person_values(db, target) != protected:
            apply_errors.append(asset_service.PEOPLE_REFUSED)
        company_id = form_values.get("company_id")
        apply_errors.extend(register_conflicts.check_people(db, target,
                                                            db.get(Company, int(company_id)) if company_id else None))
        if apply_errors:
            errors.extend(f"Row {row_number}: {message}" for message in apply_errors)
            continue
        plans.append((row_number, mode, form_values, target, before))
    return plans, errors


def _summary(rows: list[dict], plans: list[tuple], errors: list[str]) -> dict:
    """Counts and the first 200 row errors for the dry run summary block."""
    return {
        "rows": len(rows),
        "to_create": sum(1 for plan in plans if plan[1] == "create"),
        "to_update": sum(1 for plan in plans if plan[1] == "update"),
        "error_rows": len(rows) - len(plans),
        "row_errors": errors[:200],
    }


def _dry_run(request: Request, db: Session, user: User, data: bytes) -> Response:
    """Parse and plan an upload without saving; show the counts and, when clean, the confirm form.

    Runs in a worker thread (see import_assets): `data` is the upload already read,
    capped at MAX_UPLOAD_BYTES+1 bytes by the caller.
    """
    columns = [key for key, _ in import_columns(db)]
    if len(data) > csvio.MAX_UPLOAD_BYTES:
        return render(
            request, "import.html", nav="assets", columns=import_columns(db), error="The file is larger than 5 MB."
        )
    try:
        rows = csvio.parse_upload(data, columns)
    except csvio.CsvImportError as exc:
        return render(request, "import.html", nav="assets", columns=import_columns(db), error=str(exc))

    plans, errors = _plan_rows(db, request.app.state.settings, rows, user)
    db.rollback()  # planning must never leave changes behind
    db.expire_all()

    token = csvio.store_pending(request.session, data) if not errors else None
    return render(
        request,
        "import.html",
        nav="assets",
        columns=import_columns(db),
        summary=_summary(rows, plans, errors),
        token=token,
    )


def _apply(request: Request, db: Session, user: User, token: str) -> Response:
    """Apply a claimed dry-run upload in one transaction, or re-render with the row errors.

    The pending file is claimed atomically first (csvio.claim_pending): two applies
    with the same token race on os.replace, so exactly one proceeds and the other
    finds the source gone and changes nothing.
    """
    columns = [key for key, _ in import_columns(db)]
    if not csvio.pending_owned(request.session, token):
        return render(
            request,
            "import.html",
            nav="assets",
            columns=import_columns(db),
            error="This import has expired or does not belong to you. Upload the file again.",
        )
    claimed = csvio.claim_pending(token)
    if claimed is None:
        return render(
            request,
            "import.html",
            nav="assets",
            columns=import_columns(db),
            error="This import has already been applied or has expired.",
        )
    try:
        data = claimed.read_bytes()
    except OSError:
        csvio.delete_claim(claimed)
        csvio.discard_pending(request.session, token)
        return render(
            request,
            "import.html",
            nav="assets",
            columns=import_columns(db),
            error="This import has already been applied or has expired.",
        )
    try:
        rows = csvio.parse_upload(data, columns)
    except csvio.CsvImportError as exc:
        csvio.restore_claim(claimed)
        return render(request, "import.html", nav="assets", columns=import_columns(db), error=str(exc))

    plans, errors = _plan_rows(db, request.app.state.settings, rows, user)
    if errors:
        db.rollback()  # nothing saved
        db.expire_all()
        # The page that follows shows the errors and no apply button, so the stored upload could
        # never be applied again; delete it rather than leave it behind (2.12.0 review fix).
        csvio.delete_claim(claimed)
        csvio.discard_pending(request.session, token)
        return render(
            request, "import.html", nav="assets", columns=import_columns(db), summary=_summary(rows, plans, errors)
        )

    created_tags: list[str] = []
    updated_tags: list[str] = []
    unchanged = 0
    # One rescan per category for the whole import (reconcile._TagAllocator): the
    # first allocation per prefix scans the table and takes the write lock, the rest
    # only bump the counter, like a connector sync.
    allocator = _TagAllocator(db)
    try:
        for _row, mode, _form_values, target, before in plans:
            company_id = int(_form_values["company_id"]) if _form_values.get("company_id") else None
            if mode == "create":
                if company_id is not None:
                    target.company_id = company_id
                target.asset_tag = allocator.allocate(target.category)
                target.source = "import"
                db.add(target)
                db.flush()
                created_tags.append(target.asset_tag)
                # Per-asset audit trail, as a hand-created asset has, on top of the
                # summary event below: the entity_id lets you find this asset's events.
                audit.record(
                    db,
                    user.email,
                    "create",
                    "asset",
                    target.id,
                    f"Created {target.asset_tag} (import)",
                    changes=audit.diff({}, asset_service.asset_snapshot(target)),
                )
            else:
                changes = audit.diff(before, asset_service.asset_snapshot(target))
                moved = company_id is not None and company_id != target.company_id
                if company_id is not None and company_id != target.company_id:
                    companies.move_asset(db, target, company_id, user.email)  # audits the move itself
                if not changes and moved:
                    updated_tags.append(target.asset_tag)
                    continue
                if not changes:
                    # A row identical to the asset is not an update (2.12.0 review fix): re-importing
                    # an export no longer writes an empty "update" for every asset.
                    unchanged += 1
                    continue
                audit.record(
                    db,
                    user.email,
                    "update",
                    "asset",
                    target.id,
                    f"Updated {target.asset_tag} (import)",
                    changes=changes,
                )
                updated_tags.append(target.asset_tag)

        audit.record(
            db,
            user.email,
            "import",
            "asset",
            None,
            f"Imported {len(created_tags)} new and {len(updated_tags)} updated assets",
            changes={"created": created_tags, "updated": updated_tags},
        )
        db.commit()
    except Exception:
        csvio.restore_claim(claimed)  # the import did not happen; let the user retry
        raise
    csvio.delete_claim(claimed)
    csvio.discard_pending(request.session, token)
    request.session["flash"] = (f"Import applied: {len(created_tags)} created, {len(updated_tags)} updated"
                                + (f", {unchanged} unchanged." if unchanged else "."))
    return RedirectResponse("/assets", status_code=303)
