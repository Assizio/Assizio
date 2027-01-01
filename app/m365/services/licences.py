"""Licences from Microsoft 365 (2.38.0, FINAL; trimmed in 3.6.0 by issue #418): the import, matching holders to
people, and leavers who still hold a licence. A read-only view of who holds which licence.

Rules (2 Dec 2026, issue #77; trimmed 7 and 8 Dec 2026, issue #418; docs/M365-LICENCES-SPEC.md):
- One tenant: the one the People import reads, with its app registration (services/teams.directory_config).
- The import reads products (GET /subscribedSkus, for their names) and accounts with their licences (GET /users,
  assignedLicenses) in full before writing anything. An error from Microsoft, or an empty list of either, changes
  nothing; the last import's status says why. One import at a time under ADVISORY_LOCK_ID; the button and
  ``python -m app.cli licence-import`` share it. Since 3.6.0 it no longer reads subscriptions, and stores no counts.
- Products are kept (marked gone when no longer listed); holders are a snapshot that each complete import replaces.
- Matching a holder to a register person: by Entra identity (tenant and object id) first, then by email (mail, else
  user principal name) for a person with no Entra identity; never a person linked to another identity; a guest by
  identity only. Unmatched holders are kept with Graph's name and address.
- Leavers who still hold a licence, among products still listed: an account Entra lists as switched off, or a
  matched person who counts as a leaver in the register (services/leavers.reason). Sign-in activity is not used.
- Removed in 3.6.0 (#418): prices and the prices setting, costs, licences to reclaim and their CSV, bought and
  assigned counts, subscriptions and renewal dates. Their columns and tables stay declared until the release after
  3.6.0 drops them.
Functions flush and never commit; the caller commits. Reads are a fixed number of statements.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session, joinedload

from app.connectors.completeness import incomplete
from app.connectors import entra
from app.connectors.base import ConnectorError, HttpClient
from app.ids import parse_id
from app.models import AppSetting, LicenceHolder, LicenceProduct, User, utcnow
from app.platform.services import app_settings, audit
from app.register.services import entra_states as leavers
from app.collaboration.services import notify_sources
from app.register.services import people_links, teams  # #268

from app.platform.services.lock_ids import LICENCE_IMPORT_LOCK_ID as ADVISORY_LOCK_ID  # noqa: E402  (registry, #411)
LAST_IMPORT_KEY = "licences.last_import"
PRODUCTS_FILE = Path(__file__).resolve().parents[2] / "data" / "m365_products.json"

REASON_SWITCHED_OFF = "switched_off"
REASON_NOT_FOUND = "not_found"
REASON_REGISTER_INACTIVE = "register_inactive"
REASON_LABELS = {
    REASON_SWITCHED_OFF: "Entra account switched off",
    REASON_NOT_FOUND: "Entra account not found in the last people import",
    REASON_REGISTER_INACTIVE: "Deactivated in this register",
}


# ------------------------------------------------------------------ product names
@lru_cache(maxsize=1)
def _catalogue() -> tuple[dict[str, str], dict[str, str], str]:
    """(GUID to name, part number to name, the source's date) from the built-in table."""
    try:
        data = json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, ""
    by_guid: dict[str, str] = {}
    by_part: dict[str, str] = {}
    for guid, (name, part) in (data.get("products") or {}).items():
        by_guid[guid.lower()] = name
        by_part.setdefault(part.upper(), name)
    return by_guid, by_part, str(data.get("updated") or "")


def product_name(sku_id: str, part: str) -> str:
    """The product's name in Microsoft's portals from the built-in table, or "" when it is not there."""
    by_guid, by_part, _ = _catalogue()
    return by_guid.get((sku_id or "").lower()) or by_part.get((part or "").upper(), "")


def label(product: LicenceProduct) -> str:
    """What a product is called on every page: its name, else its part number."""
    return product.product_name or product.sku_part_number or product.sku_id


# ------------------------------------------------------------------ parsing Graph's answers
def _text(value: Any, limit: int) -> str:
    return teams.clean(value, limit) if isinstance(value, str) else ""


@dataclass
class _Sku:
    sku_id: str
    part: str
    applies_to: str
    capability: str


@dataclass
class _Account:
    oid: str
    email: str
    name: str
    guest: bool
    enabled: bool
    licences: dict[str, bool]  # sku id -> held only through groups


def _parse_skus(items: list[dict]) -> tuple[dict[str, _Sku], int]:
    out, bad = {}, 0
    for item in items:
        sku_id = entra.guid(item.get("skuId"))
        if not sku_id:
            bad += 1
            continue
        out[sku_id] = _Sku(sku_id, _text(item.get("skuPartNumber"), 120), _text(item.get("appliesTo"), 20),
                           _text(item.get("capabilityStatus"), 20))
    return out, bad


class _IncompleteAssignments(ValueError):
    """The tenant's holder snapshot cannot be replaced safely."""


def _parse_accounts(items: list[dict]) -> tuple[list[_Account], int]:
    out, bad = [], 0
    for item in items:
        oid = entra.object_id(item.get("id"))
        if not oid:
            bad += 1
            continue
        # Only an explicit, complete list can confirm that an assignment has gone.
        assigned = item.get("assignedLicenses")
        if (not isinstance(assigned, list) or "assignedLicenses@odata.nextLink" in item
                or type(item.get("assignedLicenses@odata.count", 0)) is not int
                or item.get("assignedLicenses@odata.count", len(assigned)) != len(assigned)):
            raise _IncompleteAssignments
        held: dict[str, bool] = {}
        for lic in assigned:
            sku = entra.guid(lic.get("skuId")) if isinstance(lic, dict) else None
            if not sku or incomplete(lic):
                raise _IncompleteAssignments
            held[sku] = False
        if held:
            states = [s for s in item.get("licenseAssignmentStates") or [] if isinstance(s, dict)]
            for sku in held:
                mine = [s for s in states if entra.guid(s.get("skuId")) == sku]
                # Through a group only when every assignment of this product names a group (a direct one too
                # means removing the group alone would not free it).
                held[sku] = bool(mine) and all(entra.guid(s.get("assignedByGroup")) for s in mine)
        email = teams.email_of(item.get("mail")) or teams.email_of(item.get("userPrincipalName"))
        out.append(_Account(oid, email, _text(item.get("displayName"), 200), str(item.get("userType") or "") == "Guest",
                            item.get("accountEnabled") is not False, held))
    return out, bad


# ------------------------------------------------------------------ the import
@dataclass
class ImportResult:
    ok: bool
    message: str
    products: int = 0
    gone: int = 0
    holders: int = 0
    matched: int = 0


def _scrub(message: str, secret: str) -> str:
    return message.replace(secret, "[secret]") if secret else message


def _finish(db: Session, result: ImportResult, actor: str,
            owners: dict[str, int] | None = None) -> ImportResult:
    row = db.get(AppSetting, LAST_IMPORT_KEY) or AppSetting(key=LAST_IMPORT_KEY)
    now = utcnow()
    row.value = {"at": now.isoformat(timespec="seconds"), "ok": result.ok, "message": result.message[:1000],
                 "tenant_companies": owners or {}}
    row.updated_at, row.updated_by = now, actor[:254]
    db.add(row)
    db.flush()
    # #268 (Task X4): a failure tells the Admins; an applied import checks the service desk sends
    notify_sources.import_finished(db, result.ok, actor)
    return result


def last_import(db: Session) -> dict | None:
    value = app_settings.get(db, LAST_IMPORT_KEY)
    return value if isinstance(value, dict) else None


def tenant(db: Session) -> str:
    """The tenant the People import reads; "" before it is set."""
    return teams.directory_config(db).tenant_id


def tenants(db: Session) -> list[str]:
    """Every tenant licences come from (2.47.0): the People import's and every other tenant listed for a company.
    Before the People import is set up, [""] as tenant(db) gave before (pages list nothing then)."""
    return teams.import_tenants(db) or [tenant(db)]


def _match(db: Session, tenant_id: str, accounts: list[_Account]) -> dict[str, int]:
    """Entra object id -> register person id, by identity, then (members only) by email for people with none."""
    from app.platform.services.companies import tenant_company

    company_id = tenant_company(db, tenant_id)
    oids = [a.oid for a in accounts]
    linked = people_links.people_by_oid(db, tenant_id, oids) if oids else {}
    emails = {a.email for a in accounts if a.email and not a.guest and a.oid not in linked}
    by_email = {u.email.lower(): u.id for u in db.query(User).filter(
        User.company_id == company_id, func.lower(User.email).in_(emails),
        people_links.no_identity()).all()} if emails else {}
    out = {oid: person.id for oid, person in linked.items() if person.company_id == company_id}
    for account in accounts:
        if account.oid not in linked and not account.guest and account.email in by_email:
            out[account.oid] = by_email[account.email]
    return out


def import_licences(db: Session, encryption_key: str, actor: str,
                    client_factory: Callable[[], HttpClient] = HttpClient, now: datetime | None = None) -> ImportResult:
    """Read each tenant's licences and replace its stored picture (2.47.0: every listed tenant in turn, each applied
    only when read in full; a tenant that failed is named and keeps its last picture). Flushes."""
    if not db.execute(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": ADVISORY_LOCK_ID}).scalar():
        return ImportResult(True, "Another licence import is running; nothing done.")
    config = teams.directory_config(db)
    if not (config.tenant_id and config.client_id and config.has_secret):
        return _finish(db, ImportResult(False, "Set up the People import's Entra connection first (tenant ID, client "
                                               "ID and client secret)."), actor)
    total, messages, outcomes = ImportResult(False, ""), [], []
    tenants = teams.import_tenants(db)
    owners = teams.import_tenant_companies(db, tenants)
    for tenant_id in tenants:
        one = _import_tenant(db, encryption_key, actor, client_factory, config, tenant_id, now, owners.get(tenant_id))
        messages.append(teams.tenant_message(tenant_id, config.tenant_id, one.message))
        outcomes.append(one.ok)
        if one.ok:
            for name in ("products", "gone", "holders", "matched"):
                setattr(total, name, getattr(total, name) + getattr(one, name))
    _auto_links(db)  # 3.11.0 (#521 Slice 2B): the graph rules this import feeds, never fatal
    total.ok = bool(outcomes) and all(outcomes)
    total.message = " ".join(messages)[:2000]
    done = _finish(db, total, actor, owners)
    _offboarding_after(db, done, now or utcnow(), owners)
    return done


def _offboarding_after(db: Session, result: ImportResult, synced_at: datetime, owners: dict[str, int]) -> None:
    """Wave 22 (Item 31): notify closed-loop offboarding sync verification after M365 licences import."""
    import logging
    from app.platform import extensions

    after = extensions.load().capability("offboarding.after_sync")
    if not callable(after):
        return
    try:
        for cid in sorted(set(owners.values())):
            with db.begin_nested():
                after(
                    db,
                    source="m365_licences",
                    run_id=f"licences-{synced_at.strftime('%Y%m%d%H%M%S')}",
                    synced_at=synced_at,
                    sync_ok=bool(result.ok),
                    company_id=cid,
                    imported_tenants=frozenset(t for t, owner in owners.items() if owner == cid),
                    incomplete_reason="" if result.ok else "licence import did not complete cleanly",
                )
    except Exception as exc:  # noqa: BLE001 - never break licence import
        logging.getLogger(__name__).warning(
            "Offboarding sync verification after licence import failed (%s)", type(exc).__name__
        )


def _import_tenant(db: Session, encryption_key: str, actor: str, client_factory: Callable[[], HttpClient],
                   config, tenant_id: str, now: datetime | None, owner: int | None) -> ImportResult:
    """One tenant's licences, read in full and then applied; nothing changes for it on any failure."""
    secret = ""
    try:
        secret = teams.directory_secret(db, encryption_key)
        with client_factory() as http:
            raw_skus, raw_users = entra.list_licences(http, tenant_id, config.client_id, secret)
    except ConnectorError as exc:
        return ImportResult(False, _scrub(str(exc), secret)[:500] + " Nothing was changed.")
    except Exception as exc:  # noqa: BLE001 - never let a vendor failure leak details
        return ImportResult(False, f"The licence listing failed ({type(exc).__name__}). Nothing was changed.")
    if owner is None or teams.directory_company(db, tenant_id) != owner:
        return ImportResult(False, "The tenant's company changed during the read. Run the import again.")
    empty = [name for name, rows in (("products", raw_skus), ("accounts", raw_users)) if not rows]
    if empty:
        return ImportResult(False, f"Microsoft 365 listed no {' or '.join(empty)}, so nothing was changed.")
    skus, bad_skus = _parse_skus(raw_skus)
    try:
        accounts, bad_accounts = _parse_accounts(raw_users)
    except _IncompleteAssignments:
        return ImportResult(False, "Microsoft 365 returned incomplete licence assignments. Nothing was changed.")
    if not skus or not accounts:
        return ImportResult(False, "Microsoft 365's answer held no usable products or accounts, so nothing was "
                                   "changed.")
    if len({a.oid for a in accounts}) != len(accounts) or len(skus) + bad_skus != len(raw_skus):
        return ImportResult(False, "Microsoft 365 repeated a product or account. Nothing was changed.")
    if bad_accounts or bad_skus:
        # Unidentified rows can still be skipped when no existing holding would disappear.
        confirmed = {(a.oid, sku) for a in accounts for sku in a.licences if sku in skus}
        previous = (db.query(LicenceHolder.entra_object_id, LicenceProduct.sku_id)
                    .join(LicenceProduct, LicenceProduct.id == LicenceHolder.product_id)
                    .filter(LicenceProduct.tenant_id == tenant_id))
        if any(pair not in confirmed for pair in previous):
            return ImportResult(False, "Microsoft 365 returned incomplete licence assignments. Nothing was changed.")
    now = now or utcnow()
    result = ImportResult(True, "")

    # Products: kept and updated; those no longer listed are marked gone.
    existing = {p.sku_id: p for p in db.query(LicenceProduct).filter(LicenceProduct.tenant_id == tenant_id).all()}
    # The two listings can disagree during a change. A repeated import can confirm the removal.
    missing = existing.keys() - skus.keys()
    if any(missing.intersection(a.licences) for a in accounts):
        return ImportResult(False, "An assigned licence was missing from the product list. Nothing was changed.")
    for sku in skus.values():
        product = existing.get(sku.sku_id)
        if product is None:
            product = LicenceProduct(tenant_id=tenant_id, sku_id=sku.sku_id, first_seen_at=now)
            db.add(product)
            existing[sku.sku_id] = product
        product.sku_part_number, product.applies_to, product.capability_status = sku.part, sku.applies_to, sku.capability
        product.product_name = product_name(sku.sku_id, sku.part)[:200]
        # #418: bought, assigned, suspended, warning, locked_out, price and currency are no longer written.
        product.last_seen_at, product.gone_at = now, None
    for sku_id, product in existing.items():
        if sku_id not in skus and product.gone_at is None:
            product.gone_at = now
            result.gone += 1
    db.flush()
    result.products = len(skus)

    # #418: subscriptions (GET /directory/subscriptions) are no longer read or stored.

    # Holders: a snapshot, each matched to a register person where one fits.
    people = _match(db, tenant_id, accounts)
    product_ids = {p.id for p in existing.values()}
    current = {(h.product_id, h.entra_object_id): h for h in
               db.query(LicenceHolder).filter(LicenceHolder.product_id.in_(product_ids)).all()} if product_ids else {}
    wanted: set[tuple[int, str]] = set()
    for account in accounts:
        for sku_id, via_group in account.licences.items():
            product = existing.get(sku_id)
            if product is None or sku_id not in skus:
                continue  # a licence of a product Microsoft did not list: nothing to attach it to
            key = (product.id, account.oid)
            wanted.add(key)
            holder = current.get(key)
            if holder is None:
                holder = LicenceHolder(product_id=product.id, entra_object_id=account.oid, first_seen_at=now)
                db.add(holder)
                current[key] = holder
            holder.display_name, holder.email = account.name, account.email
            holder.is_guest, holder.account_enabled, holder.via_group = account.guest, account.enabled, via_group
            holder.user_id = people.get(account.oid)
    for key, holder in current.items():
        if key not in wanted:
            db.delete(holder)
    db.flush()
    result.holders = len(wanted)
    result.matched = sum(1 for key in wanted if current[key].user_id is not None)
    skipped = (f" Skipped {bad_skus} products and {bad_accounts} accounts without a usable id."
               if bad_skus or bad_accounts else "")
    result.message = (f"Read {len(skus)} products and {len(accounts)} accounts: "
                      f"{result.holders} licences held, {result.matched} by people in the register."
                      + (f" {result.gone} products are no longer listed." if result.gone else "") + skipped)
    audit.record(db, actor, "import", "licences", None,
                 teams.tenant_message(tenant_id, config.tenant_id, result.message)[:500])
    return result


# ------------------------------------------------------------------ reading
def products(db: Session) -> list[LicenceProduct]:
    """Every listed tenant's products, listed ones first, by name. One statement."""
    tenant_ids = tenants(db)
    if not any(tenant_ids):
        return []
    rows = db.query(LicenceProduct).filter(LicenceProduct.tenant_id.in_(tenant_ids)).all()
    return sorted(rows, key=lambda p: (p.gone_at is not None, label(p).lower(), p.id))


def product(db: Session, raw_id: object) -> LicenceProduct | None:
    ident = parse_id(str(raw_id)) if raw_id is not None else None
    found = db.get(LicenceProduct, ident) if ident is not None else None
    return found if found is not None and found.tenant_id in tenants(db) else None


def holders(db: Session, item: LicenceProduct) -> list[LicenceHolder]:
    return (db.query(LicenceHolder).options(joinedload(LicenceHolder.user))
            .filter(LicenceHolder.product_id == item.id)
            .order_by(func.lower(LicenceHolder.display_name), LicenceHolder.email, LicenceHolder.id).all())


def holder_reason(holder: LicenceHolder) -> str | None:
    """Why ``holder`` counts as a leaver (a REASON_LABELS key), or None."""
    if not holder.account_enabled:
        return REASON_SWITCHED_OFF
    why = leavers.reason(holder.user) if holder.user is not None else None
    if why is None:
        return None
    return {leavers.REASON_ENTRA_DISABLED: REASON_SWITCHED_OFF, leavers.REASON_ENTRA_NOT_FOUND: REASON_NOT_FOUND,
            leavers.REASON_REGISTER_INACTIVE: REASON_REGISTER_INACTIVE}.get(why)


@dataclass
class LeaverLicence:
    holder: LicenceHolder
    product: LicenceProduct
    reason: str

    @property
    def reason_label(self) -> str:
        return REASON_LABELS[self.reason]


def leaver_licences(db: Session, items=None, company_id=None) -> list[LeaverLicence]:
    """Every licence of a still-listed product held by a leaver, by product, name and address. Two statements."""
    by_id = {p.id: p for p in (products(db) if items is None else items) if p.gone_at is None}
    if not by_id:
        return []
    rows = (db.query(LicenceHolder).outerjoin(User, User.id == LicenceHolder.user_id)
            .options(joinedload(LicenceHolder.user))
            .filter(LicenceHolder.product_id.in_(list(by_id)),
                    or_(LicenceHolder.user_id.is_(None), User.company_id == company_id) if company_id else True,
                    or_(LicenceHolder.account_enabled.is_(False),
                        and_(LicenceHolder.user_id.isnot(None), leavers.leaver_clause())))
            .all())
    out = []
    for holder in rows:
        why = holder_reason(holder)
        if why is not None:
            out.append(LeaverLicence(holder, by_id[holder.product_id], why))
    out.sort(key=lambda r: (label(r.product).lower(), r.holder.display_name.lower(), r.holder.email))
    return out


def _auto_links(db: Session) -> None:
    """3.11.0 (#521 Slice 2B): re-run the auto-link rules this import feeds (app/connectors/services/link_rules.py).
    Each rule runs in a savepoint and a failure is logged, never raised, so the import's result stands."""
    from app.platform import extensions

    after = extensions.load().capability("links.after_event")
    if callable(after):
        after(db, "licences")
