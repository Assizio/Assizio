"""Register bulk outcomes, equipment lists and record navigation.

Core's tests. Those that need ee/ are in ee/tests/test_register_pass1.py.
"""

from datetime import timedelta
from itertools import product as combinations
from urllib.parse import parse_qs, urlsplit

import pytest
from lxml.html import document_fromstring

from app.models import DisposalBatch, Location, StockTakeResult, User, today_utc
from app.register.services import categories, list_views, moves, repairs, stockrooms, stocktake, tags
from tests import paid_rows
from tests.html_query import one, text  # noqa: F401
from tests.test_bulk_bar_browser import _route_client, browser  # noqa: F401
from tests.test_list_filters import params, term  # noqa: F401


@pytest.fixture
def admin(db):
    return db.query(User).filter_by(email="admin@example.test").one()


@pytest.mark.parametrize("operation", ["stage", "disposal-batch"])
def test_bulk_result_names_all_visible_refusals(db, client, make_asset, operation):
    editor = User(email="editor@example.test", display_name="Editor", role="editor", is_active=True)
    batch = DisposalBatch(reference="Collection")
    db.add_all([editor, batch])
    tag = tags.create_tag(db, "Visible", "admin")
    db.commit()
    refused = [make_asset(lifecycle_stage="planned") for _ in range(5)]
    valid, hidden = make_asset(), make_asset(lifecycle_stage="planned")
    for asset in [*refused, valid]:
        assert tags.apply_form_tags(db, asset, tag.name) == []
    paid_rows.set_limits(db, [tag.id], "admin", user=editor)
    db.commit()
    csrf = client.post(f"/test/sign-in/{editor.id}").json()["csrf"]
    result = client.post(f"/bulk/{operation}", data={
        "csrf_token": csrf, "ids": [str(a.id) for a in [*refused, valid, hidden]],
        "batch_id": batch.id, "bulk_stage": "pending_disposal", "query": "stage=in_use&stage=planned",
    })
    assert result.status_code == 200
    doc = document_fromstring(result.text)
    rows = [text(row) for row in doc.xpath("//div[@role='alert']//li")]
    assert len(rows) == len(refused)
    assert all(any(a.asset_tag in row and "Planned" in row for row in rows) for a in refused)
    assert hidden.asset_tag not in result.text
    assert "1 unavailable and left out" in result.text
    if operation == "stage":
        assert "Moved 1 asset" in result.text and "5 not moved" in result.text
    else:
        assert "Added 1 asset" in result.text and "5 not added" in result.text
    assert doc.xpath("//a[@href='/assets?stage=in_use&stage=planned']")
    db.expire_all()
    assert valid.lifecycle_stage == "pending_disposal"
    assert valid.disposal_batch_id == (batch.id if operation == "disposal-batch" else None)
    assert all(a.lifecycle_stage == "planned" for a in [*refused, hidden])


def test_transit_error_links_to_checked_control_and_help(db, admin_client, make_asset):
    place = Location(name="Depot")
    db.add(place)
    asset = make_asset(lifecycle_stage="planned")
    path = f"/assets/{asset.id}/move"
    assert 'id="send_in_transit"' not in admin_client.get(path).text
    data = {"csrf_token": admin_client.csrf_token, "to_location_id": place.id, "send_in_transit": "on"}
    response = admin_client.post(path, data=data)
    assert response.status_code == 400
    doc = document_fromstring(response.text)
    target = one(doc.xpath("//*[@id='form-errors']//a"), "error link")
    control = one(doc.xpath("//*[@id=$key]", key=target.get("href")[1:]), "error target")
    assert control.get("name") == "send_in_transit" and control.get("type") == "checkbox"
    assert control.get("aria-invalid") == "true" and "checked" in control.attrib
    descriptions = [text(one(doc.xpath("//*[@id=$id]", id=key), key))
                    for key in control.get("aria-describedby").split()]
    assert text(target) in descriptions and any("confirms receipt" in s for s in descriptions)
    del data["send_in_transit"]
    assert admin_client.post(path, data=data).status_code == 303


def test_queue_filters_and_resets(db, admin, admin_client, make_asset, modules_on):
    queues = {"/moves": "No moves", "/repairs": "No repairs", "/disposals": "No disposal batches yet",
              "/stock-takes": "No stock-takes yet", "/stock": "No stockroom yet"}
    for path, empty in queues.items():
        html = admin_client.get(path).text
        assert empty in html and "card no-matches" not in html
    place = Location(name="Depot", is_stockroom=True)
    db.add_all([place, DisposalBatch(reference="Collection")])
    a, b = make_asset(), make_asset()
    moves.move(db, a, admin, {"to_location_id": place.id, "send_in_transit": "on"})
    repairs.open_new(db, b, admin, {"fault": "Keyboard"})
    stocktake.start(db, admin, place.id)
    db.commit()
    for path in queues:
        page = document_fromstring(admin_client.get(path, params={"q": "Missing <item>"}).text)
        assert page.xpath("//*[@data-list-controls]")
        panel = one(page.xpath("//div[@class='card no-matches']"), path)
        assert "Missing <item>" in text(panel)
        reset = one(panel.xpath(".//a/@href"), "clear filters")
        assert reset == path + "?all=1"
        restored = document_fromstring(admin_client.get(reset).text)
        assert restored.xpath("//table/tbody/tr | //section[starts-with(@id, 'stockroom-')]")
    expression = params(term("name", "contains", "absent"))
    filters = {**expression, "state": "transit", "columns": "asset,status"}
    page = document_fromstring(admin_client.get("/moves", params=filters).text)
    reset = one(page.xpath("//a[@class='empty-inline__action']/@href"), "clear grouped filter")
    assert parse_qs(urlsplit(reset).query) == {"state": ["transit"], "columns": ["asset,status"], "all": ["1"]}
    assert a.asset_tag in admin_client.get(reset).text
    closed = document_fromstring(admin_client.get("/repairs?state=closed").text)
    assert closed.xpath("//a[@class='empty-inline__action']/@href") == ["/repairs?all=1"]
    list_views.save(db, admin, "moves", {"name": "Unmatched", "query": "q=unmatched", "default": "1"})
    db.commit()
    default = admin_client.get("/moves").text
    assert "No moves match" in default and "unmatched" in default
    assert a.asset_tag in admin_client.get("/moves?all=1").text
    saved = list_views.options(db, admin, "moves", "/moves")["views"][0]["href"]
    assert "No moves match" in admin_client.get(saved).text


@pytest.fixture
def take(db, admin, make_asset, modules_on):
    location = Location(name="Office")
    db.add(location)
    db.commit()
    found, wrong = make_asset(location_id=location.id), make_asset()
    make_asset(location_id=location.id)
    st = stocktake.start(db, admin, location.id)
    for asset in (found, wrong):
        stocktake.record_seen(db, admin, st, asset.asset_tag, "")
    stocktake.finish(db, admin, st)
    db.add(StockTakeResult(stock_take_id=st.id, asset_tag="REMOVED", outcome="removed"))
    db.commit()
    return st


def test_phone_results_and_selection(browser, admin_client, take):
    with browser.new_context() as context:
        _route_client(context, admin_client)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        for path in ("/stock-takes", f"/stock-takes/{take.id}/results"):
            page.goto("http://testserver" + path)
            for width, theme, density in combinations((390, 768, 1440, 3840), ("light", "dark"), ("comfortable", "compact")):
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate("attrs => Object.assign(document.documentElement.dataset, attrs)",
                              {"theme": theme, "density": density})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (path, width, theme, density)
                if width != 390:
                    continue
                if path == "/stock-takes":
                    assert page.locator("td[data-card=title] a").is_visible()
                else:
                    assert page.locator("table.is-stackable").count() == 4
                    assert page.locator("tbody td:not([data-label])").count() == 0
                    for action in ("move", "missing"):
                        form = page.locator(f"form[action$='/{action}']")
                        checkbox = form.locator("input[type=checkbox]")
                        checkbox.check()
                        assert checkbox.is_checked() and form.locator("button").is_visible()
                        checkbox.uncheck()
        assert not errors


def test_transit_summary_focus(browser, admin_client, db, make_asset):
    place = Location(name="Store")
    db.add(place)
    asset = make_asset()
    with browser.new_context(viewport={"width": 390, "height": 860}) as context:
        _route_client(context, admin_client)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.goto(f"http://testserver/assets/{asset.id}/move")
        # Reproduce an old form submitted after a change of stage.
        page.locator("#to_location_id").select_option(str(place.id))
        page.locator("#send_in_transit").check()
        asset.lifecycle_stage = "pending_disposal"
        db.commit()
        page.locator("form.form-sheet button[type=submit]").click()
        page.wait_for_selector("#form-errors:focus")
        page.locator("#form-errors a").click()
        assert page.locator("#send_in_transit:focus").count() == 1


def test_stock_take_links_and_controls_without_script(browser, admin_client, take):
    with browser.new_context(java_script_enabled=False, viewport={"width": 390, "height": 860}) as context:
        _route_client(context, admin_client)
        page = context.new_page()
        page.goto("http://testserver/stock-takes")
        page.locator("td[data-card=title] a").click(timeout=5000)
        page.wait_for_load_state("load")  # click does not wait for the stylesheet, and an unstyled page is wider
        assert page.url.endswith(f"/stock-takes/{take.id}/results")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator(".table-wrap > table > thead").count() == 4
        assert page.locator("form.results-form input[type=checkbox]").count() == 2


def test_missing_values_are_distinct_from_zero(db, admin_client, make_asset, make_contract, modules_on):
    location = Location(name="Depot", is_stockroom=True)
    db.add(location)
    db.commit()
    make_asset(location_id=location.id, lifecycle_stage="in_stock", model="Without minimum")
    for model, minimum in (("Zero", "0"), ("Spare", "3")):
        stockrooms.save_level(db, "admin", location.id, "hardware", model, minimum)
    categories.add(db, "Fixtures", "FIX", [], [], "admin")
    db.commit()
    stock = document_fromstring(admin_client.get("/stock").text)
    assert {text(c) for c in stock.xpath("//tbody/tr/td[4]")} == {"Not set", "0", "3"}
    page = document_fromstring(admin_client.get("/admin/categories").text)
    assert text(one(page.xpath("//tr[.//a[text()='Fixtures']]/td[3]"), "subtypes")) == "Not set"
    make_contract(name="No end")
    make_contract(name="Renew", end_date=today_utc() + timedelta(days=25), annual_cost=0)
    for path, name in (("/contracts", "No end"), ("/renewals", "Renew")):
        doc = document_fromstring(admin_client.get(path).text)
        row = one(doc.xpath("//tr[.//a[text()=$name]]", name=name), name)
        assert "Not set" in [text(c) for c in row.xpath("./td[@class='c-date']")]
        assert text(one(row.xpath("./td[@class='num']"), "cost")) == ("Not set" if name == "No end" else "£0.00")


def test_unavailable_list_and_field_give_safe_recovery(admin_client):
    for response, instruction in [
        (admin_client.get("/people/filter-values/hidden-field"), "Return to the list and choose another filter."),
        (admin_client.post("/list-views?action=/assets", data={"csrf_token": admin_client.csrf_token,
                                                              "key": "hidden-list"}), "Go to Home and choose another list."),
    ]:
        assert response.status_code == 403
        doc = document_fromstring(response.text)
        # The shell links to Report a problem with the submitted URL. The refusal
        # and its recovery action must not identify the field, list or access rules.
        main = one(doc.xpath("//main"), "error page")
        assert instruction in text(main)
        assert "hidden-field" not in text(doc) and "hidden-list" not in text(doc)
        assert main.xpath(".//a[@href='/' and text()='Go to Home']")
