"""The record kinds notes, discussion, notifications and service desk sends point at (#266, #267, #268;
docs/NOTES-NOTIFY-SPEC.md calls 1 and 2; FINAL).

Each kind names its model, the foreign key column the new tables use for it, the permission area that decides who may
see it, its page address and a label. ``can_see`` is the one answer to "may this person see this record", used for
mention suggestions and refusals, for who is notified and for what a notification shows.

Company (#1008): a licence product belongs to its tenant's company. A team belongs to no company, so in a register with
several it is a company's while someone of theirs is a member or it owns one of their assets. Anyone may put a person of
their own or an asset in a team, so having a part in one never opens what another company wrote there: the description
and notes belong to the company that wrote them (``Team.notes_company_id``) and each comment to its author's
(``Comment.company_id``). A company mentions and tells only its own people.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.orm import Session

from app.models import Asset, Comment, Contract, LicenceProduct, SignInAccount, Team, TeamMember, User
from app.platform.services import access, companies, permissions


@dataclass(frozen=True)
class Kind:
    key: str
    model: type[Any]
    column: str     # the foreign key column on comments, follows, notifications and request items
    area: str       # permissions area
    label: str
    url: str        # with {id}

    def link(self, record_id: int) -> str:
        return self.url.format(id=int(record_id))


KINDS: dict[str, Kind] = {
    "asset": Kind("asset", Asset, "asset_id", "assets", "asset", "/assets/{id}"),
    "person": Kind("person", User, "person_id", "people", "person", "/people/{id}"),
    "contract": Kind("contract", Contract, "contract_id", "contracts", "contract", "/contracts/{id}"),
    "licence_product": Kind("licence_product", LicenceProduct, "licence_product_id", "licences", "licence",
                            "/licences/{id}"),
    "team": Kind("team", Team, "team_id", "people", "team", "/teams/{id}"),
}
COLUMNS = tuple(k.column for k in KINDS.values())


def kind_of(row) -> tuple[Kind, int] | None:
    """The kind and record id a comment, follow, notification or request item points at."""
    for kind in KINDS.values():
        value = getattr(row, kind.column, None)
        if value is not None:
            return kind, int(value)
    return None


def refs(kind: str, record_id: int) -> dict[str, int]:
    """The keyword arguments that point a new row at one record."""
    return {KINDS[kind].column: int(record_id)}


def name_of(record) -> str:
    for attribute in ("asset_tag", "display_name", "product_name", "name"):
        value = getattr(record, attribute, None)
        if value:
            if attribute == "asset_tag" and getattr(record, "name", None):
                return f"{value} {record.name}"
            return str(value)
    return "record"


def _built_in_level(user: User) -> int:
    return {"viewer": 1, "editor": 2, "admin": 3}.get(getattr(user, "role", ""), 0)


def _held(company):
    """SQL on Team: a member, or an asset the team owns, is of a company ``company(column)`` accepts. Core tables, so a
    reader's tag limit never hides the asset that makes a team another company's too."""
    people, members, assets = User.__table__, TeamMember.__table__, Asset.__table__
    return or_(
        Team.id.in_(select(members.c.team_id).join(people, people.c.id == members.c.user_id)
                    .where(company(people.c.company_id))),
        Team.name_key.in_(select(func.lower(func.btrim(assets.c.owner_group)))
                          .where(assets.c.owner_group.is_not(None), company(assets.c.company_id))))


def team_clause(db: Session, company_id: int | None):
    """SQL on Team: the teams ``company_id`` has a part in, or whose notes or comments are its own. Every team while the
    register has one company; none for no company."""
    if company_id is None:
        return false()
    if not companies.several(db):
        return true()
    return or_(_held(lambda column: column == company_id), Team.notes_company_id == company_id,
               Team.id.in_(select(Comment.team_id).where(Comment.team_id.is_not(None),
                                                         Comment.company_id == company_id)))


def others_team(db: Session, user: User, team: Team) -> bool:
    """Another company has a part in the team, or words on it, so ``user`` may not rename or delete it: a rename changes
    the owner on that company's assets, and a delete takes its notes and discussion."""
    if not companies.several(db):
        return False
    company_id = companies.own_company(db, user)
    if company_id is None:
        return True
    words = or_(Team.description != "", Team.notes != "")
    said = select(Comment.team_id).where(Comment.team_id.is_not(None), Comment.deleted_at.is_(None),
                                         Comment.company_id.is_distinct_from(company_id))
    return db.query(Team.id).filter(Team.id == team.id, or_(
        _held(lambda column: column != company_id), Team.id.in_(said),
        and_(words, Team.notes_company_id.is_distinct_from(company_id)))).first() is not None


def comment_clause(db: Session, user: User | None):
    """SQL on Comment: every comment but those written on a team for another company. Whether the record itself may be
    seen is ``can_see``'s to say. The company is the author's when they wrote it, so it stays when they move or leave."""
    company_id = companies.own_company(db, user) if user is not None else None
    return or_(Comment.team_id.is_(None), Comment.company_id == company_id if company_id is not None else false())


def can_see_comment(db: Session, user: User | None, comment: Comment) -> bool:
    """The comment is not another company's on a shared team (``can_see`` answers for its record)."""
    if comment.team_id is None:
        return True
    return db.query(Comment.id).filter(Comment.id == comment.id, comment_clause(db, user)).first() is not None


def notes_open(db: Session, user: User | None, kind: str, record_id: int) -> bool:
    """``user`` may read and, with ``can_write``, change the record's description and notes: a team's only when their
    company wrote them, or nobody has yet."""
    if user is None or not can_see(db, user, kind, record_id):
        return False
    if kind != "team":
        return True
    company_id = companies.own_company(db, user)
    return db.query(Team.id).filter(Team.id == int(record_id), or_(
        Team.notes_company_id == company_id if company_id is not None else false(),
        and_(Team.description == "", Team.notes == ""))).first() is not None


def same_side(db: Session, author: User | None, person: User, kind: str) -> bool:
    """``person`` may hear of what ``author`` says on a record of ``kind``: on a team, only their own company."""
    if kind != "team":
        return True
    return author is not None and companies.in_reach(db, author, person.company_id)


def _in_company(db: Session, user: User, record: Any) -> bool:
    """#851: the company rule of the record's own page, and for a team ``team_clause`` (#1008)."""
    if isinstance(record, User):
        return companies.person_in_reach(db, user, record)
    if isinstance(record, (Asset, Contract)):
        return companies.in_reach(db, user, record.company_id)
    if isinstance(record, LicenceProduct):
        return companies.in_reach(db, user, companies.tenant_company(db, record.tenant_id))
    if isinstance(record, Team):
        return db.query(Team.id).filter(Team.id == record.id,
                                        team_clause(db, companies.own_company(db, user))).first() is not None
    return False  # a kind nobody has decided a company rule for


def can_see(db: Session, user: User | None, kind: str, record_id: int) -> bool:
    """A signed-in, active person who is not Staff, whose role may view the record's area, whose company it is in (#851)
    and, for an asset, whose tag limit lets them see it (call 2). Reads with no session limit, so it answers for
    ``user``, not for the reader."""
    if user is None or not getattr(user, "is_active", False) or kind not in KINDS:
        return False
    role = getattr(user, "role", None)
    if role in (None, "staff"):
        return False
    target = KINDS[kind]
    if not permissions.can(db, user, target.area, "view"):
        return False
    with access.unlimited(db):
        record = db.get(target.model, int(record_id))
        if record is None or not _in_company(db, user, record):
            return False
        if kind != "asset":
            return True
        limit = access.limit_for(db, user)
        if limit is None:
            return True
        return bool(access.visible_among(db, limit, [int(record_id)]))


def can_write(db: Session, user: User | None, kind: str, record_id: int) -> bool:
    """Editors and up, and custom roles with edit on the record's area (call 7), who can also see the record."""
    if not can_see(db, user, kind, record_id):
        return False
    return permissions.can(db, user, KINDS[kind].area, "edit")


def visible_people(db: Session, kind: str, record_id: int, query: str = "", limit: int = 10, *,
                   viewer: User | None = None) -> list[User]:
    """People who can see the record, matched on name or email (call 8). Never anyone else. On a team, only people of
    ``viewer``'s company, and nobody without a viewer (#1008).

    The match runs in SQL before any limit (#392), so nobody is out of reach because of where they fall in the
    alphabet. People are read a page at a time and checked until ``limit`` can see the record; the record itself is
    looked up once."""
    from app.register.services.assets import like_pattern

    q = (query or "").strip()
    found: list[User] = []
    if kind not in KINDS:
        return found
    with access.unlimited(db):
        record = db.get(KINDS[kind].model, int(record_id))
        if record is None:
            return found
        stmt = (select(User).join(SignInAccount, SignInAccount.person_id == User.id)
                .where(User.is_active.is_(True), SignInAccount.role != "staff").order_by(User.display_name, User.id))
        if kind == "team":
            company_id = companies.own_company(db, viewer) if viewer is not None else None
            stmt = stmt.where(User.company_id == company_id if company_id is not None else false())
        elif isinstance(record, LicenceProduct):  # in SQL, so the other company's people are not checked one by one
            stmt = stmt.where(User.company_id == companies.tenant_company(db, record.tenant_id))
        if q:
            pattern = like_pattern(q)
            stmt = stmt.where(or_(User.display_name.ilike(pattern, escape="\\"), User.email.ilike(pattern, escape="\\")))
        offset, page = 0, 100
        while len(found) < limit:
            rows = db.scalars(stmt.limit(page).offset(offset)).all()
            for person in rows:
                if can_see(db, person, kind, record_id):
                    found.append(person)
                    if len(found) >= limit:
                        break
            if len(rows) < page:
                break
            offset += page
    return found


__all__ = ["KINDS", "COLUMNS", "Kind", "kind_of", "refs", "name_of", "can_see", "can_write", "visible_people",
           "team_clause", "others_team", "comment_clause", "can_see_comment", "notes_open", "same_side"]
