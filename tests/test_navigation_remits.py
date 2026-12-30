"""Task placement from DESIGN.md section 7. These checks never grant access or build a second menu.

Core's tests. Those that need ee/ are in ee/tests/test_navigation_remits.py.
"""

from dataclasses import replace

import pytest

from app.platform.services import nav, permissions


# Bind each kind to the actual task. A report about missing devices and a trend graph have different owners.
# Settings keys are category names. Include secondary tab targets even when their kind differs from the parent.
TASKS = {
    "home": {
        "report": {"/"},
        "record-list": {"/my-assets", "/assets/new", "/contracts/new"},
        "ingestion": {"/import/assets"},
    },
    "inventory": {
        "record-list": {
            "/assets", "/assets/area/hardware", "/software", "/assets/area/cloud", "/assets/area/identities",
            "/assets/area/data", "/assets/area/other", "/licences", "/directory", "/mailboxes", "/sharepoint",
            "/business-apps", "/services", "/people", "/teams", "/suppliers", "/contracts", "/discovered",
            "/locations", "/disposals", "/repairs", "/moves", "/stock-takes", "/stock",
        },
        "report": {"/reports/leavers", "/renewals", "/reports/checkouts"},
        "ingestion": {"/connections/sync"},  # #276 delegated action only. No source configuration.
    },
    "graph": {"report": {"/explore"}},
    "governance": {
        "report": {"/reports/coverage-gaps", "/reports/service-gaps", "/reports/coverage", "/reports/software",
                   "/integrations/vcenter/missing", "/integrations/configmgr/missing", "/integrations/azure/missing"},
        "policy": {"/reports/coverage-policies", "/reports/confirmations", "/suggestions", "/software/evidence/review"},
    },
    "intelligence": {"report": {"/reports/query", "/reports/builder", "/reports/trends", "/export/register", "/audit"}},
    "requests": {"record-list": {"/requests"}},
    "help": {
        "report": {"/help", "/whats-new", "/roadmap"},  # informational pages only
        "record-list": {"/report", "/my-reports", "/feature-requests"},
    },
    "account": {"configuration": {"/account"}},
    "People and access": {
        "configuration": {"/admin/sign-in", "/admin/ai"},
        "record-list": {"/admin/users", "/admin/users/end-users", "/admin/companies", "/admin/tokens",
                        "/admin/service-accounts"},
        "policy": {"/admin/roles"},
        "ingestion": {"/admin/people-import"},
    },
    "Data sources": {
        "configuration": {"/admin/relationship-evidence", "/integrations", "/admin/warranty", "/freshservice",
                          "/admin/observed-connections", "/admin/software-sources", "/mailboxes/settings"},
    },
    "Register set-up": {
        "configuration": {"/admin/categories", "/admin/fields", "/admin/service-desk", "/admin/setup", "/admin/modules", "/editions"},
        "record-list": {"/locations"},
        "policy": {"/admin/classification", "/admin/tags", "/admin/owner-confirmation", "/admin/checkout"},
    },
    "Alerts": {
        "configuration": {"/admin/email", "/admin/notifications"},
        "policy": {"/admin/email-alerts", "/admin/coverage-alerts", "/admin/suggestions"},
    },
    "Appearance": {"configuration": {"/admin/branding", "/admin/dashboard"}},
    "System": {
        "report": {"/audit", "/admin/backups", "/admin/telemetry"},
        "record-list": {"/admin/problem-reports"},
    },
}


# A tab keeps the existing (label, href, key) interface. Check its key, owner and task independently.
TABS = {
    "/admin/sign-in": {
        "sign_in": "/admin/sign-in", "users": "/admin/users", "end_users": "/admin/users/end-users",
        "people_import": "/admin/people-import", "roles": "/admin/roles", "companies": "/admin/companies",
    },
    "/integrations": {
        "integrations": "/integrations", "warranty": "/admin/warranty", "freshservice": "/freshservice",
        "observed_connections": "/admin/observed-connections", "software_sources": "/admin/software-sources",
    },
    "/admin/email": {"email": "/admin/email", "admin_notifications": "/admin/notifications"},
    "/admin/email-alerts": {
        "email_alerts": "/admin/email-alerts", "coverage_alerts": "/admin/coverage-alerts",
        "admin_suggestions": "/admin/suggestions",
    },
    "/admin/categories": {"categories": "/admin/categories", "fields": "/admin/fields"},
    "/admin/owner-confirmation": {"owner_confirmation": "/admin/owner-confirmation", "checkout_admin": "/admin/checkout"},
    "/admin/modules": {"modules": "/admin/modules", "editions": "/editions"},
    "/admin/backups": {"backups": "/admin/backups", "telemetry_notice": "/admin/telemetry"},
}


CHILDREN = {"/licences": "software", "/directory": "identities", "/mailboxes": "identities", "/sharepoint": "data"}


ACTIONS = {"/assets/new", "/contracts/new", "/import/assets"}


ALL_GROUPS = nav.all_groups()


GROUPS = {group.key: group for group in ALL_GROUPS}


def _check_item(group, item):
    where = (group, item.category, item.href, item.kind)
    if group == "settings":
        assert item.category in nav.SETTINGS_CATEGORIES, where
    else:
        assert not item.category, where
    tasks = TASKS[item.category or group]
    assert item.href in tasks.get(item.kind, ()), where
    assert item.action == (item.href in ACTIONS), where
    if item.href == "/connections/sync":
        assert item.roles == (), where
    if item.href in CHILDREN:
        assert (item.nest, item.area, item.keys) == (2, CHILDREN[item.href], (item.href[1:],)), where
    elif item.href == "/software" or item.href.startswith("/assets/area/"):
        area = item.href.split("/")[-1]
        assert (item.nest, item.area, item.keys) == (1, area, (f"area_{area}",)), where
    else:
        assert (item.nest, item.area) == (0, ""), where

    expected = TABS.get(item.href, {})
    assert len(item.tabs) == len(expected), where
    if expected:
        assert tuple(key for _, _, key in item.tabs) == item.keys == tuple(expected), where
        for _, href, key in item.tabs:
            assert href == expected[key], (where, key, href)
            assert sum(href in targets for targets in tasks.values()) == 1, (where, key, href)


def _item(href):
    return next(item for group in ALL_GROUPS for item in group.items if item.href == href)


def test_reject_swapped_tab_even_with_valid_parent_and_category():
    item = _item("/admin/sign-in")
    tabs = tuple((label, "/admin/ai" if key == "people_import" else href, key) for label, href, key in item.tabs)
    with pytest.raises(AssertionError, match="people_import"):
        _check_item("settings", replace(item, tabs=tabs))


def _pages(role, **options):
    return {page["href"] for page in nav.palette_pages(role, **options)}


def test_delegated_sync_stays_separate_from_admin_settings():
    runner = permissions.clean({"actions": ["run_connectors"]})
    assert "/connections/sync" in _pages("custom", grants=runner)
    assert "/connections/sync" not in _pages("custom", grants=permissions.clean({}))
    assert "/connections/sync" not in _pages("admin")
    groups = nav.for_user("custom", "connector_sync", grants=runner)
    assert nav.shell(groups)["current"] == "inventory"
    assert not any(g["admin"] for g in groups)


def test_staff_have_their_own_links_and_no_palette():
    assert not _pages("staff") and not _pages(None)
    groups = nav.staff_groups("account")
    assert [g["key"] for g in groups] == ["my_assets", "help", "account"]
    assert nav.shell(groups)["current"] == "account"
    assert [i["href"] for i in groups[1]["items"]] == [i.href for i in GROUPS["help"].items]
