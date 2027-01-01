"""Connections of a kind (2.47.0, issue #80; docs/TENANTS-ROLES-SPEC.md design call 2). FINAL.

From 2.47.0 a connector can be added more than once, so "the connection of kind X" no longer names one row. Code that
still speaks of a kind (the Connectors page's per-kind addresses, an asset page's "missing from" line) takes the
first connection of that kind, oldest first, which is the one an upgraded register already had; code that acts on
every connection of a kind (``sync <kind>``) uses ``of_kind``.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Company, Integration
from app.platform.services import audit

MAX_NAME = 100




def of_kind(db: Session, kind: str) -> list[Integration]:
    return db.query(Integration).filter(Integration.kind == kind).order_by(Integration.id).all()


def first_of_kind(db: Session, kind: str) -> Integration | None:
    return db.query(Integration).filter(Integration.kind == kind).order_by(Integration.id).first()


def set_name_and_company(db: Session, row: Integration, name: str, company_id: object, actor: str) -> list[str]:
    """Name a connection and put it in a company (2.47.0, design call 2). Returns error messages; on none, flushes and
    audits. The name is unique ignoring case; the company must exist. Moving a connection to another company changes
    where the assets it creates from now on go; assets it already made stay where they are (design call 5)."""
    errors: list[str] = []
    cleaned = " ".join((name or "").split())
    if not cleaned:
        errors.append("Enter a name for the connection.")
    elif len(cleaned) > MAX_NAME:
        errors.append(f"A connection name is at most {MAX_NAME} characters.")
    elif db.query(Integration.id).filter(Integration.name_key == cleaned.lower(), Integration.id != row.id).first():
        errors.append(f"Another connection is already called {cleaned}.")
    try:
        company = db.get(Company, int(str(company_id))) if company_id not in (None, "") else None
    except ValueError:
        company = None
    if company is None:
        errors.append("Choose a company from the list.")
    if errors or company is None:
        return errors
    changes: dict[str, list[str | None]] = {}
    if row.name != cleaned:
        changes["name"] = [row.name, cleaned]
    if row.company_id != company.id:
        old = db.get(Company, row.company_id) if row.company_id else None
        changes["company"] = [old.name if old else None, company.name]
    if not changes:
        return []
    row.name, row.name_key, row.company_id = cleaned, cleaned.lower(), company.id
    db.flush()
    if row.id is not None:
        audit.record(db, actor, "update", "integration", row.id, f"Connection {cleaned}: name or company changed",
                     changes)
    return []


# #484 (CONN-001) & #334: settings that decide where a connection sends stored credentials.
# Kept in Core so Intune and every connector retains credential-target protection without ee/.
TARGET_KEYS: tuple[str, ...] = ("base_url", "allow_http", "ca_certificate")


def _target_value(key: str, value: object) -> str:
    text = str(value or "").strip()
    if key == "base_url":
        return text.rstrip("/").casefold()  # case and a trailing slash do not count
    if key == "allow_http":
        return "" if text.casefold() == "no" else text.casefold()  # "allow plain http" blank and "no" mean the same
    if key == "ca_certificate" and text:
        from app.connectors.tls import normalise_ca_pem

        try:
            return normalise_ca_pem(text)  # the same certificates pasted with other line breaks do not count
        except ValueError:
            return text
    return text


def changed_targets(old: dict | None, new: dict | None) -> list[str]:
    """The keys of TARGET_KEYS whose values differ between ``old`` and ``new`` settings, in TARGET_KEYS order."""
    old, new = old or {}, new or {}
    return [key for key in TARGET_KEYS if _target_value(key, old.get(key)) != _target_value(key, new.get(key))]


def target_changed(old: dict | None, new: dict | None) -> bool:
    """True when a setting that says where the connection goes differs between ``old`` and ``new``."""
    return bool(changed_targets(old, new))


def target_words(keys: list[str]) -> str:
    """What changed, in words for a message: "address", "certificate" or "address and certificate"."""
    parts = []
    if "base_url" in keys or "allow_http" in keys:
        parts.append("address")
    if "org_id" in keys or "customer_id" in keys:
        parts.append("directory")
    if "cid" in keys:
        parts.append("Falcon customer")
    if "region" in keys:
        parts.append("Falcon region")
    if "auth_mode" in keys:
        parts.append("authentication method")
    if "ca_certificate" in keys:
        parts.append("certificate")
    return " and ".join(parts) or "address"
