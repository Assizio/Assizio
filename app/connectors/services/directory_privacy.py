"""External directory subject access and erasure, including after a return to Core.

Keep the residual tables off Base.metadata. The directory connector owns their
migrations and stored_kinds skips them on a register that has never had them.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, MetaData, String, Table, and_, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.models import User
from app.platform.services.pseudonymise import Kind, delete_rows

_RESIDUAL = MetaData()


def _records(name: str, *columns: Column) -> Table:
    return Table(name, _RESIDUAL, Column("id", Integer, primary_key=True), Column("company_id", Integer),
                 Column("integration_id", Integer), Column("seen_at", DateTime), *columns)


_ACCOUNT = _records(
    "external_directory_accounts", Column("account_ref", String(64)), Column("person_id", Integer),
    Column("display_name", String(200)), Column("email", String(254)), Column("enabled", Boolean),
    Column("created_at", DateTime), Column("last_login_at", DateTime), Column("admin", Boolean),
    Column("delegated_admin", Boolean), Column("mfa_enrolled", Boolean), Column("mfa_enforced", Boolean),
    Column("reported", JSONB), Column("erased", Boolean),
)
_MEMBERSHIP = _records(
    "external_directory_memberships", Column("group_id", String(128)), Column("member_kind", String(12)),
    Column("member_id", String(128)), Column("role", String(10)),
)
_GRANT = _records(
    "external_directory_grants", Column("workload_id", String(200)), Column("principal_kind", String(12)),
    Column("principal_id", String(128)), Column("kind", String(12)), Column("scope", String(512)),
)
_ROLE = _records(
    "external_directory_roles", Column("principal_kind", String(20)), Column("principal_id", String(128)),
    Column("role_id", String(128)), Column("scope_type", String(12)), Column("org_unit_id", String(131)),
)


def linked_profiles(db: Session, person_id: int, tables: frozenset[str]):
    """Learn aliases only from explicit, same-company links. A reused address cannot add another person's name."""
    if _ACCOUNT.name not in tables:
        return ()
    a = _ACCOUNT.c
    return db.execute(select(a.email, a.display_name).join(User, User.id == a.person_id).where(
        a.person_id == person_id, a.company_id == User.company_id, a.erased.is_(False),
    ))


def _account(ident):
    company = select(User.company_id).where(User.id == ident.person_id).scalar_subquery()
    a = _ACCOUNT.c
    return and_(a.company_id == company, a.erased.is_(False),
                or_(a.person_id == ident.person_id, and_(a.person_id.is_(None), ident.email_match(a.email))))


def _links(model, kind, ref):
    def where(ident):
        a = _ACCOUNT.c
        accounts = select(a.company_id, a.integration_id, a.account_ref).where(_account(ident))
        return and_(kind == "account", tuple_(model.c.company_id, model.c.integration_id, ref).in_(accounts))

    return where


def _erase(db, ident):
    # Leave an opaque suppression marker. A later import of the same user must not recreate personal details.
    result = db.execute(update(_ACCOUNT).where(_account(ident)).values(
        person_id=None, display_name=ident.token_name, email=None, enabled=None, created_at=None, last_login_at=None,
        admin=None, delegated_admin=None, mfa_enrolled=None, mfa_enforced=None, reported={}, erased=True,
    ).execution_options(synchronize_session=False))
    return result.rowcount or 0


_members = _links(_MEMBERSHIP, _MEMBERSHIP.c.member_kind, _MEMBERSHIP.c.member_id)
_grants = _links(_GRANT, _GRANT.c.principal_kind, _GRANT.c.principal_id)
_roles = _links(_ROLE, _ROLE.c.principal_kind, _ROLE.c.principal_id)
KINDS = (
    Kind("external_directory_memberships", "Directory group memberships", _MEMBERSHIP, _members,
         delete_rows(_MEMBERSHIP, _members), "Direct external group memberships", "Delete memberships",
         columns=("integration_id", "group_id", "role", "seen_at")),
    Kind("external_directory_grants", "Directory app grants", _GRANT, _grants, delete_rows(_GRANT, _grants),
         "Assignments and OAuth permissions", "Delete grants",
         columns=("integration_id", "workload_id", "kind", "scope", "seen_at")),
    Kind("external_directory_roles", "Directory role grants", _ROLE, _roles, delete_rows(_ROLE, _roles),
         "Direct directory roles", "Delete roles",
         columns=("integration_id", "role_id", "scope_type", "org_unit_id", "seen_at")),
    Kind("external_directory_accounts", "External directory accounts", _ACCOUNT, _account, _erase,
         "External account profile and sign-in posture", "Clear link and profile, suppress future imports",
         columns=("integration_id", "display_name", "email", "enabled", "admin", "delegated_admin", "mfa_enrolled",
                  "mfa_enforced", "created_at", "last_login_at", "seen_at")),
)
