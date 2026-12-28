"""Software requests: validation, review outcomes and consistency rules (1.1).

Requests are run and decided in the organisation's service desk (any service desk: #432, 3.12.0, made the wording
vendor neutral; the stored fields keep their fs_ names). Once a request is approved or denied, an editor records it
here with the review outcomes. The rules below stop the register holding an approval that the reviews do not
support.
"""

from __future__ import annotations

import re
from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import constants
from app.platform.services import companies
from app.platform.services.form_errors import FieldError, mark
from app.ids import parse_id
from app.models import Asset, SoftwareRequest, SoftwareReview, Supplier, User
from app.platform.services.money import parse_money
from app.register.services.suppliers import EMAIL_RE

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TICKET_RE = re.compile(r"^[A-Za-z]{1,6}-?\d{1,10}$")
_HTTPS_RE = re.compile(r"^https://[^\s/$.?#][^\s]*$", re.IGNORECASE)

TEXT_LIMITS = {
    "version_required": 100, "application_owner": 200, "contract_term": 100,
    "data_types_processed": 300, "data_storage": 200, "data_location": 200,
    "data_retention": 300, "grc_reference": 120, "decided_by": 200,
    "description": 5000, "purpose": 5000, "deployment": 5000, "conditions": 5000,
}
YES_NO_FIELDS = ("company_is_supplier", "contains_personal_data", "retained_for_contract", "ai_used", "dpia_required")
REVIEW_TEXT_LIMITS = {"reviewer": 200, "reference": 200, "notes": 5000}
SNAPSHOT_FIELDS = (
    "fs_ticket", "fs_url", "application_name", "application_type", "version_required", "description", "purpose",
    "requester_email", "application_owner", "owner_id", "deployment", "cost", "currency", "needed_by",
    "contract_term", "supplier_id", *YES_NO_FIELDS, "data_types_processed", "data_types_collected",
    "data_storage", "data_location", "data_retention", "grc_reference",
    "decision", "decision_date", "decided_by", "conditions", "asset_id",
)
APPROVING_OUTCOMES = ("approved", "approved_conditions")


def review_field(stage: str, part: str) -> str:
    """Form field name for one part of one review stage, e.g. review_secops_outcome."""
    return f"review_{stage}_{part}"


def _date(raw: str, label: str, errors: list[str]) -> date | None:
    if raw == "":
        return None
    if _DATE_RE.match(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    errors.append(f"{label} must be a date in YYYY-MM-DD format, or blank.")
    return None


def _fk(raw: str, model, label: str, db: Session, errors: list[str]) -> int | None:
    if raw == "":
        return None
    if parse_id(raw) is not None and db.get(model, parse_id(raw)) is not None:
        return int(raw)
    errors.append(f"{label} must be an existing {label.lower()}, or blank.")
    return None


def validate_request_form(
    form: dict, db: Session, existing: SoftwareRequest | None, actor: User | None = None
) -> tuple[dict, dict[str, dict], list[str]]:
    """Returns (request values, {stage: review values}, errors). An owner ``actor`` newly chooses must be in their
    company (#851), and is refused in the words used for someone who does not exist."""
    errors: list[str] = []
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731
    values: dict = {}

    name = get("application_name")
    if not name:
        errors.append(FieldError("Application name is required.", "application_name"))
    elif len(name) > 300:
        errors.append(FieldError("Application name must be at most 300 characters.", "application_name"))
    values["application_name"] = name

    ticket = get("fs_ticket").lstrip("#").upper()
    if ticket:
        if not _TICKET_RE.match(ticket):
            errors.append(FieldError("Service desk ticket must look like SR-12345 or INC0012345.", "fs_ticket"))
        else:
            query = db.query(SoftwareRequest).filter(func.upper(SoftwareRequest.fs_ticket) == ticket)
            if existing is not None:
                query = query.filter(SoftwareRequest.id != existing.id)
            if query.first() is not None:
                errors.append(FieldError("That service desk ticket is already recorded.", "fs_ticket"))
    values["fs_ticket"] = ticket or None

    url = get("fs_url")
    if url and (len(url) > 500 or not _HTTPS_RE.match(url)):
        errors.append(FieldError("Service desk link must start with https:// (at most 500 characters).", "fs_url"))
    values["fs_url"] = url or None

    app_type = get("application_type")
    if app_type and app_type not in constants.APPLICATION_TYPES:
        errors.append(FieldError("Application type must be one of the listed options, or blank.", "application_type"))
    values["application_type"] = app_type or None

    email = get("requester_email").lower()
    if email and (len(email) > 254 or not EMAIL_RE.match(email)):
        errors.append(FieldError("Requester email must look like a valid email address.", "requester_email"))
    values["requester_email"] = email or None

    for field, limit in TEXT_LIMITS.items():
        raw = get(field)
        if len(raw) > limit:
            errors.append(FieldError(f"{field.replace('_', ' ').capitalize()} must be at most {limit} characters.", field))
        values[field] = raw or None

    for field in YES_NO_FIELDS:
        raw = get(field)
        if raw and raw not in constants.YES_NO_UNKNOWN:
            errors.append(FieldError(f"{field.replace('_', ' ').capitalize()} must be Yes, No or Unknown, or blank.", field))
        values[field] = raw or None

    # Exact money (2.14.0): app/platform/services/money.py refuses more than two decimal places, never rounds.
    values["cost"], cost_problem = parse_money(get("cost"), "Cost")
    if cost_problem:
        errors.append(FieldError(cost_problem, "cost"))
    currency = (get("currency") or "GBP").upper()
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        errors.append(FieldError("Currency must be exactly three letters, for example GBP.", "currency"))
    values["currency"] = currency

    start = len(errors)
    values["needed_by"] = _date(get("needed_by"), "Needed by", errors)
    mark(errors, start, "needed_by")
    start = len(errors)
    values["decision_date"] = _date(get("decision_date"), "Decision date", errors)
    mark(errors, start, "decision_date")

    collected: list[str] = []
    for part in get("data_types_collected").split(","):
        part = part.strip()
        if part and part not in collected:
            collected.append(part)
    if len(collected) > 30 or any(len(p) > 100 for p in collected):
        errors.append(FieldError("List at most 30 data types collected, each at most 100 characters.", "data_types_collected"))
    values["data_types_collected"] = collected or None

    for key, model, label in (("supplier_id", Supplier, "Supplier"), ("owner_id", User, "Owner"), ("asset_id", Asset, "Asset")):
        start = len(errors)
        values[key] = _fk(get(key), model, label, db, errors)
        if key == "owner_id" and actor is not None and values[key] not in (None, existing and existing.owner_id):
            company_id = db.query(User.company_id).filter(User.id == values[key]).scalar()
            if not companies.in_reach(db, actor, company_id):
                errors.append("Owner must be an existing owner, or blank.")
                values[key] = None
        mark(errors, start, key)

    decision = get("decision")
    if decision not in constants.REQUEST_DECISIONS:
        errors.append(FieldError("Decision must be one of the listed options.", "decision"))
    values["decision"] = decision

    reviews: dict[str, dict] = {}
    for stage, label in constants.REVIEW_STAGES.items():
        outcome = get(review_field(stage, "outcome")) or "not_recorded"
        if outcome not in constants.REVIEW_OUTCOMES:
            errors.append(FieldError(f"{label}: outcome must be one of the listed options.", review_field(stage, "outcome")))
            outcome = "not_recorded"
        start = len(errors)
        review = {"outcome": outcome, "review_date": _date(get(review_field(stage, "date")), f"{label}: date", errors)}
        mark(errors, start, review_field(stage, "date"))
        for part, limit in REVIEW_TEXT_LIMITS.items():
            raw = get(review_field(stage, part))
            if len(raw) > limit:
                errors.append(FieldError(f"{label}: {part} must be at most {limit} characters.", review_field(stage, part)))
            review[part] = raw or None
        reviews[stage] = review

    errors.extend(consistency_problems(values, reviews))
    return values, reviews, errors


def consistency_problems(values: dict, reviews: dict[str, dict]) -> list[str]:
    """Rules that keep a recorded decision in line with the recorded reviews."""
    problems: list[str] = []
    decision = values.get("decision")
    if decision in constants.REQUEST_DECISIONS and values.get("decision_date") is None:
        problems.append("Decision date is required.")
    if decision in constants.APPROVED_DECISIONS:
        if reviews.get("senior_it", {}).get("outcome") not in APPROVING_OUTCOMES:
            problems.append("An approved request needs the Senior IT management sign-off recorded as approved.")
        rejected = [constants.REVIEW_STAGES[s] for s, r in reviews.items() if r.get("outcome") == "rejected"]
        if rejected:
            problems.append("An approved request cannot have a rejected review: " + ", ".join(rejected) + ".")
    if decision == "approved_conditions" and not values.get("conditions"):
        problems.append("Approved with conditions needs the conditions written down.")
    if values.get("dpia_required") == "yes" and reviews.get("compliance_dpia", {}).get("outcome") == "not_required":
        problems.append("The DPIA review cannot be 'Not required' when a DPIA is required.")
    return problems


def apply_request(req: SoftwareRequest, values: dict, reviews: dict[str, dict]) -> None:
    """Copy validated values onto ``req`` and create or update its review rows (one per stage)."""
    for field, value in values.items():
        setattr(req, field, value)
    by_stage = {r.stage: r for r in req.reviews}
    for stage, data in reviews.items():
        row = by_stage.get(stage)
        if row is None:
            row = SoftwareReview(stage=stage)
            req.reviews.append(row)
        for field, value in data.items():
            setattr(row, field, value)


def request_snapshot(req: SoftwareRequest) -> dict:
    """Plain dict of the request and its reviews, for audit diffs."""
    snap = {field: getattr(req, field) for field in SNAPSHOT_FIELDS}
    for review in req.reviews:
        for part in ("outcome", "reviewer", "review_date", "reference", "notes"):
            snap[review_field(review.stage, part)] = getattr(review, part)
    return snap


def request_to_form(req: SoftwareRequest) -> dict[str, str]:
    """Form values for editing ``req``."""
    values: dict[str, str] = {}
    for field, value in request_snapshot(req).items():
        if isinstance(value, list):
            values[field] = ", ".join(value)
        elif isinstance(value, date):
            values[field] = value.isoformat()
        else:
            values[field] = "" if value is None else str(value)
    return values


def new_asset_category(req: SoftwareRequest) -> str:
    """Cloud / SaaS for web and API services, software for everything installed."""
    return "cloud_service" if req.application_type in ("web_saas", "api") else "software"


def asset_from_request(req: SoftwareRequest) -> Asset:
    """An unsaved asset pre-filled from an approved request. The caller allocates the tag, audits and links it."""
    if req.decision not in constants.APPROVED_DECISIONS:
        raise ValueError("Only approved requests create assets.")
    category = new_asset_category(req)
    details: dict[str, str] = {}
    if req.application_type:
        details["application_type"] = req.application_type
    if category == "software" and req.version_required:
        details["version"] = req.version_required[:500]
    if category == "cloud_service":
        if req.ai_used:
            details["ai_used"] = req.ai_used
        if req.data_location:
            details["hosting_region"] = req.data_location[:500]
    note = f"Created from software request {req.fs_ticket or '#' + str(req.id)}."
    return Asset(
        name=req.application_name[:300],
        category=category,
        subtype="SaaS" if category == "cloud_service" else "Application",
        description=req.description,
        owner_id=req.owner_id,
        supplier_id=req.supplier_id,
        lifecycle_stage="planned",
        contains_personal_data=req.contains_personal_data == "yes",
        purchase_cost=req.cost,
        currency=req.currency or "GBP",
        attributes={"details": details} if details else None,
        notes=note,
        source="manual",
    )
