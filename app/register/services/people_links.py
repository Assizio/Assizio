"""Directory accounts linked to a person (2.51.0 or later, #270; docs/PEOPLE-AREAS-SPEC.md, design calls 15 to 17).

A person can be linked to several Entra accounts: the one their register sign-in uses (the tenant and object id on
their ``SignInAccount``) and any an admin links by hand, for example a separate admin account (``adm-name``). The
Microsoft 365 import, licences and leavers read every linked account through ``oid_people``; the people import and
Microsoft sign-in do not (sign-in matches the account's own identity only, ``app/platform/services/sso.py``), so a link is
information and grants nothing in the register (design call 5).
"""
from __future__ import annotations

from sqlalchemy import and_, exists, select
from sqlalchemy.orm import Session

from app.connectors import entra
from app.models import DirectoryAccount, PersonDirectoryLink, SignInAccount, User, utcnow
from app.platform.services import audit


class LinkError(ValueError):
    """A link that cannot be made, with a message for the admin."""


def oid_people(db: Session, tenant: str) -> dict[str, int]:
    """Entra object id -> person id for every account linked to a person in ``tenant``: the sign-in identity first,
    then the links made by hand (a directory account is linked to one person at most, ``link`` makes sure)."""
    out: dict[str, int] = {
        oid: pid
        for oid, pid in db.execute(
            select(SignInAccount.entra_object_id, SignInAccount.person_id).where(
                SignInAccount.entra_tenant_id == tenant, SignInAccount.entra_object_id.isnot(None)))
        if oid is not None
    }
    for oid, pid in db.execute(select(PersonDirectoryLink.entra_object_id, PersonDirectoryLink.person_id).where(
            PersonDirectoryLink.tenant_id == tenant)):
        out.setdefault(oid, pid)
    return out


def people_by_oid(db: Session, tenant: str, oids: list[str] | None = None) -> dict[str, User]:
    """Entra object id -> person, as ``oid_people``, optionally only for ``oids``."""
    ids = oid_people(db, tenant)
    if oids is not None:
        wanted = set(oids)
        ids = {oid: pid for oid, pid in ids.items() if oid in wanted}
    if not ids:
        return {}
    people = {u.id: u for u in db.query(User).filter(User.id.in_(set(ids.values()))).all()}
    return {oid: people[pid] for oid, pid in ids.items() if pid in people}


def people_for(db: Session, tenant: str, oids: list[str]) -> list[User]:
    """The distinct people any of ``oids`` is linked to."""
    seen: dict[int, User] = {}
    for person in people_by_oid(db, tenant, oids).values():
        seen.setdefault(person.id, person)
    return list(seen.values())


def no_identity():
    """SQL: the person has no Entra identity at all (no sign-in identity and no link). The import's email fallback
    only ever picks such a person, so an account is never matched to someone already linked elsewhere."""
    return and_(~exists().where(SignInAccount.person_id == User.id, SignInAccount.entra_object_id.isnot(None)),
                ~exists().where(PersonDirectoryLink.person_id == User.id))


def links_of(db: Session, person: User) -> list[PersonDirectoryLink]:
    return (db.query(PersonDirectoryLink).filter(PersonDirectoryLink.person_id == person.id)
            .order_by(PersonDirectoryLink.created_at, PersonDirectoryLink.id).all())


def accounts_of(db: Session, person: User) -> list[DirectoryAccount]:
    """Every directory account from the last import linked to ``person`` (sign-in identity and links)."""
    return (db.query(DirectoryAccount).filter(DirectoryAccount.user_id == person.id)
            .order_by(DirectoryAccount.display_name, DirectoryAccount.id).all())


def link(db: Session, person: User, tenant: str, object_id: str, actor: str) -> PersonDirectoryLink:
    """Link a directory account to ``person`` by hand. Refused when the person is erased, when the id is not an Entra
    object id, when it is another person's sign-in identity, or when it is linked to someone already. Audited; flushes."""
    from app.platform.services.pseudonymise import is_erased

    if is_erased(person):
        raise LinkError("This person has been erased and cannot be linked to a directory account.")
    oid = entra.object_id(object_id)
    tenant_id = (tenant or "").strip()  # as the import stores it (DirectoryAccount.tenant_id)
    if not oid or not tenant_id:
        raise LinkError("That is not a Microsoft Entra account id.")
    holder = oid_people(db, tenant_id).get(oid)
    if holder == person.id:
        raise LinkError("That account is already linked to this person.")
    if holder is not None:
        raise LinkError("That account is linked to someone else. Unlink it there first.")
    row = PersonDirectoryLink(person_id=person.id, tenant_id=tenant_id, entra_object_id=oid, created_by=actor[:254],
                              created_at=utcnow())
    db.add(row)
    db.query(DirectoryAccount).filter(DirectoryAccount.tenant_id == tenant_id,
                                      DirectoryAccount.entra_object_id == oid).update(
        {DirectoryAccount.user_id: person.id}, synchronize_session=False)
    audit.record(db, actor, "update", "user", person.id, f"Linked directory account {oid} to {person.email}",
                 {"directory_account": [None, oid]})
    db.flush()
    return row


def unlink(db: Session, person: User, link_id: int, actor: str) -> bool:
    """Remove a hand-made link (the sign-in identity is never removed here). Audited; flushes."""
    row = db.get(PersonDirectoryLink, link_id)
    if row is None or row.person_id != person.id:
        return False
    db.query(DirectoryAccount).filter(DirectoryAccount.tenant_id == row.tenant_id,
                                      DirectoryAccount.entra_object_id == row.entra_object_id,
                                      DirectoryAccount.user_id == person.id).update(
        {DirectoryAccount.user_id: None}, synchronize_session=False)
    audit.record(db, actor, "update", "user", person.id,
                 f"Unlinked directory account {row.entra_object_id} from {person.email}",
                 {"directory_account": [row.entra_object_id, None]})
    db.delete(row)
    db.flush()
    return True
