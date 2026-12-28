"""Core Entra account-state recording and leaver predicates (used by People import, Licences, Assets, and Suggestions).

Extracted from ``leavers.py`` so Assizio Core (Apache 2.0) keeps Entra people import, licence leaver flags,
asset leaver banners, and Core suggestions self-contained while the full Joiners & Leavers governance report
lives in ``ee.identity``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app import constants
from app.models import Asset, AssetCheckout, User, utcnow
from app.platform.services import audit
from app.register.services import people_links

STATE_ENABLED = "enabled"
STATE_DISABLED = "disabled"
STATE_NOT_FOUND = "not_found"
STATE_LABELS = {
    STATE_ENABLED: "Switched on",
    STATE_DISABLED: "Switched off",
    STATE_NOT_FOUND: "Not found in the last import",
}
LEAVER_STATES = (STATE_DISABLED, STATE_NOT_FOUND)

REASON_ENTRA_DISABLED = "entra_disabled"
REASON_ENTRA_NOT_FOUND = "entra_not_found"
REASON_REGISTER_INACTIVE = "register_inactive"
REASON_LABELS = {
    REASON_ENTRA_DISABLED: "Entra account switched off",
    REASON_ENTRA_NOT_FOUND: "Entra account not found",
    REASON_REGISTER_INACTIVE: "Deactivated in this register",
}

ROLE_OWNER, ROLE_CUSTODIAN, ROLE_ASSIGNED, ROLE_CHECKED_OUT = "owner", "custodian", "assigned", "checked_out"
ROLE_LABELS = {
    ROLE_OWNER: "Owner",
    ROLE_CUSTODIAN: "Custodian",
    ROLE_ASSIGNED: "Assigned user",
    ROLE_CHECKED_OUT: "Checked out to them",
}
ROLE_ORDER = (ROLE_OWNER, ROLE_CUSTODIAN, ROLE_ASSIGNED, ROLE_CHECKED_OUT)


@dataclass
class StateChanges:
    """What one import changed: counts of people whose state moved to each value."""

    read: int = 0
    disabled: int = 0
    not_found: int = 0
    enabled_again: int = 0
    skipped: bool = False  # the listing held no accounts, so nothing was recorded

    def describe(self) -> str:
        if self.skipped:
            return "Entra listed no accounts, so no account states were recorded."
        return (f"Account states: {self.disabled} newly switched off, {self.not_found} newly not found, "
                f"{self.enabled_again} switched back on.")


# Worst first: a person with any linked account disabled, then gone, counts as that (design call 16).
WORST = (STATE_DISABLED, STATE_NOT_FOUND, STATE_ENABLED)


def _set_state(db: Session, user: User, state: str, now: datetime, actor: str, changes: StateChanges) -> None:
    user.entra_checked_at = now
    if user.entra_account_state == state:
        return
    old = user.entra_account_state
    user.entra_account_state, user.entra_state_since = state, now
    if state == STATE_DISABLED:
        changes.disabled += 1
    elif state == STATE_NOT_FOUND:
        changes.not_found += 1
    elif old in LEAVER_STATES:
        changes.enabled_again += 1
    audit.record(db, actor, "update", "user", user.id,
                 f"Entra account of {user.email}: {STATE_LABELS[state].lower()}",
                 {"entra_account_state": [old, state]})


def record_states(db: Session, tenant: str, accounts: list[tuple[str, str, bool]], listed_oids: set[str],
                  actor: str, now: datetime | None = None) -> StateChanges:
    """Record the account state of every person the import matched. Flushes; the caller commits.

    ``accounts`` are the listed members (not guests) with a usable id and address, as (object id, email,
    enabled); ``listed_oids`` every valid object id the listing held, guests included, so a linked person
    who shows up as a guest is not taken for missing. ``tenant`` is the directory the import read.
    """
    now = now or utcnow()
    changes = StateChanges()
    if not listed_oids:
        changes.skipped = True
        return changes
    # Every account linked to a person (#270, design call 16): the sign-in identity and the links made by hand.
    from app.platform.services.companies import tenant_company

    company_id = tenant_company(db, tenant)
    by_oid = people_links.people_by_oid(db, tenant)
    linked_people = {u.id for u in by_oid.values()}
    by_email = {u.email.lower(): u for u in db.query(User).filter(
        func.lower(User.email).in_([email for _oid, email, _enabled in accounts]),
        User.company_id == company_id,
        people_links.no_identity()).all()} if accounts else {}
    states: dict[int, tuple[User, list[str]]] = {}
    matched: set[str] = set()
    for oid, email, enabled in accounts:
        user = by_oid.get(oid)
        if user is None:
            user = by_email.get(email)
            # Linked to an Entra identity already: not this account (the import leaves such people alone).
            if user is None or user.id in linked_people:
                continue
        if user.company_id != company_id:
            continue
        matched.add(oid)
        states.setdefault(user.id, (user, []))[1].append(STATE_ENABLED if enabled else STATE_DISABLED)
    for oid, user in by_oid.items():
        if user.company_id == company_id and oid not in matched and oid not in listed_oids:
            states.setdefault(user.id, (user, []))[1].append(STATE_NOT_FOUND)
    for user, found in states.values():
        if any(s != STATE_NOT_FOUND for s in found):
            changes.read += 1
        # The worst of the person's accounts: one disabled or gone is enough to look at them (design call 16).
        _set_state(db, user, min(found, key=WORST.index), now, actor, changes)
    db.flush()
    return changes


def reason(user: User | None) -> str | None:
    """Why ``user`` counts as a leaver (a REASON_LABELS key), or None."""
    if user is None:
        return None
    if user.entra_account_state == STATE_DISABLED:
        return REASON_ENTRA_DISABLED
    if user.entra_account_state == STATE_NOT_FOUND:
        return REASON_ENTRA_NOT_FOUND
    if not user.is_active:
        return REASON_REGISTER_INACTIVE
    return None


def leaver_clause():
    """SQL: the user is a leaver."""
    return or_(User.entra_account_state.in_(LEAVER_STATES), User.is_active.is_(False))


def active_asset_clause():
    return Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES)


def since_for(user: User, why: str) -> datetime | None:
    return user.entra_state_since if why in (REASON_ENTRA_DISABLED, REASON_ENTRA_NOT_FOUND) else None


@dataclass
class HeldAsset:
    asset: Asset
    roles: list[str] = field(default_factory=list)  # ROLE_ORDER keys
    checkout: AssetCheckout | None = None

    @property
    def role_labels(self) -> list[str]:
        return [ROLE_LABELS[r] for r in ROLE_ORDER if r in self.roles]


def held_by_leavers(db: Session) -> list[tuple[User, str, datetime | None, list[HeldAsset]]]:
    """Leavers who still hold at least one active asset or open check-out (3 bounded queries, Core helper)."""
    leavers = db.query(User).filter(leaver_clause()).order_by(User.display_name, User.email).all()
    ids = [u.id for u in leavers]
    if not ids:
        return []
    held: dict[int, dict[int, HeldAsset]] = {i: {} for i in ids}
    assets = (
        db.query(Asset)
        .filter(
            active_asset_clause(),
            or_(Asset.owner_id.in_(ids), Asset.custodian_id.in_(ids), Asset.assigned_user_id.in_(ids)),
        )
        .order_by(Asset.asset_tag)
        .all()
    )
    for asset in assets:
        for role, holder in ((ROLE_OWNER, asset.owner_id), (ROLE_CUSTODIAN, asset.custodian_id),
                             (ROLE_ASSIGNED, asset.assigned_user_id)):
            if holder in held:
                held[holder].setdefault(asset.id, HeldAsset(asset)).roles.append(role)
    checkouts = (
        db.query(AssetCheckout)
        .options(joinedload(AssetCheckout.asset))
        .filter(AssetCheckout.user_id.in_(ids), AssetCheckout.returned_at.is_(None))
        .all()
    )
    for row in checkouts:
        if row.user_id is None:
            continue
        entry = held[row.user_id].setdefault(row.asset_id, HeldAsset(row.asset))
        entry.roles.append(ROLE_CHECKED_OUT)
        entry.checkout = row
    out: list[tuple[User, str, datetime | None, list[HeldAsset]]] = []
    for user in leavers:
        why = reason(user)
        if why is None:
            continue
        items = sorted(held[user.id].values(), key=lambda h: h.asset.asset_tag)
        if items:
            out.append((user, why, since_for(user, why), items))
    return out


def asset_flags(db: Session, asset: Asset) -> list[tuple[str, User, str]]:
    """(role label, person, reason label) for each leaver who holds ``asset``. Two statements at most."""
    roles: list[tuple[str, int | None]] = [(ROLE_OWNER, asset.owner_id), (ROLE_CUSTODIAN, asset.custodian_id),
                                           (ROLE_ASSIGNED, asset.assigned_user_id)]
    open_row = (db.query(AssetCheckout.user_id)
                .filter(AssetCheckout.asset_id == asset.id, AssetCheckout.returned_at.is_(None)).first())
    if open_row is not None:
        roles.append((ROLE_CHECKED_OUT, open_row[0]))
    ids = {i for _role, i in roles if i is not None}
    if not ids:
        return []
    people = {u.id: u for u in db.query(User).filter(User.id.in_(ids), leaver_clause()).all()}
    flags: list[tuple[str, User, str]] = []
    for role, i in roles:
        if i is not None and i in people:
            why = reason(people[i])
            if why is not None:
                flags.append((ROLE_LABELS[role], people[i], REASON_LABELS[why]))
    return flags


def held_count(db: Session) -> int:
    """How many active assets a leaver owns, looks after or is assigned, or has checked out. One statement."""
    leaver_ids = select(User.id).where(leaver_clause())
    checked = select(AssetCheckout.asset_id).where(AssetCheckout.returned_at.is_(None),
                                                   AssetCheckout.user_id.in_(leaver_ids))
    return db.query(func.count(Asset.id)).filter(
        or_(active_asset_clause() & or_(Asset.owner_id.in_(leaver_ids), Asset.custodian_id.in_(leaver_ids),
                                        Asset.assigned_user_id.in_(leaver_ids)),
            Asset.id.in_(checked))
    ).scalar() or 0
