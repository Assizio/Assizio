"""The sidebar navigation (Aurora shell, 2.24.0): groups, items, who sees them and the count badges.

The labels and order follow docs/DESIGN.md section 7 and DDR-008. Each item names the `nav` keys passed by
routes to render(). The panel, tabs, path and search all use the destinations admitted by for_user.

Locations and the audit log sit under Settings for admins, as the spec lists them. For viewers and editors
Locations appears under Inventory, and for editors the audit log appears under Intelligence, so nobody loses a page
they could reach. The audit log needs the Editor level; the old sidebar listed it for viewers too, who got a
403 (fixed in 2.32.0).

Settings items that cover more than one page also carry `tabs`: the page head shows them as tabs so every
settings page stays one click away.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.register.services import areas as asset_areas

log = logging.getLogger("assizio.nav")

EDITORS = ("editor", "admin")
ADMINS = ("admin",)


# DESIGN.md section 7. Remits describe tasks, never access or what the shell should render.
Kind = Literal["record-list", "report", "policy", "configuration", "ingestion"]
REMITS = {
    "home": "See an overview and personal items or start permitted register tasks.",
    "inventory": "Find and maintain records and follow up operational work such as moves and returns.",
    "graph": "Explore dependencies and assess the impact of changes.",
    "governance": "Investigate differences, confirm ownership and review exceptions. "
                  "Eligible admins register services and match software evidence.",
    "intelligence": "Build reports, compare trends and export the register.",
    "requests": "Submit and track software requests.",
    "settings": "Administer the organisation and its register by category.",
    "help": "Read guidance and updates, report problems and request features.",
    "account": "Manage personal account settings, theme and density.",
}
SETTINGS_REMITS = {
    "People and access": "Manage sign-in, users, People import, roles, companies, API tokens, service accounts "
                         "and AI assistants.",
    "Data sources": "Register and configure sources, import activity, run or stop collection and syncs, "
                    "check status and manage relationship feeds.",
    "Register set-up": "Define register structure, limits, locations, ownership, check-out, service desk and modules.",
    "Alerts": "Set up email, notifications, alert rules and suggestion settings.",
    "Appearance": "Choose branding and dashboard defaults for the organisation.",
    "System": "Inspect the audit log, all problem reports, backups and usage information.",
}


@dataclass(frozen=True)
class Item:
    label: str
    href: str
    kind: Kind = field(kw_only=True)
    keys: tuple[str, ...] = ()
    roles: tuple[str, ...] | None = None  # None: every signed-in account above Staff
    count: str | None = None  # key into counts()
    tabs: tuple[tuple[str, str, str], ...] = ()  # (label, href, nav key) for the page head
    # 2.51.0 or later (#272, docs/PEOPLE-AREAS-SPEC.md call 14): 1 for an asset area indented under All assets, 2 for a
    # page belonging to an area. DDR-008 adds a direct panel link when the parent is unavailable.
    nest: int = 0
    area: str = ""
    # 3.0.0 (docs/DESIGN.md section 7): the contextual panel's group heading that starts before this item, the
    # settings category an admin item belongs to, and whether the item starts something (a "+" row, not a page).
    heading: str = ""
    category: str = ""
    action: bool = False
    # 3.10.0 (#520): the optional module (app/platform/services/modules.py) the item needs; shown only while it is on.
    module: str = ""
    # Open-Core edition entitlement (#957): "" for Core, or "intelligence" / "identity".
    entitlement: str = ""
    # Optional per-tab entitlement map ((tab_key, entitlement), ...) when a multi-tab item spans editions.
    tab_entitlements: tuple[tuple[str, str], ...] = ()
    # An extension may rename a Core page for what it adds there (#1007): this keeps Core's own label, which the item has
    # while the entitlement is absent. Set by _effective_groups, never by hand.
    core_label: str = ""


# The asset areas under All assets, each followed by the pages that belong to it (#272).
# Commercial area sub-pages (e.g. Microsoft 365, Mailboxes, SharePoint sites) are registered via extensions.
_AREA_PAGES = {
    # 2.38.0: Microsoft 365 licences show who holds what and who has left, so Editors and Admins only.
    "software": (Item("Licences", "/licences", ("licences",), kind="record-list",
                      roles=("editor", "admin"), nest=2, area="software"),),
}
AREA_ITEMS: tuple[Item, ...] = tuple(
    item for key, (label, _categories) in asset_areas.AREAS.items()
    for item in (Item(label, "/software" if key == "software" else f"/assets/area/{key}", (f"area_{key}",),
                      kind="record-list", nest=1, area=key),) + _AREA_PAGES.get(key, ()))


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    icon: str
    items: tuple[Item, ...] = ()
    href: str | None = None  # a group with no items is a plain link
    kind: Kind | None = field(default=None, kw_only=True)  # direct links only
    keys: tuple[str, ...] = ()
    roles: tuple[str, ...] | None = None
    admin: bool = False
    divider_before: bool = False
    count: str | None = None
    extra: dict = field(default_factory=dict)
    short: str = ""  # 3.0.0: the rail's label when the group's own label is too long for it
    module: str = ""  # 3.10.0 (#520): the optional module the group needs, as Item.module
    entitlement: str = ""  # #957: commercial module required for the whole group


# All three reports share the same access rules, including before a source has been configured.
# The items themselves are registered by Assizio Intelligence (ee/intelligence/extension.py).
_MISSING_HREFS = frozenset({
    "/integrations/vcenter/missing",
    "/integrations/configmgr/missing",
    "/integrations/azure/missing",
})


GROUPS: tuple[Group, ...] = (
    # 3.0.0: Home has a panel of its own: the overview, the person's own items and, for editors, what they can start.
    Group("home", "Home", "i-home", items=(
        Item("Overview", "/", ("dashboard",), kind="report"),
        Item("My items", "/my-assets", ("my_assets",), kind="record-list"),
        Item("New asset", "/assets/new", ("asset_new",), kind="record-list", roles=EDITORS,
             heading="Start something", action=True),
        Item("New contract", "/contracts/new", ("contract_new",), kind="record-list", roles=EDITORS, action=True,
             module="manual_contracts"),
        Item("Import a spreadsheet", "/import/assets", ("import_assets",), kind="ingestion",
             roles=EDITORS, action=True),
    )),
    # 3.10.0 (#520): four pillars, Inventory, Graph, Governance and Intelligence, in place of Assets, Contracts, People
    # and Reports. The same pages, regrouped; the optional modules show only while they are on.
    Group("inventory", "Inventory", "i-register", items=(
        Item("All assets", "/assets", ("assets", "import"), kind="record-list"),
        *AREA_ITEMS,
        # 3.10.0 (#520 Slice 1C): the ISO 27001 register of business applications, apart from installed software.
        Item("Business apps", "/business-apps", ("business_apps",), kind="record-list", heading="Applications"),
        Item("People", "/people", ("people",), kind="record-list", heading="People"),
        Item("Teams", "/teams", ("teams",), kind="record-list"),
        Item("Suppliers", "/suppliers", ("suppliers",), kind="record-list", heading="Suppliers and contracts"),
        Item("Contracts", "/contracts", ("contracts",), kind="record-list"),
        Item("Renewals", "/renewals", ("renewals",), kind="report", count="renewals_overdue"),
        Item("Discovered", "/discovered", ("discovered",), kind="record-list", roles=EDITORS, count="discovered",
             heading="Work"),
        # #276: a custom role with "run connectors and imports"; Admins sync from Settings, Connectors.
        Item("Connector syncs", "/connections/sync", ("connector_sync",), kind="ingestion", roles=()),
        Item("Locations", "/locations", ("locations",), kind="record-list", roles=("viewer", "editor")),
        Item("Disposal batches", "/disposals", ("disposals",), kind="record-list"),  # 3.13.0, #204
        Item("Check-outs", "/reports/checkouts", ("checkouts_report",), kind="report", module="checkouts"),
        Item("Repairs", "/repairs", ("repairs",), kind="record-list", module="repairs"),  # 3.13.0 (#205)
        Item("Moves", "/moves", ("moves",), kind="record-list"),  # 3.13.0 (#206): the in-transit list is its filter
        Item("Stock-takes", "/stock-takes", ("stock_takes",), kind="record-list", module="stocktakes"),  # #95
        Item("Stock", "/stock", ("stock",), kind="record-list", module="stockrooms"),  # 3.13.0 #203
    )),
    Group("governance", "Governance", "i-shield", items=(
        Item("Owner confirmations", "/reports/confirmations", ("confirmations_report",), kind="policy"),
        Item("Suggestions", "/suggestions", ("suggestions",), kind="policy"),  # #97
    )),
    Group("intelligence", "Intelligence", "i-pie", items=(
        Item("Export register", "/export/register", ("export",), kind="report"),
        # The audit log needs the Editor level (app/platform/routes/audit.py); 2.32.0 stopped offering viewers a link that
        # answered 403. Admins find it under Settings.
        Item("Audit log", "/audit", ("audit",), kind="report", roles=("editor",)),
    )),
    Group("requests", "Software requests", "i-inbox", href="/requests", kind="record-list", keys=("requests",),
          short="Requests", module="software_requests"),
    Group("settings", "Settings", "i-settings", roles=ADMINS, admin=True, divider_before=True, items=(
        # #270: Register users (sign in to the register) and End users (Staff, My items only) as two tabs.
        # #416: renamed from "Register access"; Sign-in leads, People import sits beside End users.
        Item("People and sign-in", "/admin/sign-in", ("sign_in", "users", "end_users", "people_import"),
             kind="configuration",
             category="People and access", tabs=(
            ("Sign-in", "/admin/sign-in", "sign_in"),
            ("Register users", "/admin/users", "users"),
            ("End users", "/admin/users/end-users", "end_users"),
            ("People import", "/admin/people-import", "people_import"),  # #133: the page is headed the same
        )),
        Item("Connectors", "/integrations",
             ("integrations", "warranty"),
             kind="configuration", category="Data sources", tabs=(
            ("Connectors", "/integrations", "integrations"),
            ("Warranty lookups", "/admin/warranty", "warranty"),  # 2.46.0
        )),
        # #416: the eight tabs of "Email and alerts" are four items, grouped by what an admin is setting up.
        Item("Email and notifications", "/admin/email", ("email", "admin_notifications"), kind="configuration",
             category="Alerts", tabs=(
            ("Email", "/admin/email", "email"),
            ("Notifications", "/admin/notifications", "admin_notifications"),  # #268
        )),
        Item("Alerts", "/admin/suggestions", ("admin_suggestions",),
             kind="policy", category="Alerts", tabs=(
            ("Suggestions", "/admin/suggestions", "admin_suggestions"),  # #97
        )),
        Item("Categories and fields", "/admin/categories", ("categories", "fields"), kind="configuration",
             category="Register set-up", tabs=(
            ("Categories", "/admin/categories", "categories"),
            ("Custom fields", "/admin/fields", "fields"),
        )),
        Item("Classification", "/admin/classification", ("classification",), kind="policy", category="Register set-up"),
        # Assizio Intelligence, when licensed, names it "Tags and limits" (core_label).
        Item("Tags", "/admin/tags", ("tags",), kind="policy", category="Register set-up"),
        Item("Locations", "/locations", ("locations",), kind="record-list", category="Register set-up"),
        Item("Ownership and check-out", "/admin/owner-confirmation", ("owner_confirmation", "checkout_admin"),
             kind="policy",
             category="Register set-up", tabs=(
            ("Owner confirmation", "/admin/owner-confirmation", "owner_confirmation"),
            ("Device check-out", "/admin/checkout", "checkout_admin"),
        )),
        Item("Service desk", "/admin/service-desk", ("service_desk",), kind="configuration",
             category="Register set-up"),  # #266
        Item("Setup mode", "/admin/setup", ("setup_mode",), kind="configuration",
             category="Register set-up"),  # #697
        # 3.10.0 (#520): which optional modules are on (app/platform/services/modules.py); #1050 adds Editions tab.
        Item("Modules and modes", "/admin/modules", ("modules", "editions"), kind="configuration",
             category="Register set-up", tabs=(
            ("Modules and modes", "/admin/modules", "modules"),
            ("Editions and add-ons", "/editions", "editions"),
        )),
        Item("Branding", "/admin/branding", ("branding",), kind="configuration", category="Appearance"),
        Item("Home dashboard", "/admin/dashboard", ("admin_dashboard",), kind="configuration",
             category="Appearance"),  # 2.48.0: the organisation's default
        Item("API tokens", "/admin/tokens", ("tokens",), kind="record-list", category="People and access"),
        Item("Audit log", "/audit", ("audit",), kind="report", category="System"),
        # 2.36.0: every problem report and feature request with support's replies, read only.
        Item("Problem reports", "/admin/problem-reports", ("problem_reports",), kind="record-list", category="System"),
        # 2.51.0: when the last backups ran, and what usage information is recorded (docs/HOSTED-SERVICE-SPEC.md).
        Item("Backups and usage", "/admin/backups", ("backups", "telemetry_notice"), kind="report",
             category="System", tabs=(
            ("Backups", "/admin/backups", "backups"),
            ("Usage information", "/admin/telemetry", "telemetry_notice"),
        )),
    )),
    # 2.35.0: Help holds What's new and the roadmap too, for every signed-in account; 2.36.0 adds reporting a
    # problem, the person's own reports and the organisation's feature requests.
    Group("help", "Help", "i-help", items=(
        Item("Help and guidance", "/help", ("help",), kind="report"),
        Item("What's new", "/whats-new", ("whats_new",), kind="report"),
        Item("Roadmap", "/roadmap", ("roadmap",), kind="report"),
        Item("Report a problem", "/report", ("report",), kind="record-list"),
        Item("My reports", "/my-reports", ("my_reports",), kind="record-list"),
        Item("Feature requests", "/feature-requests", ("feature_requests",), kind="record-list"),
    )),
)

# Staff accounts (2.20.0) see only their own page, help and their account, plus What's new and the roadmap
# (2.35.0).
STAFF_LINKS: tuple[tuple[str, str, str, str], ...] = (
    ("My items", "/my-assets", "my_assets", "i-bag"),
    ("Help and guidance", "/help", "help", "i-help"),
    ("What's new", "/whats-new", "whats_new", "i-info"),
    ("Roadmap", "/roadmap", "roadmap", "i-planet"),
    ("Report a problem", "/report", "report", "i-inbox"),
    ("My reports", "/my-reports", "my_reports", "i-file"),
    ("Feature requests", "/feature-requests", "feature_requests", "i-orgs"),
    ("Account", "/account", "account", "i-key"),
)

STAFF_PAGES = frozenset(href for _label, href, _key, _icon in STAFF_LINKS) | {"/"}  # open to everyone signed in

# Count badges take the status of what they count (DESIGN.md section 3): info for work waiting on
# someone, warn for overdue.
COUNT_TONES = {"discovered": "info", "renewals_overdue": "warn"}
COUNT_LABELS = {"discovered": "waiting to be triaged", "renewals_overdue": "overdue"}


def _visible(roles: tuple[str, ...] | None, role: str) -> bool:
    return role != "staff" and (roles is None or role in roles)


# 2.47.0 (docs/TENANTS-ROLES-SPEC.md design call 12): a custom role sees an item when app/platform/services/permissions.py lets it
# open the item's page. The built-in minimum of the pages Editors alone open, so the rule asks for the same level the
# route does (tests/test_custom_role_nav.py checks these against the routes' own gates).
EDITOR_PAGES = frozenset({
    "/assets/new", "/contracts/new", "/import/assets", "/discovered", "/licences", "/directory", "/sharepoint",
    "/mailboxes", "/reports/leavers", "/audit",
}) | _MISSING_HREFS


def _minimum(href: str) -> str:
    if href in STAFF_PAGES:
        return "staff"
    return "editor" if href in EDITOR_PAGES else "viewer"


_ASSET_REPORT_HREFS = frozenset({
    "/reports/coverage",
    "/reports/coverage-gaps",
    "/reports/coverage-policies",
    "/reports/software",
    "/reports/confirmations",
    "/reports/checkouts",
    "/repairs",
    "/moves",
    "/reports/service-gaps",
}) | _MISSING_HREFS
# 3.10.0 (#520): the explorer's start page searches assets and people, each kept to what the reader may see.
_EXPLORER_HREF = "/explore"


def _custom_sees(grants, href: str) -> bool:
    from app.platform.services import permissions

    if grants is None:
        return False
    if not permissions.allows(grants, "GET", href, _minimum(href)):
        return False
    if href in _ASSET_REPORT_HREFS:
        return grants.can("assets", "view")
    if href == "/reports/leavers":
        return grants.can("people", "view")
    if href == _EXPLORER_HREF:
        return grants.can("assets", "view") or grants.can("people", "view")
    if href == "/reports/query":
        return any(grants.can(area, "view") for area in ("assets", "people", "contracts", "suppliers"))
    if href in ("/reports/builder", "/reports/trends"):
        return any(grants.can(area, "view") for area in permissions.AREAS)
    return True


# The spreadsheet and delegated sync routes also reject readers limited by tag.
UNLIMITED_ONLY_KEYS = frozenset({
    "audit", "relationship_evidence", "mailbox_settings", "import_assets", "connector_sync",
    "software_evidence", "software_sources",
})


def _allowed_tabs(item: Item, entitlements: frozenset[str] | None) -> tuple[tuple[str, str, str], ...]:
    if not item.tabs or entitlements is None or not item.tab_entitlements:
        return item.tabs
    tab_req = dict(item.tab_entitlements)
    return tuple(tab for tab in item.tabs if not tab_req.get(tab[2]) or tab_req[tab[2]] in entitlements)


def _effective_groups() -> tuple[Group, ...]:
    """Core ``GROUPS`` merged with any commercial nav groups, items, and tabs registered by ``ee``."""
    from app.platform import extensions

    ext = extensions.load()
    ext_groups = ext.nav_groups()
    ext_items = ext.nav_items()
    ext_tabs = ext.nav_tabs()
    if not ext_groups and not ext_items and not ext_tabs:
        return GROUPS

    groups = list(GROUPS)
    for gspec in ext_groups:
        if gspec.after_key is not None:
            idx = next((i + 1 for i, g in enumerate(groups) if g.key == gspec.after_key), len(groups))
            groups.insert(idx, gspec.group)
        else:
            groups.append(gspec.group)

    by_key = {g.key: i for i, g in enumerate(groups)}
    for ispec in ext_items:
        pos = by_key.get(ispec.group_key)
        if pos is None:
            continue
        group = groups[pos]
        items = list(group.items)
        own = next((i for i, it in enumerate(items) if it.href == ispec.item.href and not it.entitlement), None)
        if own is not None:
            items[own] = replace(ispec.item, core_label=items[own].label)
        elif ispec.before_label is not None:
            idx = next((i for i, it in enumerate(items) if it.label == ispec.before_label), len(items))
            items.insert(idx, ispec.item)
        elif ispec.after_label is not None:
            idx = next((i + 1 for i, it in enumerate(items) if it.label == ispec.after_label), len(items))
            items.insert(idx, ispec.item)
        else:
            items.append(ispec.item)
        groups[pos] = replace(group, items=tuple(items))

    for tspec in ext_tabs:
        pos = by_key.get(tspec.group_key)
        if pos is None:
            continue
        group = groups[pos]
        new_items = []
        for it in group.items:
            if it.label == tspec.item_label:
                tab_key = tspec.tab[2]
                tabs_list = list(it.tabs)
                keys_list = list(it.keys)
                if tspec.before_key is not None:
                    tab_idx = next((i for i, t in enumerate(tabs_list) if t[2] == tspec.before_key), len(tabs_list))
                    tabs_list.insert(tab_idx, tspec.tab)
                    if tab_key not in keys_list:
                        key_idx = next((i for i, k in enumerate(keys_list) if k == tspec.before_key), len(keys_list))
                        keys_list.insert(key_idx, tab_key)
                elif tspec.after_key is not None:
                    tab_idx = next((i + 1 for i, t in enumerate(tabs_list) if t[2] == tspec.after_key), len(tabs_list))
                    tabs_list.insert(tab_idx, tspec.tab)
                    if tab_key not in keys_list:
                        key_idx = next((i + 1 for i, k in enumerate(keys_list) if k == tspec.after_key), len(keys_list))
                        keys_list.insert(key_idx, tab_key)
                else:
                    tabs_list.append(tspec.tab)
                    if tab_key not in keys_list:
                        keys_list.append(tab_key)
                new_tab_ents = (
                    (*it.tab_entitlements, (tab_key, tspec.entitlement))
                    if tspec.entitlement
                    else it.tab_entitlements
                )
                new_href = tabs_list[0][1] if tabs_list else it.href
                it = replace(it, href=new_href, keys=tuple(keys_list), tabs=tuple(tabs_list), tab_entitlements=new_tab_ents)
            new_items.append(it)
        groups[pos] = replace(group, items=tuple(new_items))

    return tuple(groups)


all_groups = _effective_groups


PROBLEM_REPORT_KEYS = frozenset({"problem_reports", "report", "my_reports", "feature_requests"})


def for_user(role: str | None, nav: str, limited: bool = False, grants=None,
             areas: list[str] | None = None, modules: frozenset[str] | None = None,
             entitlements: frozenset[str] | None = None,
             problem_reports: bool = True, telemetry_notice: bool = True) -> list[dict]:
    """The groups and items this role sees, with the current group and item marked. ``limited`` (2.44.0) drops the
    pages a person limited by tag is refused. For a custom role (2.47.0) ``grants`` decides each item and group
    link, and a group with nothing left is dropped. ``areas`` (#272) are the asset areas holding something the reader
    may see: the others are left out (None keeps them all). A permitted child keeps an empty parent visible
    or appears directly when the parent is refused. None for ``modules`` keeps all optional modules. None for
    ``entitlements`` (#957) keeps all commercial modules. ``problem_reports`` and ``telemetry_notice`` drop
    hosted-support-only destinations on default self-hosted installs."""
    if not role or role == "staff":
        return []
    if limited and role == "admin":
        role = "editor"  # Same effective role as the request shell, including for direct palette callers.
    custom = role == "custom"
    out: list[dict] = []
    for group in _effective_groups():
        if custom:
            if group.admin:
                continue
        elif not _visible(group.roles, role):
            continue
        if group.module and modules is not None and group.module not in modules:
            continue
        if group.entitlement and entitlements is not None and group.entitlement not in entitlements:
            continue
        allowed = []
        for i in group.items:
            if not problem_reports and not PROBLEM_REPORT_KEYS.isdisjoint(i.keys):
                continue
            if i.module and modules is not None and i.module not in modules:
                continue
            if i.entitlement and entitlements is not None and i.entitlement not in entitlements:
                if not i.core_label:
                    continue
                i = replace(i, label=i.core_label, entitlement="")
            if not (_custom_sees(grants, i.href) if custom else _visible(i.roles, role)):
                continue
            if limited and not UNLIMITED_ONLY_KEYS.isdisjoint(i.keys):
                continue
            tabs = _allowed_tabs(i, entitlements)
            if not telemetry_notice and i.href == "/admin/backups":
                tabs = tuple(tab for tab in tabs if tab[2] != "telemetry_notice")
                i = replace(i, label="Backups", keys=("backups",))
            if i.tabs and not tabs:
                continue
            allowed.append((i, tabs))
        # 3.10.0 / 3.1.0 (Issue 320): an area's own pages are tabs on the area's page, so an area the reader has pages in stays
        # even when it holds no assets: it is the way to those pages.
        with_pages = {"software"} | {i.area for i, _tabs in allowed if i.nest == 2}
        items = []
        for i, tabs in allowed:
            if (i.nest == 1 and areas is not None and i.area not in areas and i.area not in with_pages
                    and nav not in i.keys):
                continue
            href = i.href
            if tabs and href not in {t[1] for t in tabs}:
                href = tabs[0][1]
            visible_keys = {t[2] for t in tabs} if tabs else set(i.keys)
            items.append({
                "label": i.label, "href": href, "current": bool(nav) and nav in visible_keys, "count": i.count,
                "nest": i.nest, "area": i.area, "heading": i.heading, "category": i.category, "action": i.action,
                "tabs": len(tabs), "tab_links": tabs,
            })
        # A refused area cannot stand in for its children in the panel or path menu.
        represented = {i["area"] for i in items if i["nest"] == 1}
        open_areas = {i["area"] for i in items if i["nest"] == 2 and i["current"]}
        for i in items:
            i["shown"] = i["nest"] != 2 or i["area"] not in represented
            i["section"] = i["nest"] == 1 and i["area"] in open_areas
        if not items and not (group.href and (not custom or _custom_sees(grants, group.href))):
            continue
        current = (bool(nav) and nav in group.keys) or any(i["current"] for i in items)
        out.append({
            "key": group.key, "label": group.label, "short": group.short or group.label, "icon": group.icon,
            "href": group.href,
            "items": items, "current": current, "admin": group.admin, "divider_before": group.divider_before,
        })
    return out


def area_tabs(groups: list[dict]) -> list[dict]:
    """3.1.0 (Issue 320): on an asset area's page, or one of the pages belonging to it (Licences, Microsoft 365,
    Mailboxes, SharePoint sites), tabs for the area's list and each of its pages the reader may open. Built from
    `for_user`'s groups, so no new visibility rule. Empty elsewhere, and for an area with no pages of its own."""
    for group in groups:
        here = next((i for i in group["items"] if i["current"] and i["nest"]), None)
        if here:
            tabs = [{"label": i["label"], "href": i["href"], "current": i["current"]}
                    for i in group["items"] if i["nest"] and i["area"] == here["area"]]
            return tabs if len(tabs) > 1 else []
    return []


def _settings_tabs(groups: list[dict], nav: str) -> list[dict]:
    for group in groups:
        if not (group["admin"] and group["current"]):
            continue
        for item in group["items"]:
            if item["current"] and item["tabs"] > 1:
                return [{"label": label, "href": href, "current": key == nav}
                        for label, href, key in item["tab_links"]]
    return []


def tabs_for(role: str | None, nav: str) -> list[dict]:
    """Settings tabs for callers without request groups."""
    return _settings_tabs(for_user(role, nav), nav) if role == "admin" and nav else []


def section_tabs(groups: list[dict], nav: str) -> list[dict]:
    """Page-head tabs from the same permitted destinations as the shell."""
    return area_tabs(groups) or _settings_tabs(groups, nav)


# Extra search words never create a destination. Only decorate pages already
# admitted by for_user, including its module, custom role and tag checks.
TASKS = {
    "/reports/leavers": ("recover a laptop", "recover equipment", "retrieve a device", "offboarding"),
    "/reports/checkouts": ("return a laptop", "return a loan", "overdue devices"),
    "/reports/coverage-gaps": ("Coverage gaps", "missing from Intune", "missing devices", "compare tools"),
    "/reports/coverage": ("Agent coverage", "Tool coverage", "last seen", "stale devices"),
    "/explore": ("what depends on this server", "dependencies", "supplier impact", "blast radius"),
    "/reports/service-gaps": ("missing service owners",),
    "/repairs": ("broken laptop", "repair a device"),
    "/import/assets": ("import spreadsheet", "upload csv", "bulk import assets"),
    "/renewals": ("upcoming renewals", "expiring contracts", "contract renewals"),
    "/reports/confirmations": ("confirm ownership", "verify asset owners", "owner check"),
    "/suggestions": ("posture findings", "open cases", "review risks", "triage suggestions"),
    "/reports/software": ("unapproved software", "shadow IT", "discovered software"),
    "/directory": ("entra accounts", "service principals", "enterprise apps", "identity inventory"),
    "/integrations": ("connect intune", "sync defender", "add connector", "configure data sources"),
    "/disposals": ("dispose of laptop", "retire equipment", "weee disposal"),
    "/stock-takes": ("audit inventory", "stock count", "physical audit"),
}


def palette_pages(role: str | None, limited: bool = False, grants=None,
                  modules: frozenset[str] | None = None, areas: list[str] | None = None,
                  problem_reports: bool = True, telemetry_notice: bool = True) -> list[dict]:
    """Go to entries for callers without request groups."""
    return palette_for_groups(for_user(
        role, "", limited=limited, grants=grants, areas=areas, modules=modules,
        problem_reports=problem_reports, telemetry_notice=telemetry_notice,
    ))


def palette_for_groups(groups: list[dict]) -> list[dict]:
    """List each permitted page once, including nested pages and Settings tabs."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(label: str, href: str, group: str, icon: str) -> None:
        if href not in seen:
            seen.add(href)
            page = {"label": label, "href": href, "group": group, "icon": icon}
            if href in TASKS:
                page["aliases"] = " ".join(TASKS[href])
                page["tasks"] = TASKS[href]
            out.append(page)

    for group in groups:
        if group["href"]:
            add(group["label"], group["href"], "", group["icon"])
        for item in group["items"]:
            add(item["label"], item["href"], group["label"], group["icon"])
            for label, href, _key in item["tab_links"]:
                add(label, href, f"{group['label']}, {item['label']}", group["icon"])
    return out


def counts(db: Session | None, role: str | None, *, company_id: int | None = None) -> dict[str, Any]:
    """Count badges for the sidebar, read in one statement. Empty for Staff, signed-out pages and on error."""
    if db is None or not role or role == "staff":
        return {}
    from app.models import Asset, Company, Contract, today_utc
    from app.reporting.services import metrics

    today = today_utc()
    # 3.14.0 (#576): the shared metric definitions, so each badge is the count Home shows and the list it opens.
    columns = [
        select(func.count(Contract.id)).where(
            metrics.METRICS["renewals_overdue"].clause(today),
        ).scalar_subquery().label("renewals_overdue"),
    ]
    # #272: the categories holding an asset this reader may see (the access hook limits it as it limits the list),
    # so the sidebar can leave out empty areas without a statement of its own (services/areas.areas_holding).
    columns.append(select(func.array_agg(func.distinct(Asset.category))).scalar_subquery().label("asset_categories"))
    if role in EDITORS:  # a custom role gets the renewals count only (its Discovered link, if any, has no badge)
        columns.append(
            select(func.count(Asset.id)).where(metrics.METRICS["discovered_untriaged"].clause(today))
            .scalar_subquery().label("discovered")
        )
    # 4.5.0 (#697): fold the built-in Admin's company Setup Mode columns into the same round-trip so every
    # rendered page keeps its fixed statement budget.
    want_setup = role == "admin" and company_id is not None
    if want_setup:
        cid = int(company_id)
        columns.extend([
            select(Company.implementation_mode_enabled).where(Company.id == cid).scalar_subquery().label("_impl_enabled"),
            select(Company.implementation_started_at).where(Company.id == cid).scalar_subquery().label("_impl_started_at"),
            select(Company.implementation_exited_at).where(Company.id == cid).scalar_subquery().label("_impl_exited_at"),
            select(Company.implementation_baselined_at).where(Company.id == cid).scalar_subquery().label("_impl_baselined_at"),
            select(Company.name).where(Company.id == cid).scalar_subquery().label("_impl_company_name"),
        ])
    try:
        row = db.execute(select(*columns)).one()
    except SQLAlchemyError:
        log.warning("navigation counts could not be read", exc_info=True)
        db.rollback()
        return {}
    out: dict[str, Any] = {}
    for key, value in row._mapping.items():
        if key == "asset_categories":
            out[key] = list(value or [])
        elif key.startswith("_impl_"):
            out[key] = value
        else:
            out[key] = int(value or 0)
    return out


# ---------- 3.0.0: the shell (docs/DESIGN.md section 7) ----------
# The rail holds one entry per area; the contextual panel lists the current area's pages; Settings swaps both for one
# list grouped by category; the path bar names the area and the page, each with a menu of its neighbours. Everything
# here is derived from for_user (or STAFF_LINKS), so no visibility rule lives in the shell.

SETTINGS_CATEGORIES = ("People and access", "Data sources", "Register set-up", "Alerts", "Appearance", "System")
RAIL_FOOT = ("settings", "help")
PHONE_BAR = 4  # the first four rail entries sit on the phone's bottom bar, with More after them

# Staff (My items only) get a rail of their own: their items, help, and their account.
STAFF_HELP = ("help", "whats_new", "roadmap", "report", "my_reports", "feature_requests")


def staff_links(problem_reports: bool = True) -> tuple[tuple[str, str, str, str], ...]:
    if problem_reports:
        return STAFF_LINKS
    return tuple(entry for entry in STAFF_LINKS if entry[2] not in PROBLEM_REPORT_KEYS)


def staff_groups(nav: str, problem_reports: bool = True) -> list[dict]:
    """Staff accounts' rail, built from STAFF_LINKS: My items, Help (with its pages in the panel) and Account."""
    by_key = {key: (label, href, icon) for label, href, key, icon in STAFF_LINKS}

    def link(key: str, label: str | None = None) -> dict:
        own_label, href, icon = by_key[key]
        return {"key": key, "label": label or own_label, "short": label or own_label, "icon": icon, "href": href,
                "items": [], "current": nav == key, "admin": False, "divider_before": False}

    help_keys = STAFF_HELP if problem_reports else tuple(k for k in STAFF_HELP if k not in PROBLEM_REPORT_KEYS)
    help_items = [{"label": by_key[k][0], "href": by_key[k][1], "current": nav == k, "count": None, "nest": 0,
                   "area": "", "heading": "", "category": "", "action": False, "tabs": 0, "shown": True,
                   "section": False}
                  for k in help_keys]
    return [
        link("my_assets"),
        {"key": "help", "label": "Help", "short": "Help", "icon": "i-help", "href": None, "items": help_items,
         "current": any(i["current"] for i in help_items), "admin": False, "divider_before": False},
        link("account"),
    ]


def _first_href(group: dict) -> str:
    if group["href"]:
        return group["href"]
    pages = [i for i in group["items"] if i["shown"] and not i["action"]]
    return pages[0]["href"] if pages else "/"


def shell(groups: list[dict], counts: dict | None = None, tones: dict | None = None) -> dict:
    """What base.html draws around a page: rail entries, the contextual panel, the settings list and the path."""
    counts, tones = counts or {}, tones or {}
    current = next((g for g in groups if g["current"]), None)
    in_settings = bool(current and current["key"] == "settings")

    def alert(group: dict) -> str:
        """The rail mark for an area holding something overdue (warn) or waiting (info); empty when neither."""
        found = [tones.get(i["count"]) for i in group["items"] if i["count"] and counts.get(i["count"])]
        return "warn" if "warn" in found else ("info" if found else "")

    rail: list[dict] = []
    foot: list[dict] = []
    for g in groups:
        entry = {"key": g["key"], "label": g["short"], "full": g["label"], "icon": g["icon"], "href": _first_href(g),
                 "current": g["current"], "alert": alert(g)}
        (foot if g["key"] in RAIL_FOOT else rail).append(entry)

    panel = None
    if current and current["items"] and not in_settings:
        sections: list[dict] = []
        for item in current["items"]:
            if not item["shown"]:
                continue
            if item["heading"] or not sections:
                sections.append({"heading": item["heading"], "items": []})
            if item["href"] in _MISSING_HREFS:
                # Shorten only the visible panel text. Paths, search and accessible names use the full name.
                item = dict(item, full_label=item["label"], label=item["label"].removeprefix("Missing from "))
            sections[-1]["items"].append(item)
        panel = {"title": current["label"], "sections": sections}

    settings: list[dict] = []
    if in_settings and current is not None:
        for cat in SETTINGS_CATEGORIES:
            items = [i for i in current["items"] if i["category"] == cat]
            if items:
                settings.append({"label": cat, "items": items})

    # The path: the area (a menu of every area), then the page (a menu of the area's pages). In Settings the
    # category sits between them.
    area_menu = [{"label": e["full"], "href": e["href"], "current": e["current"],
                  "section": e["current"] and bool(panel or in_settings)} for e in rail + foot]
    crumbs: list[dict] = []
    if current:
        crumbs.append({"label": current["label"], "href": _first_href(current), "menu": area_menu})
        page = next((i for i in current["items"] if i["current"]), None)
        if in_settings and page:
            cat_entry = next((c for c in settings if page in c["items"]), None)
            if cat_entry:
                crumbs.append({"label": cat_entry["label"], "href": cat_entry["items"][0]["href"],
                               "menu": [{"label": i["label"], "href": i["href"], "current": i["current"]}
                                        for i in cat_entry["items"]]})
            crumbs.append({"label": page["label"], "href": page["href"], "menu": []})
        elif page:
            crumbs.append({"label": page["label"], "href": page["href"],
                           "menu": [{"label": i["label"], "href": i["href"], "current": i["current"],
                                     "section": i["section"]}
                                    for i in current["items"] if i["shown"] and not i["action"]]})
    return {"rail": rail, "foot": foot, "phone": rail[:PHONE_BAR], "more": len(rail) > PHONE_BAR or bool(foot),
            "current": current["key"] if current else "", "panel": panel, "in_settings": in_settings,
            "settings": settings, "crumbs": crumbs}
