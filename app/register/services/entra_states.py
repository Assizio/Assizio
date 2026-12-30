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
    short_listing: bool = False  # #117: too many linked people missing; not_found transitions held
    not_found_held: int = 0
    not_found_limit: int = 0

    def describe(self) -> str:
        if self.skipped:
            return "Entra listed no accounts, so no account states were recorded."
        summary = (f"Account states: {self.disabled} newly switched off, {self.not_found} newly not found, "
                   f"{self.enabled_again} switched back on.")
        if self.short_listing:
            summary += (f" Short directory listing: {self.not_found_held} linked people were missing "
                        f"(more than the {self.not_found_limit} limit), so nobody was marked not found.")
        return summary


# Worst first: a person with any linked account disabled, then gone, counts as that (design call 16).
WORST = (STATE_DISABLED, STATE_NOT_FOUND, STATE_ENABLED)

# #117: short-listing share floor mirroring app/connectors/services/source_presence.py (RETIRE_FLOOR / RETIRE_SHARE).
# A truncated non-empty Entra listing that would mark more than max(MISSING_FLOOR, int(linked * MISSING_SHARE))
# linked people as newly not_found holds all not_found transitions so Leavers is never flooded.
MISSING_FLOOR = 10
MISSING_SHARE = 0.10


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
    """Record the account state of every linked person in ``tenant``. Flushes; the caller commits.

    ``accounts`` are the listed members (not guests) with a usable id and address, as (object id, email,
    enabled); ``listed_oids`` every valid object id the listing held, guests included, so a linked person
    who shows up as a guest is not taken for missing. ``tenant`` is the directory the import read.
    Account states are recorded strictly for linked Entra identities (never email-only matches, #121).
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
    states: dict[int, tuple[User, list[str]]] = {}
    matched: set[str] = set()
    for oid, _email, enabled in accounts:
        user = by_oid.get(oid)
        if user is None or user.company_id != company_id:
            continue
        matched.add(oid)
        states.setdefault(user.id, (user, []))[1].append(STATE_ENABLED if enabled else STATE_DISABLED)
    missing_users: dict[int, User] = {}
    for oid, user in by_oid.items():
        if user.company_id == company_id and oid not in matched and oid not in listed_oids:
            missing_users[user.id] = user
    if missing_users:
        # #117: count linked people in this tenant/company not already not_found so already-gone accounts
        # cannot inflate the floor (same rule as source_presence.retire_limit).
        active_linked = {
            user.id
            for user in by_oid.values()
            if user.company_id == company_id and user.entra_account_state != STATE_NOT_FOUND
        }
        limit = max(MISSING_FLOOR, int(len(active_linked) * MISSING_SHARE))
        newly_not_found = sum(
            1
            for uid, user in missing_users.items()
            if user.entra_account_state != STATE_NOT_FOUND
            and STATE_DISABLED not in (states[uid][1] if uid in states else ())
        )
        if newly_not_found > limit:
            changes.short_listing = True
            changes.not_found_held = newly_not_found
            changes.not_found_limit = limit
            audit.record(
                db,
                actor,
                "leavers_held",
                "settings",
                None,
                f"Held leaver updates for tenant {tenant}: {newly_not_found} of {len(active_linked)} linked people "
                f"were missing (above the {limit} limit)",
            )
        else:
            for user in missing_users.values():
                states.setdefault(user.id, (user, []))[1].append(STATE_NOT_FOUND)
    for user, found in states.values():
        if any(s != STATE_NOT_FOUND for s in found):
            changes.read += 1
        # The worst of the person's accounts: one disabled or gone is enough to look at them (design call 16).
        worst = min(found, key=WORST.index)
        # #117: on a truncated listing, never clear an existing leaver whose other linked account was omitted.
        if (changes.short_listing and user.id in missing_users and worst == STATE_ENABLED
                and user.entra_account_state in LEAVER_STATES):
            continue
        _set_state(db, user, worst, now, actor, changes)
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
        if row.user_id is None or row.asset is None:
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
