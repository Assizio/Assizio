"""Register form, record and empty state regressions for Wave 1A.

Core's tests. Those that need ee/ are in ee/tests/test_register_pass3.py.
"""

from itertools import product

import pytest
from lxml.html import document_fromstring

from app.collaboration.services import checkouts
from app.models import Location, User
from app.register.services import moves, repairs, stockrooms
from tests.html_query import one, text  # noqa: F401
from tests.test_bulk_bar_browser import _route_client, browser  # noqa: F401
from tests.test_list_filters import params, term  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401


@pytest.fixture
def admin(db):
    return db.query(User).filter_by(email="admin@example.test").one()


def post(client, url, **values):
    return client.post(url, data={"csrf_token": client.csrf_token, **values})


def summary(response):
    doc = document_fromstring(response.text)
    node = one(doc.xpath("//*[@id='form-errors']"), response.url.path)
    assert node.get("role") == "alert" and node.get("tabindex") == "-1"
    return node


def assert_invalid(response, name):
    alert = summary(response)
    doc = alert.getroottree()
    link = one(alert.xpath(".//a"), name)
    assert link.get("href") == "#" + name
    control = one(doc.xpath("//*[@id=$field]", field=name), name)
    assert control.get("aria-invalid") == "true"
    assert "err-" + name in control.get("aria-describedby").split()
    assert text(one(doc.xpath("//*[@id=$id]", id="err-" + name), name)) == text(link)
    if name in ("icon", "hidden_fields", "categories"):
        assert control.get("role") == "group" and control.get("tabindex") == "-1"
        assert control.xpath(".//input")


@pytest.mark.parametrize("area,valid,problems", [
    ("categories", {"label": "Loan units", "key": "loan_units", "tag_prefix": "LNU"},
     {"label": "", "tag_prefix": "!", "key": "!", "subtypes": "a" * 500, "icon": "absent",
      "hidden_fields": "absent"}),
    ("fields", {"label": "Unit code", "key": "unit_code", "type": "text"},
     {"label": "", "key": "!", "type": "missing", "help_text": "a" * 301, "categories": "absent"}),
])
def test_creation_and_edit_errors_reach_the_field(admin_client, area, valid, problems):
    path = "/admin/" + area
    for name, bad in problems.items():
        assert_invalid(post(admin_client, path, **{**valid, name: bad}), name)
    if area == "fields":
        assert_invalid(post(admin_client, path, label="Options", type="choice"), "choices")
    assert post(admin_client, path, **valid).status_code == 303
    group = "hidden_fields" if area == "categories" else "categories"
    action = f"{path}/{valid['key']}/edit"
    assert_invalid(post(admin_client, action, **{**valid, group: "absent"}), group)


def test_confirmations_empty_search_status_and_first_use(admin_client, make_asset):
    path = "/reports/confirmations"
    empty = document_fromstring(admin_client.get(path).text)
    assert not empty.xpath("//main//table")
    notes = " ".join(map(text, empty.find_class("empty-note")))
    assert "No active assets" in notes and "filter" not in notes
    asset = make_asset(owner_group="Depot")
    for filters in ({"status": "confirmed"}, {"q": "absent"}, params(term("name", "contains", "absent"))):
        doc = document_fromstring(admin_client.get(path, params=filters).text)
        assert not doc.xpath("//th[normalize-space()='Last confirmation']")
        reset = one(doc.xpath("//p[@class='empty-note']/a/@href"), "reset")
        assert asset.asset_tag in admin_client.get(reset).text
        assert bool(doc.xpath("//table[@class='counts']")) == ("status" in filters)


def test_only_asset_edit_is_primary(app, db, admin_client, admin, make_asset, modules_on):
    viewer = _client(app, _user(db, "viewer"))
    place = Location(name="Depot")
    db.add(place)
    asset, moving, broken = make_asset(), make_asset(), make_asset()
    ordered = make_asset(lifecycle_stage="ordered")
    moves.move(db, moving, admin, {"to_location_id": place.id, "send_in_transit": "on"})
    repairs.open_new(db, broken, admin, {"fault": "Keyboard"})
    db.commit()

    def check(record, label, tab="overview"):
        path = f"/assets/{record.id}?tab={tab}"
        doc = document_fromstring(admin_client.get(path).text)
        assert doc.xpath("//a[@class='btn' and normalize-space()='Edit']")
        selector = "//button[normalize-space()=$label]"
        action = one(doc.xpath(selector, label=label), label)
        assert {"btn", "secondary"} <= action.classes
        if label in ("Confirm receipt", "Close the repair", "Record return"):
            assert action.xpath("ancestor::form[@data-confirm]")
        assert not document_fromstring(viewer.get(path).text).xpath(selector, label=label)

    check(asset, "Add link", "relationships")
    check(asset, "Check out", "checkout")
    check(moving, "Confirm receipt")
    check(broken, "Close the repair")
    check(ordered, "Receive")
    checkouts.check_out(db, asset, admin, admin, {})
    db.commit()
    check(asset, "Record return", "checkout")


def test_stock_status_in_both_themes(browser, admin_client, db, admin, make_asset, modules_on):
    room = Location(name="Warehouse", is_stockroom=True)
    db.add(room)
    db.flush()
    make_asset(location_id=room.id, lifecycle_stage="in_stock", model="Notebook")
    for model in ("Notebook", "Desktop"):
        stockrooms.save_level(db, admin.email, room.id, "hardware", model, 1)
    db.commit()
    with browser.new_context() as context:
        _route_client(context, admin_client)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(6000)
        for path in ("/stock", "/admin/categories", "/teams", "/reports/confirmations"):
            page.goto("http://testserver" + path)
            for width, theme, density in product((390, 768, 1440, 3840), ("light", "dark"), ("comfortable", "compact")):
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate("attrs => Object.assign(document.documentElement.dataset, attrs)",
                              {"theme": theme, "density": density})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (path, width, theme, density)
                if path == "/stock":
                    assert page.locator("td .quiet", has_text="Enough").count() == 1
                    assert page.locator("td .badge.bad", has_text="Below minimum").count() == 1
        assert not errors


def test_keyboard_reaches_failed_action_and_invalid_group(browser, admin_client, make_asset):
    asset = make_asset()
    with browser.new_context() as context:
        _route_client(context, admin_client)
        page = context.new_page()
        page.set_default_timeout(6000)
        page.goto(f"http://testserver/assets/{asset.id}?tab=relationships")
        page.locator("form[action$='/links'] button[type=submit]").press("Enter")
        page.wait_for_selector("#form-errors:focus")
        assert "Choose a relation" in page.locator("#form-errors").inner_text()
        page.goto("http://testserver/admin/categories")
        form = page.locator("form[action='/admin/categories']")
        form.locator("#label").fill("Loan units")
        form.locator("#tag_prefix").fill("LNU")
        # Simulate a saved page containing a field that is no longer available.
        box = form.locator("[name=hidden_fields]").first
        box.evaluate("input => { input.value = 'missing'; input.checked = true; }")
        form.locator("button[type=submit]").press("Enter")
        page.wait_for_selector("#form-errors:focus")
        page.locator("#form-errors a").press("Enter")
        assert page.locator("#hidden_fields:focus[aria-invalid=true]").count() == 1
