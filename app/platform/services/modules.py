"""Optional modules (3.10.0, issue #520 Slice 1A): workflows an organisation can switch off when a specialist tool runs them.

Assizio is a system of context, not of depth. Where Freshservice runs requests and contracts, or nobody lends
hardware or counts stock, these workflows only compete with the tools that own them. Each one can be turned off in
Settings, Modules and modes. Turning one off hides its navigation, its "start something" entries and its buttons, and
its routes answer 404 (pages) or 403 (changes). Nothing is deleted: turning it back on shows every record again.

Whether a module is on is decided in this order:

1. the admin's choice, when one was saved (``app_settings`` key ``modules``, one boolean per module);
2. on, when the module already holds records, so an upgrade never hides work in progress;
3. off, when an active connection's capability manifest says it runs that work (``supersedes_modules`` on the
   connector class, app/connectors/base.py ConnectorCapabilities, 3.10.0 Slice 1B): Freshservice declares software
   requests, and manual contracts while its contract sync is on. No vendor is named here;
4. the module's own default: on for manual contracts and software requests, off for check-outs, stock-takes, repairs,
   stockrooms and business services (3.13.0).

No migration: the choices live in ``app_settings`` and steps 2 and 3 are worked out when read, in one statement,
once per request (cached on the session until a choice changes).
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.models import User
from app.platform.services import app_settings

SETTINGS_KEY = "modules"
_CACHE_KEY = "assizio_modules"

# Why each module is on or off, for the settings page.
SOURCE_ADMIN = "admin"
SOURCE_RECORDS = "records"
SOURCE_CONNECTOR = "connector"
SOURCE_DEFAULT = "default"

DISABLED_MESSAGE = "This module is turned off. An admin can turn it on in Settings, Modules and modes."


@dataclass(frozen=True)
class Module:
    key: str
    label: str
    purpose: str  # one line: what the module does
    advice: str  # one line: when to turn it on or off
    default: bool  # on or off when nothing else decides
    records: bool = True  # whether holding records keeps it on (step 2)
    entitlement: str = ""  # #957: commercial module required, or "" for Core


MODULES: dict[str, Module] = {
    "manual_contracts": Module(
        "manual_contracts", "Manual contracts", "Add and edit contracts by hand in the register.",
        "Recommended off once contracts sync from Freshservice. Turn it on for a mix of synced and manual contracts.",
        default=True, records=False),
    "software_requests": Module(
        "software_requests", "Software requests", "Record software requests and the decisions made on them.",
        "Recommended off when Freshservice runs software requests, unless you record its decisions here.",
        default=True),
    "checkouts": Module(
        "checkouts", "Check-outs", "Lend hardware to people and record its return.",
        "Turn on if you lend laptops or other devices and want the loans in the register.",
        default=False),
    "stocktakes": Module(
        "stocktakes", "Stock-takes", "Count the hardware on site against the register.",
        "Turn on if you count physical stock and want the counts in the register.",
        default=False),
    # 3.13.0 (#201 End-to-end lifecycle workflows): repairs and stockrooms are modules, off until used, as check-outs
    # and stock-takes are. Loans are part of check-outs.
    "repairs": Module(
        "repairs", "Repairs", "Record repairs and RMAs: the fault, the vendor, the dates, the cost and the outcome.",
        "Turn on if devices go away for repair and you want the repairs in the register.",
        default=False),
    "stockrooms": Module(
        "stockrooms", "Stockrooms", "Keep spares in stockrooms, see what is in stock where and set minimum levels.",
        "Turn on if you hold spare or unissued hardware and want to know when it runs low.",
        default=False),
    # 3.13.0 (#186 Business service views).
    "business_services": Module(
        "business_services", "Business services",
        "Group applications, assets, suppliers and contracts into the business services they support.",
        "Turn on to see which services a failure or change affects, with their recovery objectives.",
        default=False, entitlement="intelligence"),
}

@dataclass(frozen=True)
class State:
    key: str
    enabled: bool
    source: str  # SOURCE_*
    managed_by: str = ""  # the connector running this work, when one is connected (shown even if overridden)


def _facts(db: Session) -> dict:
    """The saved choices, which modules hold records and every connection's kind and settings, in one statement; then
    the modules the active connections supersede, from their capability manifests."""
    from app.connectors import registry
    from app.models import (AppSetting, AssetCheckout, AssetRepair, BusinessService, Integration, Location,
                            SoftwareRequest, StockTake)
    from app.platform.services import access

    connection = func.json_build_array(Integration.kind, Integration.settings, Integration.enabled,
                                       Integration.secrets_encrypted.isnot(None))
    with access.unlimited(db):
        row = db.execute(select(
            select(AppSetting.value).where(AppSetting.key == SETTINGS_KEY).scalar_subquery().label("choices"),
            exists().where(SoftwareRequest.id.isnot(None)).label("software_requests"),
            exists().where(AssetCheckout.id.isnot(None)).label("checkouts"),
            exists().where(StockTake.id.isnot(None)).label("stocktakes"),
            exists().where(AssetRepair.id.isnot(None)).label("repairs"),
            exists().where(Location.is_stockroom.is_(True)).label("stockrooms"),
            exists().where(BusinessService.id.isnot(None)).label("business_services"),
            select(func.json_agg(connection)).scalar_subquery().label("connections"),
        )).one()
    facts = dict(row._mapping)
    choices = facts.pop("choices")
    facts["choices"] = choices if isinstance(choices, dict) else {}
    connections = [tuple(item) for item in facts.pop("connections") or () if isinstance(item, list) and len(item) == 4]
    facts["superseded"] = registry.superseded_modules(connections)
    return facts


def resolve(facts: dict) -> dict[str, State]:
    """Every module's state from the facts _facts() reads (kept apart so the rules can be tested without a database).
    ``facts["superseded"]`` maps a module key to the label of the connector that runs it."""
    choices = facts.get("choices") or {}
    superseded = facts.get("superseded") or {}
    out: dict[str, State] = {}
    for key, module in MODULES.items():
        managed = superseded.get(key, "")
        choice = choices.get(key)
        if isinstance(choice, bool):
            out[key] = State(key, choice, SOURCE_ADMIN, managed)
        elif module.records and facts.get(key):
            out[key] = State(key, True, SOURCE_RECORDS, managed)
        elif managed:
            out[key] = State(key, False, SOURCE_CONNECTOR, managed)
        else:
            out[key] = State(key, module.default, SOURCE_DEFAULT, managed)
    return out


def states(db: Session) -> dict[str, State]:
    """Every module's state, read once per session until a choice changes."""
    cached = db.info.get(_CACHE_KEY)
    if cached is None:
        cached = resolve(_facts(db))
        db.info[_CACHE_KEY] = cached
    return cached


def enabled(db: Session, key: str) -> bool:
    if key not in MODULES:
        raise KeyError(key)
    return states(db)[key].enabled


def enabled_keys(db: Session) -> frozenset[str]:
    return frozenset(key for key, state in states(db).items() if state.enabled)


def save(db: Session, chosen: dict[str, bool], actor: str) -> bool:
    """Save the admin's choice for every module (audited by app_settings). Flushes; the caller commits."""
    value = {key: bool(chosen.get(key)) for key in MODULES}
    changed = app_settings.set(db, SETTINGS_KEY, value, actor, "Changed the modules and modes")
    db.info.pop(_CACHE_KEY, None)
    return changed


def forget(db: Session) -> None:
    """Drop the cached states (after something they depend on changed in this session, such as a new record)."""
    db.info.pop(_CACHE_KEY, None)


def require(key: str):
    """Route dependency: 404 for a page and 403 for a change while the module is off. It runs after sign-in, so a
    signed-out visitor still goes to the sign-in page."""
    from app import security  # imported here: app.security is loaded by the time routes are built

    if key not in MODULES:
        raise KeyError(key)

    def _guard(request: Request, user: User = Depends(security.current_user)) -> None:  # noqa: ARG001
        if not enabled(request.state.db, key):
            code = status.HTTP_404_NOT_FOUND if request.method in ("GET", "HEAD") else status.HTTP_403_FORBIDDEN
            raise HTTPException(code, DISABLED_MESSAGE)

    _guard.module = key  # type: ignore[attr-defined]
    return _guard
