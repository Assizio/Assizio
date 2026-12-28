"""Navigation contracts shared by the shell and the approved placements for #658.

Core's tests. Those that need ee/ are in ee/tests/test_navigation_visibility.py.
"""

import pytest

from app.platform.services import nav, permissions


WORK = {"/disposals", "/stock-takes", "/suggestions"}


MISSING = {f"/integrations/{kind}/missing" for kind in ("vcenter", "configmgr", "azure")}


def _grants(*actions, **areas):
    return permissions.clean({"areas": areas, "actions": list(actions)})


def _pages(role, **options):
    pages = nav.palette_pages(role, **options)
    assert len(pages) == len({page["href"] for page in pages})
    return {page["href"]: page["group"] for page in pages}


def _items(groups):
    return {item["href"] for group in groups for item in group["items"]}


@pytest.mark.parametrize("role", ["viewer", "editor", "custom"])
def test_work_lists_keep_read_access_without_alert_settings(role):
    grants = _grants(assets="view") if role == "custom" else None
    for limited in (False, True):
        options = dict(grants=grants, limited=limited, modules=frozenset({"stocktakes"}))
        pages = _pages(role, **options)
        assert WORK <= pages.keys()
        assert WORK <= _items(nav.for_user(role, "", **options))
        assert "/admin/suggestions" not in pages


@pytest.mark.parametrize("role", ["viewer", "editor", "admin", "custom"])
def test_stock_takes_off_removes_search_panel_and_active_state(role):
    grants = _grants("run_stock_takes", assets="edit") if role == "custom" else None
    options = dict(grants=grants, modules=frozenset())
    groups = nav.for_user(role, "stock_takes", **options)
    assert "/stock-takes" not in _items(groups)
    assert "/stock-takes" not in _pages(role, **options)
    assert nav.shell(groups)["current"] == ""


def test_actions_without_asset_read_do_not_show_work_or_source_reports():
    grants = _grants("run_stock_takes", "see_reports", people="view")
    denied = WORK | MISSING
    assert denied.isdisjoint(_items(nav.for_user("custom", "", grants=grants)))
    assert denied.isdisjoint(_pages("custom", grants=grants))
    assert denied.isdisjoint(_pages("staff"))


@pytest.mark.parametrize(("role", "grants"), [
    ("viewer", None), ("custom", _grants(assets="view")), ("custom", _grants("see_reports", apps="edit")),
])
def test_limited_readers_without_import_rights_see_no_start_or_sync_link(role, grants):
    denied = {"/import/assets", "/connections/sync", "/integrations", "/mailboxes/settings"}
    assert denied.isdisjoint(_pages(role, grants=grants, limited=True))
    for key in ("import_assets", "connector_sync"):
        groups = nav.for_user(role, key, grants=grants, limited=True)
        assert denied.isdisjoint(_items(groups))
        assert nav.shell(groups)["current"] == ""


def test_spreadsheet_and_delegated_sync_have_independent_requirements():
    importer = _grants(assets="edit")
    runner = _grants("run_connectors")
    for grants, expected in [(importer, {"/import/assets"}), (runner, {"/connections/sync"}),
                             (_grants(assets="view"), set())]:
        actions = {"/import/assets", "/connections/sync", "/integrations"}
        assert actions & _pages("custom", grants=grants).keys() == expected
        assert actions & _items(nav.for_user("custom", "", grants=grants)) == expected
    assert _pages("admin")["/integrations"] == "Settings"
    assert "/connections/sync" not in _pages("admin")
    assert "/import/assets" in _pages("editor")
    assert "/import/assets" not in _pages("viewer")


@pytest.mark.parametrize(("role", "grants"), [
    ("viewer", None), ("custom", _grants(assets="edit")), ("custom", _grants("see_reports")),
])
def test_missing_reports_require_both_grants(role, grants):
    assert MISSING.isdisjoint(_pages(role, grants=grants))
    for href in sorted(MISSING):
        groups = nav.for_user(role, "missing_" + href.split("/")[2], grants=grants)
        assert MISSING.isdisjoint(_items(groups))
        assert nav.shell(groups)["current"] == ""


def test_no_empty_groups_or_headings_when_the_only_grant_is_refused():
    runner = _grants("run_connectors")
    groups = nav.for_user("custom", "dashboard", grants=runner, limited=True)
    assert not any(group["key"] == "inventory" for group in groups)
    for role, grants in [("viewer", None), ("custom", _grants(assets="view"))]:
        shell = nav.shell(nav.for_user(role, "suggestions", grants=grants))
        assert [s["heading"] for s in shell["panel"]["sections"]] == [""]
