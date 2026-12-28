"""Supplier validation and snapshots, shared by the supplier pages and the inline "add supplier" dialog."""

from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import constants
from app.platform.services.form_errors import FieldError, mark
from app.models import Supplier
from app.register.services import vendor_catalogue

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.IGNORECASE)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SNAPSHOT_FIELDS = (
    "name", "website", "contact_name", "contact_email", "notes",
    "privacy_url", "trust_url", "country", "company_number", "criticality",
    "processes_personal_data", "dpa_in_place", "certifications",
    "review_outcome", "last_review_date", "next_review_date", "grc_reference", "catalogue_key",
)

_TEXT_LIMITS = {"contact_name": 200, "country": 100, "company_number": 40, "grc_reference": 120, "notes": 5000}
_URL_FIELDS = (("website", "Website"), ("privacy_url", "Privacy notice link"), ("trust_url", "Trust centre link"))
MAX_CERTIFICATIONS = 20


def supplier_snapshot(supplier: Supplier) -> dict:
    """Plain dict of the supplier's editable fields, for audit diffs."""
    return {field: getattr(supplier, field) for field in SNAPSHOT_FIELDS}


def supplier_to_form(supplier: Supplier) -> dict[str, str]:
    """Form values for editing ``supplier`` (booleans as "on" / "")."""
    values: dict[str, str] = {}
    for field in SNAPSHOT_FIELDS:
        value = getattr(supplier, field)
        if isinstance(value, bool):
            values[field] = "on" if value else ""
        elif isinstance(value, list):
            values[field] = ", ".join(value)
        elif isinstance(value, date):
            values[field] = value.isoformat()
        else:
            values[field] = "" if value is None else str(value)
    return values


def _parse_date(raw: str, label: str, errors: list[str]) -> date | None:
    if raw == "":
        return None
    if _DATE_RE.match(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            pass
    errors.append(f"{label} must be a date in YYYY-MM-DD format, or blank.")
    return None


def validate_supplier_form(form: dict, db: Session, existing: Supplier | None) -> tuple[dict, list[str]]:
    """Parsed supplier field values plus error messages. Names are unique ignoring case."""
    errors: list[str] = []
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731

    name = get("name")
    if not name:
        errors.append(FieldError("Name is required.", "name"))
    elif len(name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "name"))
    else:
        query = db.query(Supplier).filter(func.lower(Supplier.name) == name.lower())
        if existing is not None:
            query = query.filter(Supplier.id != existing.id)
        if query.first() is not None:
            errors.append(FieldError("A supplier with that name already exists.", "name"))

    values: dict = {"name": name}
    for field, label in _URL_FIELDS:
        raw = get(field)
        if raw and (len(raw) > 300 or not _URL_RE.match(raw)):
            errors.append(FieldError(f"{label} must be a web address starting with https:// or http:// "
                                     "(at most 300 characters).", field))
        values[field] = raw or None

    email = get("contact_email")
    if email and (len(email) > 254 or not EMAIL_RE.match(email)):
        errors.append(FieldError("Contact email must look like a valid email address.", "contact_email"))
    values["contact_email"] = email or None

    for field, limit in _TEXT_LIMITS.items():
        raw = get(field)
        if len(raw) > limit:
            errors.append(FieldError(f"{field.replace('_', ' ').capitalize()} must be at most {limit} characters.", field))
        values[field] = raw or None

    raw = get("criticality")
    values["criticality"] = None
    if raw:
        if raw.isascii() and raw.isdigit() and len(raw) <= 6 and 1 <= int(raw) <= 4:
            values["criticality"] = int(raw)
        else:
            errors.append(FieldError("Criticality must be from 1 to 4, or blank.", "criticality"))

    values["processes_personal_data"] = bool(form.get("processes_personal_data"))
    values["dpa_in_place"] = bool(form.get("dpa_in_place"))

    certs: list[str] = []
    for part in get("certifications").split(","):
        part = part.strip()
        if part and part.lower() not in {c.lower() for c in certs}:
            certs.append(part)
    if len(certs) > MAX_CERTIFICATIONS or any(len(c) > 80 for c in certs):
        errors.append(FieldError(f"List at most {MAX_CERTIFICATIONS} certifications, each at most 80 characters.",
                                 "certifications"))
    values["certifications"] = certs or None

    outcome = get("review_outcome")
    if outcome and outcome not in constants.SUPPLIER_REVIEW_OUTCOMES:
        errors.append(FieldError("Review outcome must be one of the listed options, or blank.", "review_outcome"))
    values["review_outcome"] = outcome or None

    start = len(errors)
    last = _parse_date(get("last_review_date"), "Last review date", errors)
    mark(errors, start, "last_review_date")
    start = len(errors)
    nxt = _parse_date(get("next_review_date"), "Next review date", errors)
    mark(errors, start, "next_review_date")
    if last and not nxt and not get("next_review_date"):
        nxt = last + timedelta(days=constants.SUPPLIER_REVIEW_DAYS)
    if last and nxt and nxt < last:
        errors.append(FieldError("Next review date must be on or after the last review date.", "next_review_date"))
    values["last_review_date"] = last
    values["next_review_date"] = nxt

    key = get("catalogue_key")
    if key and vendor_catalogue.get(key) is None:
        key = ""  # stale or tampered key: drop it rather than store an unknown reference
    values["catalogue_key"] = key or None

    return values, errors


def apply_values(supplier: Supplier, values: dict) -> None:
    """Copy validated values onto a supplier row."""
    for field, value in values.items():
        setattr(supplier, field, value)
