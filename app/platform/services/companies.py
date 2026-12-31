"""Which company a record or person belongs to (2.47.0, issue #80; docs/TENANTS-ROLES-SPEC.md design calls 1, 5 to 10). FINAL.

Renaming the organisation and listing Microsoft 365 sign-in tenants lives in
app/platform/services/organisation.py (Wave 11). What is here enforces internal company scoping.

- A company has a name (unique ignoring case) and the Microsoft tenants listed for it; a tenant belongs to one
  company at most. The first company (the oldest) is where an asset, person or connection goes when nobody chose:
  the database default ``first_company_id()`` (migration 0035) and models.first_company_id.
- The tenants listed here, with the sign-in tenant, are the only tenants people may sign in from
  (services/sso.check_claims). Removing a tenant stops sign-in from it at once.
- Every change is audited.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import ColumnElement, func
from sqlalchemy.orm import Session

from app.models import Asset, Company, CompanyTenant, User
from app.platform.services import audit


class CompanyError(ValueError):
    """A change refused, with a message for the page."""


def listed_tenants(db: Session) -> tuple[str, ...]:
    """Every tenant listed for a company, oldest first."""
    return tuple(row[0] for row in db.query(CompanyTenant.tenant_id).order_by(CompanyTenant.id).all())


def company_for_tenant(db: Session, tenant_id: str | None) -> int | None:
    """The company a tenant is listed for, or None (the database default then gives the first company)."""
    if not tenant_id:
        return None
    return db.query(CompanyTenant.company_id).filter(CompanyTenant.tenant_id == tenant_id.strip().lower()).scalar()


def tenant_company(db: Session, tenant_id: str | None) -> int:
    """The company a tenant's records belong to: the one it is listed for, else the first company, as the Microsoft 365
    pages show them (listing_guard.tenant)."""
    found = company_for_tenant(db, tenant_id)
    return found if found is not None else first_company(db).id


def first_company(db: Session) -> Company:
    company = db.query(Company).order_by(Company.id).first()
    assert company is not None
    return company


def all_companies(db: Session) -> list[Company]:
    return db.query(Company).order_by(func.lower(Company.name), Company.id).all()


def own_company(db: Session, user: User) -> int | None:
    """The company whose records ``user`` may open or change directly (3.19.1, #851; docs/TENANTS-ROLES-SPEC.md call 6).

    A service account nobody has allocated yet has no company. It keeps working while the register has only one, and
    reaches no record directly once there are two, until an Owner allocates it."""
    if user.company_id is not None:
        return user.company_id
    ids = [row[0] for row in db.query(Company.id).order_by(Company.id).limit(2).all()]
    return ids[0] if len(ids) == 1 else None


def in_reach(db: Session, user: User, company_id: int | None) -> bool:
    """A register record (an asset, say): only the person's own company, for an Owner too."""
    return company_id is not None and company_id == own_company(db, user)


def may_switch(user: User) -> bool:
    """Only an active Owner may act outside their own company (docs/ACCOUNT-POLICY.md). An Owner is never limited by
    tag (services/access.limit_for)."""
    return bool(user.is_active and user.role == "admin" and user.is_owner)


def person_in_reach(db: Session, user: User, person: User) -> bool:
    """A person or their account: the same company, or any company for an Owner, who administers them all."""
    return may_switch(user) or in_reach(db, user, person.company_id)


def several(db: Session) -> bool:
    """More than one company: pages show the company column and filter only then."""
    return (db.query(func.count(Company.id)).scalar() or 0) > 1


def company_from_form(db: Session, value: object) -> Company:
    """The company a form chose (its id as text); CompanyError when it is not one of the list."""
    text = str(value or "").strip()
    company = db.get(Company, int(text)) if text.isdigit() and len(text) <= 9 else None
    if company is None:
        raise CompanyError("Choose a company from the list.")
    return company


def check_choice(user: User, company: Company) -> None:
    """Only an Owner puts a record in a company other than their own (3.19.1, #851)."""
    if company.id != user.company_id and not may_switch(user):
        raise CompanyError("Only an Owner can choose another company.")


def belongs(db: Session, person_id: int, company_id: int | None) -> bool:
    """A person named on a company's record (its owner, say) belongs to that company."""
    return db.query(User.id).filter(User.id == person_id, User.company_id == company_id).first() is not None


def choosable(db: Session, user: User) -> list[Company]:
    """The companies a form may offer ``user``: every one for an Owner, else their own."""
    return [c for c in all_companies(db) if may_switch(user) or c.id == user.company_id]


def choosable_people(db: Session, user: User, keep: Iterable[int | None] = ()) -> list[User]:
    """The people a form may offer ``user``: active people of their own company, or of every company for an Owner,
    and those the stored record already names (``keep``), so saving it unchanged never clears them."""
    offered: ColumnElement[bool] = User.is_active.is_(True)
    if not may_switch(user):
        offered = offered & (User.company_id == user.company_id)
    kept = [person_id for person_id in keep if person_id is not None]
    if kept:
        offered = offered | User.id.in_(kept)
    return db.query(User).filter(offered).order_by(User.display_name).all()


def move_asset(db: Session, asset: Asset, company_id: int, actor: str) -> None:
    """An Owner changes an asset's company (design call 5). A connection never moves it back."""
    company = db.get(Company, company_id)
    if company is None:
        raise CompanyError("Choose a company from the list.")
    if asset.company_id == company.id:
        return
    old_company_id = asset.company_id
    old = db.get(Company, old_company_id)
    asset.company_id = company.id
    from sqlalchemy import delete, or_
    from app.models import EntityLink

    asset_types = ("asset", "certificate")
    db.execute(delete(EntityLink).where(
        EntityLink.company_id == old_company_id,
        or_(
            (EntityLink.source_type.in_(asset_types)) & (EntityLink.source_id == asset.id),
            (EntityLink.target_type.in_(asset_types)) & (EntityLink.target_id == asset.id),
        ),
    ))
    from app.platform import extensions

    invalidate_reliability = extensions.load().capability("reconcile.invalidate_reliability_cache")
    if callable(invalidate_reliability):
        invalidate_reliability(db, asset.id)
    db.flush()
    audit.record(db, actor, "update", "asset", asset.id,
                 f"Moved {asset.asset_tag} from {old.name if old else 'no company'} to {company.name}",
                 {"company": [old.name if old else None, company.name]})
