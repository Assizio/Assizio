"""Optional modules, the four-pillar navigation and the explorer's start page (3.10.0, issue #520 Slice 1A).

The rules are app/platform/services/modules.py; the navigation is app/platform/services/nav.py.

Core's tests. Those that need ee/ are in ee/tests/test_product_modules.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring

from app.models import AuditEvent, SoftwareRequest, StockTake, User, issue_token
from app.platform.services import modules
from tests.html_query import one, text  # noqa: F401


ALL_OFF = {"choices": {}, "software_requests": False, "checkouts": False, "stocktakes": False, "superseded": {}}


# 3.10.0 Slice 1B: what the active connections supersede, from their capability manifests (app/connectors/registry.py).
REQUESTS = {"software_requests": "Freshservice"}


REQUESTS_AND_CONTRACTS = {"software_requests": "Freshservice", "manual_contracts": "Freshservice"}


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
def test_a_standalone_register_keeps_contracts_and_requests_and_leaves_the_physical_modules_off():
    assert _enabled({}) == {"manual_contracts": True, "software_requests": True, "checkouts": False,
                            "stocktakes": False, "repairs": False, "stockrooms": False, "business_services": False}
    assert {s.source for s in modules.resolve(ALL_OFF).values()} == {modules.SOURCE_DEFAULT}


def test_freshservice_turns_off_requests_and_its_contract_sync_turns_off_manual_contracts():
    connected = modules.resolve({**ALL_OFF, "superseded": REQUESTS})
    assert not connected["software_requests"].enabled and connected["software_requests"].source == "connector"
    assert connected["software_requests"].managed_by == "Freshservice"
    assert connected["manual_contracts"].enabled  # contracts stay manual until Freshservice syncs them (Slice 1B)
    syncing = modules.resolve({**ALL_OFF, "superseded": REQUESTS_AND_CONTRACTS})
    assert not syncing["manual_contracts"].enabled and syncing["manual_contracts"].managed_by == "Freshservice"


def test_an_admin_choice_wins_over_records_and_connectors():
    facts = {"superseded": REQUESTS_AND_CONTRACTS, "stocktakes": True,
             "choices": {"manual_contracts": True, "software_requests": True, "stocktakes": False}}
    states = modules.resolve({**ALL_OFF, **facts})
    assert states["manual_contracts"].enabled and states["software_requests"].enabled  # hybrid organisations
    assert not states["stocktakes"].enabled
    assert {states[k].source for k in ("manual_contracts", "software_requests", "stocktakes")} == {"admin"}
    assert states["software_requests"].managed_by == "Freshservice"  # the indicator stays while overridden


def test_a_module_holding_records_stays_on_so_an_upgrade_hides_nothing():
    assert _enabled({"checkouts": True, "stocktakes": True, "repairs": True, "stockrooms": True,
                     "business_services": True}) == {
        "manual_contracts": True, "software_requests": True, "checkouts": True, "stocktakes": True, "repairs": True,
        "stockrooms": True, "business_services": True}
    # requests already recorded keep the module on even with Freshservice connected
    states = modules.resolve({**ALL_OFF, "software_requests": True, "superseded": REQUESTS})
    assert states["software_requests"].enabled and states["software_requests"].source == "records"


def test_choices_that_are_not_true_or_false_are_ignored():
    assert _enabled({"choices": {"checkouts": "yes", "stocktakes": 1}}) == _enabled({})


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
    _choose(db, software_requests=False)
    page = admin_client.get("/assets").text
    assert "Requests" not in _rail(page)
    panel = _panel(page)
    assert "Check-outs" not in text(panel) and "Stock-takes" not in text(panel)
    assert not panel.xpath(".//*[@href='/reports/checkouts' or @href='/stock-takes']")
    _choose(db, software_requests=True, checkouts=True)
    page = admin_client.get("/assets").text
    assert "Requests" in _rail(page)
    _panel_link(_panel(page), "/reports/checkouts", "Check-outs")
    viewer = _client(app, db, "viewer", "viewer@example.test")
    _choose(db, stocktakes=True)
    _panel_link(_panel(viewer.get("/assets").text), "/stock-takes", "Stock-takes")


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
    take = admin_client.get("/stock-takes")
    assert take.status_code == 404 and "turned off" in take.text
    assert admin_client.post("/stock-takes/new", data={"csrf_token": admin_client.csrf_token}).status_code == 403
    assert admin_client.get("/reports/checkouts").status_code == 404
    _choose(db, software_requests=False, manual_contracts=False)
    assert admin_client.get("/requests").status_code == 404
    assert admin_client.get("/requests/new").status_code == 404
    assert admin_client.get("/contracts/new").status_code == 404
    assert admin_client.post("/contracts/new", data={"csrf_token": admin_client.csrf_token}).status_code == 403
    assert admin_client.get("/contracts").status_code == 200  # the contracts themselves stay


def test_the_role_check_comes_first_and_signed_out_visitors_still_go_to_sign_in(app, db):
    viewer = _client(app, db, "viewer", "viewer2@example.test")
    assert viewer.get("/requests/new").status_code == 403  # Editors only, whatever the module
    anonymous = TestClient(app, follow_redirects=False)
    assert anonymous.get("/stock-takes").status_code == 303


def test_turning_a_module_off_and_on_again_keeps_its_records(app, db, admin_client):
    db.add(StockTake(location_name="Head office", started_by="tests"))
    db.commit()
    take_id = db.query(StockTake.id).scalar()
    assert admin_client.get(f"/stock-takes/{take_id}").status_code == 200  # records keep it on
    _choose(db, stocktakes=False)
    assert admin_client.get(f"/stock-takes/{take_id}").status_code == 404
    assert db.query(StockTake).count() == 1
    _choose(db, stocktakes=True)
    assert admin_client.get(f"/stock-takes/{take_id}").status_code == 200
    assert "Head office" in admin_client.get("/stock-takes").text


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


def test_the_api_refuses_new_requests_while_the_module_is_off(app, db, client):
    creator = db.query(User).filter_by(email="admin@example.test").one()
    _row, token = issue_token(db, "Freshservice", creator, ("requests:create",))
    db.commit()
    _choose(db, software_requests=False)
    response = client.post("/api/v1/requests", json={"application_name": "Notion"},
                           headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403 and db.query(SoftwareRequest).count() == 0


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
