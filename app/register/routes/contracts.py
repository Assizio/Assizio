"""Contract and renewal routes: list, detail, create, edit, delete, asset links."""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from math import ceil
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status as http_status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from starlette.responses import Response
from sqlalchemy.orm import Session, joinedload, selectinload

from app import constants
from app.platform.services.form_errors import FieldError
from app.ids import parse_id
from app.models import Asset, Contract, ContractAsset, Supplier, User
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.platform.services import audit, companies, modules, money
from app.register.services import link_picker, contract_filters, filter_builder, filter_values, register_lists
from app.register.services import contracts as contract_rules
from app.register.services import register_conflicts
from app.reporting.services import reports
from app.collaboration.services import selection
from app.register.services.search_scope import scope_for
from app.register.services import verdict as verdict_service
from app.platform.services.money import parse_money
from app.register.services.assets import form_bool
from app.templating import countdown_badge, fmt_date, render
from app.collaboration.routes import discussion
from app.models import today_utc

router = APIRouter()

PER_PAGE = 50

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# (value, label) for the "due" list filter.
DUE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("overdue", "Overdue"),
    ("30", "Due in 30 days"),
    ("60", "Due in 60 days"),
    ("90", "Due in 90 days"),
)

# Editable columns captured by contract_snapshot for audit diffs.
_SNAPSHOT_FIELDS = (
    "name", "kind", "reference", "supplier_id", "owner_id",
    "start_date", "end_date", "notice_days", "auto_renew",
    "annual_cost", "currency", "quantity", "status", "notes",
)


def contract_snapshot(contract: Contract) -> dict:
    """Plain dict of the contract's editable fields, for audit diffs."""
    return {field: getattr(contract, field) for field in _SNAPSHOT_FIELDS}


def _parse_date(raw: str) -> date | None:
    """Strict YYYY-MM-DD parse; None when the value is not a valid date."""
    if not _DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def apply_contract_form(contract: Contract, form: dict, db: Session) -> list[str]:
    """Validate a contract form and set every field that parses onto ``contract``.

    Returns a list of human-readable error messages (empty when the form is
    valid). The caller must not commit when the returned list is non-empty:
    roll back, or drop a freshly created contract, and re-render the form with
    the errors and the submitted values. Unknown form keys are ignored.
    """
    errors: list[str] = []

    name = str(form.get("name") or "").strip()
    if not name:
        errors.append(FieldError("Name is required.", "name"))
    elif len(name) > 300:
        errors.append(FieldError("Name must be at most 300 characters.", "name"))
    else:
        contract.name = name

    kind = str(form.get("kind") or "").strip()
    if not kind:
        errors.append(FieldError("Kind is required.", "kind"))
    elif kind not in constants.CONTRACT_KINDS:
        errors.append(FieldError("Kind must be one of the known kinds.", "kind"))
    else:
        contract.kind = kind

    reference = str(form.get("reference") or "").strip()
    if len(reference) > 120:
        errors.append(FieldError("Reference must be at most 120 characters.", "reference"))
    else:
        contract.reference = reference or None

    status = str(form.get("status") or "").strip()
    if not status:
        errors.append(FieldError("Status is required.", "status"))
    elif status not in constants.RENEWAL_STATUSES:
        errors.append(FieldError("Status must be one of the known renewal statuses.", "status"))
    else:
        contract.status = status

    supplier_raw = str(form.get("supplier_id") or "").strip()
    if supplier_raw == "":
        contract.supplier_id = None
    elif not (supplier_raw.isascii() and supplier_raw.isdigit()) or parse_id(supplier_raw) is None or db.get(Supplier, parse_id(supplier_raw)) is None:
        errors.append(FieldError("Supplier must be an existing supplier.", "supplier_id"))
    else:
        contract.supplier_id = int(supplier_raw)

    owner_raw = str(form.get("owner_id") or "").strip()
    if owner_raw == "":
        contract.owner_id = None
    elif (not (owner_raw.isascii() and owner_raw.isdigit()) or parse_id(owner_raw) is None
          or not db.query(User.id).filter_by(id=parse_id(owner_raw), company_id=contract.company_id).first()):
        errors.append(FieldError("Owner must be an existing user.", "owner_id"))
    else:
        contract.owner_id = int(owner_raw)

    start_raw = str(form.get("start_date") or "").strip()
    end_raw = str(form.get("end_date") or "").strip()
    start = _parse_date(start_raw) if start_raw else None
    end = _parse_date(end_raw) if end_raw else None
    if start_raw and start is None:
        errors.append(FieldError("Start date must be a date in YYYY-MM-DD format, or blank.", "start_date"))
    else:
        contract.start_date = start
    if end_raw and end is None:
        errors.append(FieldError("End date must be a date in YYYY-MM-DD format, or blank.", "end_date"))
    else:
        contract.end_date = end
    if start is not None and end is not None and end < start:
        errors.append(FieldError("End date must be on or after the start date.", "end_date"))

    notice_raw = str(form.get("notice_days") or "").strip()
    if notice_raw == "":
        contract.notice_days = None
    else:
        try:
            notice = int(notice_raw)
        except ValueError:
            errors.append(FieldError("Notice days must be a whole number, or blank.", "notice_days"))
        else:
            if notice < 0:
                errors.append(FieldError("Notice days must be zero or more.", "notice_days"))
            elif notice > 3650:
                # More than a decade of notice overflows date arithmetic (see renewal_notice_date).
                errors.append(FieldError("Notice period must be between 0 and 3650 days.", "notice_days"))
            else:
                contract.notice_days = notice

    contract.auto_renew = form_bool(form.get("auto_renew"))

    cost, cost_problem = parse_money(form.get("annual_cost"), "Annual cost")  # exact money (2.14.0)
    if cost_problem:
        errors.append(FieldError(cost_problem, "annual_cost"))
    else:
        contract.annual_cost = cost

    # Currency is case-insensitive input; 'gbp' is stored as 'GBP' (same rule as assets).
    currency = str(form.get("currency") or "").strip().upper() or "GBP"
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        errors.append(FieldError("Currency must be exactly three letters, for example GBP.", "currency"))
    else:
        contract.currency = currency

    quantity_raw = str(form.get("quantity") or "").strip()
    if quantity_raw == "":
        contract.quantity = None
    else:
        try:
            quantity = int(quantity_raw)
        except ValueError:
            errors.append(FieldError("Quantity must be a whole number, or blank.", "quantity"))
        else:
            if quantity < 0:
                errors.append(FieldError("Quantity must be zero or more.", "quantity"))
            elif quantity > 1_000_000:
                errors.append(FieldError("Quantity must be at most 1,000,000.", "quantity"))
            else:
                contract.quantity = quantity

    notes = str(form.get("notes") or "").strip() or None
    if notes is not None and len(notes) > 20_000:
        # The notes column is Text; 20,000 characters is the app-level limit.
        errors.append(FieldError("Notes must be at most 20,000 characters.", "notes"))
    else:
        contract.notes = notes

    return errors


# (key, label, low offset in days, high offset in days) relative to today.
_RENEWAL_BANDS: tuple[tuple[str, str, int, int], ...] = (
    ("overdue", "Overdue", -99999, -1),
    ("next_30", "Next 30 days", 0, 30),
    ("days_31_90", "31-90 days", 31, 90),
    ("days_91_365", "91-365 days", 91, 365),
)


def group_renewals(contracts: list[Contract], today: date) -> list[dict]:
    """Group open contracts ending within 365 days into bands, each with an annual cost subtotal.

    Closed renewal statuses and contracts without an end date are excluded.
    """
    groups: list[dict] = []
    for key, label, low_days, high_days in _RENEWAL_BANDS:
        low = today + timedelta(days=low_days)
        high = today + timedelta(days=high_days)
        items = [
            contract
            for contract in contracts
            if contract.status in constants.OPEN_RENEWAL_STATUSES
            and contract.end_date is not None
            and low <= contract.end_date <= high
        ]
        # Costs are never added across currencies: one subtotal per currency, sorted by code.
        per_currency: dict[str, Decimal] = {}
        for contract in items:
            if contract.annual_cost is not None:
                code = (contract.currency or "GBP").upper()
                # Decimal(str(...)): a contract built in memory may still hold the float it was given.
                per_currency[code] = per_currency.get(code, money.zero()) + Decimal(str(contract.annual_cost))
        groups.append(
            {
                "key": key,
                "label": label,
                "contracts": items,
                "subtotals": sorted(per_currency.items()),
                "subtotal": per_currency.get("GBP", money.zero()),  # GBP only, kept for callers that want one figure
            }
        )
    return groups


def _get_contract_or_404(db: Session, user: User, contract_id: int, eager: bool = False) -> Contract:
    """A contract by id, or 404; eager=True loads the relationships the detail page shows."""
    query = db.query(Contract).filter(Contract.company_id == user.company_id)
    if eager:
        # Supplier, owner and every linked asset render on the page: load them in
        # fixed queries instead of one lazy load per relationship.
        query = query.options(
            selectinload(Contract.supplier),
            selectinload(Contract.owner),
            selectinload(Contract.asset_links).selectinload(ContractAsset.asset),
        )
    contract = query.filter(Contract.id == contract_id).first()
    if contract is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Contract not found")
    return contract




def _all_users(db: Session, user: User) -> list[User]:
    return db.query(User).filter(User.is_active.is_(True), User.company_id == user.company_id).order_by(User.display_name).all()


def _form_context(db: Session, user: User, values: dict[str, str], errors: list[str], contract: Contract | None = None) -> dict:
    synced = contract is not None and contract.is_synced
    revision = ""
    if contract is not None:  # the revision the form was opened at; a re-rendered form keeps the one it posted
        revision = values.get("revision") or register_conflicts.contract_etag(contract_snapshot(contract)).strip('"')
    return {
        "revision": revision,
        "values": values,
        "errors": errors,
        "users": _all_users(db, user),
        "suppliers": db.query(Supplier).order_by(Supplier.name).all(),
        # 3.10.0 (#520 Slice 1B): a synced contract's source fields are shown read-only.
        "synced": synced,
        "source_label": contract_rules.source_label(contract) if synced else "",
        "external_url": contract.safe_external_url if synced else None,
    }


def _contract_sync_on(db: Session) -> bool:
    from app.platform import extensions

    fn = extensions.load().capability("connectors.contract_sync_on")
    return bool(fn(db)) if callable(fn) else False


def _forbidden(exc: contract_rules.ReadOnlySyncedRecordError) -> HTTPException:
    return HTTPException(http_status.HTTP_403_FORBIDDEN, str(exc))


def _contract_to_form(contract: Contract) -> dict[str, str]:
    """A contract as the flat string form values used by contract_form.html."""
    def s(value: object) -> str:
        return "" if value is None else str(value)

    def d(value: date | None) -> str:
        return "" if value is None else value.isoformat()

    return {
        "name": contract.name or "",
        "kind": contract.kind or "",
        "reference": s(contract.reference),
        "supplier_id": s(contract.supplier_id),
        "owner_id": s(contract.owner_id),
        "start_date": d(contract.start_date),
        "end_date": d(contract.end_date),
        "notice_days": s(contract.notice_days),
        "auto_renew": "on" if contract.auto_renew else "",
        "annual_cost": s(contract.annual_cost),
        "currency": contract.currency or "GBP",
        "quantity": s(contract.quantity),
        "status": contract.status or "",
        "notes": s(contract.notes),
    }


# ---------------------------------------------------------------------------
# Contract list
# ---------------------------------------------------------------------------

@router.get("/contracts/filter-values/{key}")
def contract_options(key: str, q: str = "", db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    query = register_lists.choices_query(db, scope_for(user), key)
    return [{"value": v, "label": label} for v, label in register_lists.choices(query, q)]


@router.get("/contracts")
def contract_list(
    request: Request,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    redirect = selection.select_redirect(request, "/contracts")  # X3: the bulk bar's GET selection buttons
    if redirect is not None:
        return redirect
    today = today_utc()
    # 2.39.0: one parser for the list and the API (services/contract_filters); parameters of a field this person
    # may not filter on are dropped first. "due" still means a renewal needing action (open statuses only).
    scope = scope_for(user)
    redirect = register_lists.redirect(db, user, "contracts", request)
    if redirect:
        return redirect
    try:
        scoped = filter_values.permitted("contracts", request.query_params, scope, strict=True)
        flt = contract_filters.parse(db, scoped, strict=True)
    except ValueError as exc:
        raise HTTPException(400, f"View paused. {exc}") from None
    keep = register_lists.extra(request.query_params)
    # Both relationships are scalar. Outer joins keep contracts without a supplier or owner.
    query = contract_filters.apply(
        db.query(Contract).options(joinedload(Contract.supplier), joinedload(Contract.owner)), flt, today)

    query = register_lists.apply(db, scope, "contracts", request.query_params, query)
    query = query.order_by(Contract.end_date.asc().nulls_last(), Contract.name.asc(), Contract.id.asc())

    total = query.count()
    try:
        page_number = max(1, int(page))
    except (TypeError, ValueError):
        page_number = 1
    pages = max(1, ceil(total / PER_PAGE))
    page_number = min(page_number, pages)
    items = query.offset((page_number - 1) * PER_PAGE).limit(PER_PAGE).all()

    params: dict[str, Any] = {
        "q": flt.q,
        "kind": (flt.selected("kind") or ("",))[0],
        "status": (flt.selected("status") or ("",))[0],
        "owner": (flt.selected("owner") or ("",))[0],
        "due": (flt.selected("due") or ("",))[0],
    }

    def pager_url(target: int) -> str:
        """Every chosen filter and the page (2.39.0: from the parsed filter, so none is lost)."""
        return "/contracts?" + urlencode(flt.query_pairs() + keep + [("page", str(target))])

    builder = filter_builder.build(db, "contracts", "/contracts", flt.query_pairs(), request.query_params, scope, keep=keep,
                                   context={"due_options": DUE_OPTIONS})
    return render(
        request,
        "contracts_list.html",
        nav="contracts",
        contracts=items,
        total=total,
        page=page_number,
        pages=pages,
        prev_url=pager_url(page_number - 1) if page_number > 1 else None,
        next_url=pager_url(page_number + 1) if page_number < pages else None,
        **params,
        builder=builder,
        controls=register_lists.controls(db, user, "contracts", "/contracts", request.query_params, total),
        clear_href=builder.clear_href,
        filtered=builder.filtered,
        bulk_select=selection.list_state(db, user, "contract", request, total, "/contracts"),  # X3
        # 3.10.0 (#520 Slice 1B): synced contracts carry their source; while a connector runs contracts, say so.
        source_labels=contract_rules.SOURCE_LABELS,
        managed_by=modules.states(db)["manual_contracts"].managed_by,
        contract_sync_on=_contract_sync_on(db),
    )


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

@router.get("/contracts/new")
def new_contract_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _module: None = Depends(modules.require("manual_contracts")),
) -> Response:
    return render(
        request,
        "contract_form.html",
        nav="contracts",
        title="New contract",
        form_action="/contracts/new",
        back_url="/contracts",
        submit_label="Create contract",
        **_form_context(db, user, {}, []),
    )


@router.post("/contracts/new")
def create_contract(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
    _module: None = Depends(modules.require("manual_contracts")),
) -> Response:
    contract = Contract(company_id=user.company_id)
    errors = apply_contract_form(contract, form, db)
    if errors:
        db.rollback()
        return render(
            request,
            "contract_form.html",
            nav="contracts",
            title="New contract",
            form_action="/contracts/new",
            back_url="/contracts",
            submit_label="Create contract",
            **_form_context(db, user, form, errors),
        )
    db.add(contract)
    db.flush()
    audit.record(
        db,
        user.email,
        "create",
        "contract",
        contract.id,
        f"Created contract {contract.name}",
        changes=audit.diff({}, contract_snapshot(contract)),
    )
    db.commit()
    request.session["flash"] = f"Contract {contract.name} created."
    return RedirectResponse(f"/contracts/{contract.id}", status_code=303)


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------

def _term(contract: Contract, notice_date, today) -> dict | None:
    """How much of the term has gone, for the bar under the notice message; None unless start and end are both set.

    `step` is the share in fives (the page draws the bar with a class, not a style); `late` is set once the notice
    date or the end has passed."""
    start, end = contract.start_date, contract.end_date
    if start is None or end is None or end <= start:
        return None
    share = (today - start).days / (end - start).days
    pct = max(0, min(100, round(share * 100)))
    late = today > end or (notice_date is not None and today > notice_date)
    return {"pct": pct, "step": 5 * round(pct / 5), "late": late}


def _detail_context(db: Session, user: User, contract: Contract, error: str | None = None) -> dict:
    can_read = scope_for(user).allows("asset")
    links = sorted((link for link in contract.asset_links if can_read and link.asset is not None
                    and link.asset.company_id == user.company_id),
                   key=lambda link: (link.asset.asset_tag, link.asset.id))
    notice_date = reports.renewal_notice_date(contract)
    today = today_utc()
    return {
        # Record header (2.26.0): plain sentences about the end and notice dates.
        "verdict": verdict_service.contract_verdict(contract, notice_date, today, fmt_date),
        "term": _term(contract, notice_date, today),
        "contract": contract,
        "error": error,
        "links": links,
        "notice_date": notice_date,
        "notice_badge": countdown_badge(notice_date, kind="notice"),
        "end_badge": countdown_badge(contract.end_date, kind="expiry"),
        "source_label": contract_rules.source_label(contract),
        "sync_statuses": contract_rules.SYNC_STATUSES,
    }


@router.get("/contracts/{contract_id}")
def contract_detail(
    request: Request,
    contract_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id, eager=True)
    return render(request, "contract_detail.html", nav="contracts", **_detail_context(db, user, contract),
                  **link_picker.assets_for(db, user, request.query_params, contract=contract),
                  **discussion.thread_context(db, request, user, "contract", contract.id))


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------

@router.get("/contracts/{contract_id}/edit")
def edit_contract_page(
    request: Request,
    contract_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id)
    return render(
        request,
        "contract_form.html",
        nav="contracts",
        title=f"Edit {contract.name}",
        form_action=f"/contracts/{contract.id}/edit",
        back_url=f"/contracts/{contract.id}",
        submit_label="Save changes",
        **_form_context(db, user, _contract_to_form(contract), [], contract),
    )


@router.post("/contracts/{contract_id}/edit")
def update_contract(
    request: Request,
    contract_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id)
    db.refresh(contract, with_for_update=True)  # held until commit, so the revision checked is the one replaced
    old = contract_snapshot(contract)
    # As the asset form: a save from a form opened before the contract changed is refused, and nothing is written.
    if form.get("revision") != register_conflicts.contract_etag(old).strip('"'):
        differences = [(name.replace("_", " ").capitalize(), value, form[name])
                       for name, value in _contract_to_form(contract).items() if name in form and form[name] != value]
        return render(request, "asset_conflict.html", status_code=409, nav="contracts", differences=differences,
                      record_name=contract.name, edit_url=f"/contracts/{contract.id}/edit",
                      changed="The contract", check="Check the contract before trying again.")
    guarded = contract_rules.snapshot(contract)
    synced = contract.is_synced
    sent_source: set[str] = set()
    if synced:
        # 3.10.0 (#520 Slice 1B): the page sends only the governance fields of a synced contract (the source fields
        # are shown disabled), so a field left out keeps its value. A source field sent with another value is refused.
        current = _contract_to_form(contract)
        sent_source = {key for key in contract_rules.SOURCE_FIELDS
                       if key in form and str(form[key] or "").strip() != current.get(key, "")}
        form = {**current, **form}
    errors = apply_contract_form(contract, form, db)
    if synced:
        # What the source tool sent is not the editor's to fix (an end before the start, say): only the governance
        # fields are checked here; a source field the request tried to change is refused below.
        refused = tuple(sorted({getattr(e, "field", None) for e in errors} & sent_source))
        errors = [e for e in errors if getattr(e, "field", None) not in contract_rules.SOURCE_FIELDS]
        if refused:
            db.rollback()
            raise _forbidden(contract_rules.ReadOnlySyncedRecordError(contract, refused))
    if not errors:
        try:
            contract_rules.ensure_source_unchanged(contract, guarded)
        except contract_rules.ReadOnlySyncedRecordError as exc:
            db.rollback()
            raise _forbidden(exc) from None
    if errors:
        db.rollback()
        return render(
            request,
            "contract_form.html",
            nav="contracts",
            title=f"Edit {contract.name}",
            form_action=f"/contracts/{contract.id}/edit",
            back_url=f"/contracts/{contract.id}",
            submit_label="Save changes",
            **_form_context(db, user, form, errors, contract),
        )
    changes = audit.diff(old, contract_snapshot(contract))
    if changes:  # a re-post of unchanged values must not pollute the audit trail (as update_request)
        audit.record(
            db, user.email, "update", "contract", contract.id, f"Updated contract {contract.name}", changes=changes
        )
    db.commit()
    request.session["flash"] = f"Contract {contract.name} updated."
    return RedirectResponse(f"/contracts/{contract.id}", status_code=303)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

@router.post("/contracts/{contract_id}/delete")
def delete_contract(
    request: Request,
    contract_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id)
    try:
        contract_rules.ensure_deletable(contract)  # a synced contract is marked stale by its sync, never deleted
    except contract_rules.ReadOnlySyncedRecordError as exc:
        raise _forbidden(exc) from None
    audit.record(
        db,
        user.email,
        "delete",
        "contract",
        contract.id,
        f"Deleted contract {contract.name}",
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff({**contract_snapshot(contract), "company_id": contract.company_id}, {}),
    )
    db.delete(contract)
    db.commit()
    request.session["flash"] = f"Contract {contract.name} deleted."
    return RedirectResponse("/contracts", status_code=303)


# ---------------------------------------------------------------------------
# Linked assets
# ---------------------------------------------------------------------------

@router.post("/contracts/{contract_id}/assets")
def add_contract_asset(
    request: Request,
    contract_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id)
    asset_raw = str(form.get("asset_id") or "").strip()

    errors: list[str] = []
    asset: Asset | None = None
    if not (asset_raw.isascii() and asset_raw.isdigit()):
        errors.append("Choose an asset to link.")
    else:
        asset = db.get(Asset, parse_id(asset_raw)) if parse_id(asset_raw) else None
        if (asset is None or asset.merged_into_asset_id is not None or not scope_for(user).allows("asset")
                or contract.company_id != user.company_id
                or (asset.company_id != user.company_id and not companies.may_switch(user))):  # #851
            errors.append("Choose an asset to link.")
        elif asset.company_id != contract.company_id:
            errors.append("That asset belongs to another company.")
        else:
            already = (
                db.query(ContractAsset)
                .filter(ContractAsset.contract_id == contract.id, ContractAsset.asset_id == asset.id)
                .first()
            )
            if already is not None:
                errors.append("That asset is already linked to this contract.")

    if errors:
        return render(
            request,
            "contract_detail.html",
            nav="contracts",
            **_detail_context(db, user, contract, error="; ".join(errors)),
            **link_picker.assets_for(db, user, request.query_params, contract=contract),
            **discussion.thread_context(db, request, user, "contract", contract.id),
        )

    assert asset is not None
    link = ContractAsset(contract_id=contract.id, asset_id=asset.id)
    db.add(link)
    try:
        db.flush()
    except IntegrityError:  # linked twice at once (a double click): the first link stands
        db.rollback()
        request.session["flash"] = "That asset is already linked to this contract."
        return RedirectResponse(f"/contracts/{contract_id}", status_code=http_status.HTTP_303_SEE_OTHER)
    audit.record(
        db,
        user.email,
        "link_add",
        "contract",
        contract.id,
        f"Linked {asset.asset_tag} to {contract.name}",
    )
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} linked to {contract.name}."
    return RedirectResponse(f"/contracts/{contract.id}", status_code=303)


@router.post("/contracts/{contract_id}/assets/{link_id}/delete")
def remove_contract_asset(
    request: Request,
    contract_id: int,
    link_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    contract = _get_contract_or_404(db, user, contract_id)
    link = db.get(ContractAsset, link_id)
    if (link is None or link.contract_id != contract.id or not scope_for(user).allows("asset")
            or link.asset is None or link.asset.company_id != user.company_id):
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Link not found")
    asset = link.asset
    audit.record(
        db,
        user.email,
        "link_delete",
        "contract",
        contract.id,
        f"Removed {asset.asset_tag} from {contract.name}",
    )
    db.delete(link)
    db.commit()
    request.session["flash"] = f"{asset.asset_tag} removed from {contract.name}."
    return RedirectResponse(f"/contracts/{contract.id}", status_code=303)


# ---------------------------------------------------------------------------
# Renewals page
# ---------------------------------------------------------------------------

@router.get("/renewals")
def renewals_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    from app.reporting.services import register_views

    return register_views.renewals(request, db, user)
