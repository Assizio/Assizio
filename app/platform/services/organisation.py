"""Organisation name and Microsoft 365 sign-in tenants (Wave 11, Item 9).

An Assizio instance serves one organisation (stored in ``companies``, row 1) and may connect
multiple Microsoft 365 tenants (``company_tenants``) for sign-in and imports.

- Each listed tenant's admin consents once through the admin consent URL (``consent_url``); the
  ``tenant`` parameter Microsoft sends back to ``/admin/sso/consented`` is displayed (escaped, and
  only when it is a GUID) and never used to authenticate or authorize anyone.
- Every change is audited. Only built-in Admins with no tag limit reach these settings.
"""
from __future__ import annotations

from urllib.parse import urlencode

from sqlalchemy.orm import Session

from app.models import Company, CompanyTenant
from app.platform.services import audit, companies, sso
from app.platform.services.companies import CompanyError

MAX_NAME = 200
AUTHORITY_HOST = "https://login.microsoftonline.com"


def _clean_name(name: str) -> str:
    cleaned = " ".join((name or "").split())
    if not cleaned:
        raise CompanyError("Enter a name for the organisation.")
    if len(cleaned) > MAX_NAME:
        raise CompanyError(f"An organisation name is at most {MAX_NAME} characters.")
    return cleaned


def _name_taken(db: Session, name: str, other_than: int) -> bool:
    return (
        db.query(Company.id)
        .filter(Company.name_key == name.lower(), Company.id != other_than)
        .first()
        is not None
    )


def rename(db: Session, name: str, actor: str, company: Company | None = None) -> Company:
    """Rename the instance's organisation (audited)."""
    target = company or companies.first_company(db)
    cleaned = _clean_name(name)
    if _name_taken(db, cleaned, other_than=target.id):
        raise CompanyError(f"An organisation called {cleaned} already exists.")
    if cleaned == target.name:
        return target
    old = target.name
    target.name, target.name_key = cleaned, cleaned.lower()
    db.flush()
    audit.record(
        db,
        actor,
        "update",
        "company",
        target.id,
        f"Renamed the organisation {old} to {cleaned}",
        {"name": [old, cleaned]},
    )
    return target


def add_tenant(db: Session, tenant_id: str, actor: str, company: Company | None = None) -> CompanyTenant:
    """List a Microsoft 365 tenant for sign-in under the organisation (audited)."""
    target = company or companies.first_company(db)
    tenant = sso.normalise_guid(tenant_id)
    if not tenant:
        raise CompanyError("The directory (tenant) ID must be a GUID, such as 00000000-0000-0000-0000-000000000000.")
    existing = db.query(CompanyTenant).filter(CompanyTenant.tenant_id == tenant).one_or_none()
    if existing is not None:
        raise CompanyError("That tenant is already listed.")
    row = CompanyTenant(company_id=target.id, tenant_id=tenant)
    db.add(row)
    db.flush()
    audit.record(
        db,
        actor,
        "tenant_add",
        "company",
        target.id,
        f"Listed the Microsoft tenant {tenant} for {target.name}: people from it may sign in",
    )
    return row


def remove_tenant(db: Session, row: CompanyTenant, actor: str) -> None:
    """Remove a listed Microsoft 365 tenant so people from it can no longer sign in (audited)."""
    company = db.get(Company, row.company_id)
    tenant = row.tenant_id
    db.delete(row)
    db.flush()
    audit.record(
        db,
        actor,
        "tenant_remove",
        "company",
        row.company_id,
        f"Removed the Microsoft tenant {tenant} from {company.name if company else 'the organisation'}: "
        "people from it can no longer sign in",
    )


def consent_url(tenant_id: str, client_id: str, redirect_uri: str) -> str:
    """Admin consent URL for one listed Microsoft 365 tenant."""
    query = urlencode({"client_id": client_id, "redirect_uri": redirect_uri})
    return f"{AUTHORITY_HOST}/{tenant_id}/adminconsent?{query}"
