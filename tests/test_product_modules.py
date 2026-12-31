"""Optional modules, the four-pillar navigation and the explorer's start page (3.10.0, issue #520 Slice 1A).

The rules are app/platform/services/modules.py; the navigation is app/platform/services/nav.py.

Core's tests. Those that need ee/ are in ee/tests/test_product_modules.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AssetRepair, AuditEvent, User
from app.platform.services import modules
from tests.html_query import one, text  # noqa: F401


ALL_OFF = {"choices": {}, "checkouts": False, "repairs": False, "business_services": False, "superseded": {}}


# 3.10.0 Slice 1B: what the active connections supersede, from their capability manifests (app/connectors/registry.py).
MANUAL_CONTRACTS = {"manual_contracts": "Freshservice"}


def _enabled(facts: dict) -> dict[str, bool]:
    return {key: state.enabled for key, state in modules.resolve({**ALL_OFF, **facts}).items()}


def _client(app, db, role: str, email: str) -> TestClient:
    user = User(email=email, display_name=f"{role.title()} Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _choose(db, **chosen: bool) -> None:
    current = {key: state.enabled for key, state in modules.states(db).items()}
    modules.save(db, {**current, **chosen}, "tests")
    db.commit()


def _main_rail(html: str) -> HtmlElement:
    rail = one(document_fromstring(html).xpath("//nav[@aria-label='Main']"), "main rail")
    assert "rail" in rail.classes
    primary, foot = rail.find_class("rail__list")
    assert "rail__list--foot" not in primary.classes and "rail__list--foot" in foot.classes
    assert rail.find_class("rail__label") == primary.find_class("rail__label") + foot.find_class("rail__label")
    return primary


def _rail(html: str) -> list[str]:
    return [text(label) for label in _main_rail(html).find_class("rail__label")]


def _panel(html: str) -> HtmlElement:
    panel = one(document_fromstring(html).xpath("//nav[@id='panel-nav']"), "contextual panel")
    assert "panel-nav" in panel.classes
    return panel


def _panel_link(panel: HtmlElement, href: str, label: str) -> HtmlElement:
    link = one(panel.xpath(".//a[@href=$href]", href=href), href)
    assert "panel-item" in link.classes
    assert text(one(link.find_class("panel-item__label"), href)) == label
    return link


# ------------------------------------------------------------------ the rules (no database)
def test_a_standalone_register_keeps_contracts_and_leaves_the_physical_modules_off():
    assert _enabled({}) == {"manual_contracts": True, "checkouts": False,
                            "repairs": False, "business_services": False}
    assert {s.source for s in modules.resolve(ALL_OFF).values()} == {modules.SOURCE_DEFAULT}


def test_freshservice_contract_sync_turns_off_manual_contracts():
    syncing = modules.resolve({**ALL_OFF, "superseded": MANUAL_CONTRACTS})
    assert not syncing["manual_contracts"].enabled and syncing["manual_contracts"].source == "connector"
    assert syncing["manual_contracts"].managed_by == "Freshservice"


def test_an_admin_choice_wins_over_records_and_connectors():
    facts = {"superseded": MANUAL_CONTRACTS, "repairs": True,
             "choices": {"manual_contracts": True, "repairs": False}}
    states = modules.resolve({**ALL_OFF, **facts})
    assert states["manual_contracts"].enabled  # hybrid organisations
    assert not states["repairs"].enabled
    assert {states[k].source for k in ("manual_contracts", "repairs")} == {"admin"}
    assert states["manual_contracts"].managed_by == "Freshservice"  # the indicator stays while overridden


def test_a_module_holding_records_stays_on_so_an_upgrade_hides_nothing():
    assert _enabled({"checkouts": True, "repairs": True, "business_services": True}) == {
        "manual_contracts": True, "checkouts": True, "repairs": True, "business_services": True}
    states = modules.resolve({**ALL_OFF, "repairs": True})
    assert states["repairs"].enabled and states["repairs"].source == "records"


def test_choices_that_are_not_true_or_false_are_ignored():
    assert _enabled({"choices": {"checkouts": "yes", "repairs": 1}}) == _enabled({})


def test_unknown_modules_are_refused():
    with pytest.raises(KeyError):
        modules.require("helpdesk")


# ------------------------------------------------------------------ the facts, read from the register
def test_the_facts_come_from_one_statement_and_are_cached_until_a_choice_changes(app, db):
    from sqlalchemy import event

    statements: list[str] = []
    engine = db.get_bind()
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        first = modules.states(db)
        again = modules.states(db)
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert len(statements) == 1 and first is again
    _choose(db, checkouts=True)
    assert modules.enabled(db, "checkouts")


def test_saving_is_audited(app, db):
    _choose(db, checkouts=True)
    event = db.query(AuditEvent).filter_by(entity_type="settings").order_by(AuditEvent.id.desc()).first()
    assert event.summary == "Changed the modules and modes" and event.actor == "tests"


def test_modules_that_are_off_leave_the_navigation_and_come_back_when_on(app, db, admin_client):
    page = admin_client.get("/assets").text
    assert "Requests" not in _rail(page)
    panel = _panel(page)
    assert "Check-outs" not in text(panel) and "Repairs" not in text(panel)
    assert not panel.xpath(".//*[@href='/reports/checkouts' or @href='/repairs']")
    _choose(db, checkouts=True)
    page = admin_client.get("/assets").text
    _panel_link(_panel(page), "/reports/checkouts", "Check-outs")
    viewer = _client(app, db, "viewer", "viewer@example.test")
    _choose(db, repairs=True)
    _panel_link(_panel(viewer.get("/assets").text), "/repairs", "Repairs")


def test_new_contract_leaves_start_something_and_the_list_when_manual_contracts_are_off(app, db, admin_client):
    _choose(db, manual_contracts=False)
    home = _panel(admin_client.get("/").text)
    assert "New contract" not in text(home) and not home.xpath(".//*[@href='/contracts/new']")
    _panel_link(home, "/assets/new", "New asset")
    contracts = admin_client.get("/contracts").text
    assert 'href="/contracts/new"' not in contracts
    assert not document_fromstring(contracts).xpath("//*[@href='/contracts/new']")


# ------------------------------------------------------------------ route guards
def test_pages_of_a_module_that_is_off_answer_404_and_changes_403(app, db, admin_client):
    repairs_page = admin_client.get("/repairs")
    assert repairs_page.status_code == 404 and "turned off" in repairs_page.text
    assert admin_client.get("/reports/checkouts").status_code == 404
    _choose(db, manual_contracts=False)
    assert admin_client.get("/contracts/new").status_code == 404
    assert admin_client.post("/contracts/new", data={"csrf_token": admin_client.csrf_token}).status_code == 403
    assert admin_client.get("/contracts").status_code == 200  # the contracts themselves stay


def test_the_role_check_comes_first_and_signed_out_visitors_still_go_to_sign_in(app, db):
    viewer = _client(app, db, "viewer", "viewer2@example.test")
    assert viewer.get("/contracts/new").status_code == 403  # Editors only, whatever the module
    anonymous = TestClient(app, follow_redirects=False)
    assert anonymous.get("/repairs").status_code == 303


def test_turning_a_module_off_and_on_again_keeps_its_records(app, db, admin_client, make_asset):
    asset = make_asset(name="Broken scanner")
    db.add(AssetRepair(asset_id=asset.id, fault="Cracked screen", opened_by="tests"))
    db.commit()
    assert admin_client.get("/repairs").status_code == 200  # records keep it on
    _choose(db, repairs=False)
    assert admin_client.get("/repairs").status_code == 404
    assert db.query(AssetRepair).count() == 1
    _choose(db, repairs=True)
    assert admin_client.get("/repairs").status_code == 200
    assert "Broken scanner" in admin_client.get("/repairs").text


def _assert_asset_tab(page: str, href: str, label: str) -> None:
    tabs = one(document_fromstring(page).xpath("//nav[@aria-label='Sections of this asset']"), "asset tabs")
    link = one(tabs.xpath(".//a[@href=$href]", href=href), href)
    assert text(link) == label and "active" in link.classes and link.get("aria-current") == "page"


def test_the_asset_page_drops_its_check_out_tab_while_check_outs_are_off(app, db, admin_client, make_asset):
    asset = make_asset(name="Laptop")
    page = admin_client.get(f"/assets/{asset.id}?tab=checkout").text
    assert "tab=checkout" not in page
    _assert_asset_tab(page, f"/assets/{asset.id}?tab=overview", "Overview")
    _choose(db, checkouts=True)
    url = f"/assets/{asset.id}?tab=checkout"
    _assert_asset_tab(admin_client.get(url).text, url, "Check-out")


def test_admins_save_the_modules_and_others_may_not(app, db, admin_client):
    response = admin_client.post("/admin/modules", data={"csrf_token": admin_client.csrf_token,
                                                          "manual_contracts": "on", "checkouts": "on"})
    assert response.status_code == 303 and response.headers["location"] == "/admin/modules"
    db.expire_all()
    modules.forget(db)
    assert modules.enabled_keys(db) == {"manual_contracts", "checkouts"}
    editor = _client(app, db, "editor", "editor@example.test")
    assert editor.get("/admin/modules").status_code == 403
    assert editor.get("/admin/modules/edit").status_code == 403
    assert editor.post("/admin/modules", data={"csrf_token": editor.csrf_token}).status_code == 403
    assert admin_client.post("/admin/modules", data={"checkouts": "on"}).status_code == 403  # no CSRF
