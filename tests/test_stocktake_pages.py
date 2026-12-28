"""Stock-take pages (#95; docs/RECS-LABELS-SPEC.md calls 13 to 17 and 19, Task X3): the list and start form, the scanning
page with typed and scanned codes (form and JSON answers), pause, resume and finish, the results with move and mark
missing, the CSV, clearing the missing mark, and the rules by role (Admin, Editor, Viewer, Staff, custom roles and a
tag-limited Editor).

The router is app/register/routes/stocktake.py (ROUTER_MODULES name ``stocktake``). Until the release owner adds it, the app
fixture here includes it, and the whole-app route rules from tests/test_route_security.py run over it too.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.platform.services import site
from app.models import Asset, AuditEvent, Location, StockTake, StockTakeItem, User, today_utc
from app.register.routes import stocktake as stock_routes
from app.register.services import tags
from tests.conftest import _test_router
from tests.html_query import one, text
from tests.test_confirmation_foundation import ACTOR, _user
from tests.test_notes_notify_foundation import _custom
from tests.test_route_security import (  # noqa: F401 - the whole-app rules, run over this router as well
    test_every_non_public_route_has_an_auth_dependency,
    test_every_protected_route_refuses_anonymous_callers,
    test_every_state_changing_route_has_the_csrf_dependency,
    test_every_state_changing_route_rejects_a_missing_csrf_token,
)
from tests import paid_rows

pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules

JSON = {"Accept": "application/json"}
INLINE = re.compile(r"""\son[a-z]+\s*=|<style|\sstyle\s*=""")


@pytest.fixture()
def app(settings):
    """The register app with this router included (until ROUTER_MODULES names it)."""
    from app.main import create_app

    application = create_app(settings)
    application.include_router(_test_router)
    application.include_router(stock_routes.router)
    engine = application.state.engine
    yield application
    engine.dispose()


@pytest.fixture()
def world(db, make_asset):
    people = {role: _user(db, f"{role}@example.test", role) for role in ("viewer", "editor", "staff")}
    people["admin"] = db.query(User).filter_by(email="admin@example.test").one()  # the bootstrap Admin
    head, store = Location(name="Head office"), Location(name="Store")
    db.add_all([head, store])
    db.commit()
    laptop = make_asset(name="Laptop one", category="hardware", location_id=head.id)
    server = make_asset(name="Server two", category="hardware", location_id=head.id)
    spreadsheet = make_asset(name="=SUM(1) risk", category="hardware", location_id=head.id)
    spare = make_asset(name="Spare drive", category="hardware", location_id=store.id)
    gone = make_asset(name="Printer", category="hardware", location_id=head.id)
    servers = tags.create_tag(db, "Servers", ACTOR)
    db.commit()
    assert tags.apply_form_tags(db, server, "Servers") == []
    db.commit()
    limited = _user(db, "limited@example.test", "editor")
    paid_rows.set_limits(db, [servers.id], ACTOR, user=limited)
    db.commit()
    people["limited"] = limited
    people["runner"] = _custom(db, "Runner", {"areas": {"assets": "edit"}, "actions": ["run_stock_takes"]})
    people["filer"] = _custom(db, "Filer", {"areas": {"assets": "edit"}, "actions": []})
    people["blind"] = _custom(db, "Blind", {"areas": {}, "actions": ["run_stock_takes"]})
    db.commit()
    return {"people": people, "head": head, "store": store, "laptop": laptop, "server": server,
            "spreadsheet": spreadsheet, "spare": spare, "gone": gone}


def _client(app, person) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{person.id}")
    assert response.status_code == 200, response.text
    client.csrf_token = response.json()["csrf"]
    return client


@pytest.fixture()
def clients(app, world):
    return {role: _client(app, person) for role, person in world["people"].items()}


def _f(client, **fields) -> dict:
    return {**fields, "csrf_token": client.csrf_token}


def _start(client, location_id=None) -> int:
    value = "" if location_id is None else str(location_id)
    response = client.post("/stock-takes/new", data=_f(client, location_id=value))
    assert response.status_code == 303, response.text
    return int(response.headers["location"].rsplit("/", 1)[1])


def _seen(client, st: int, code: str):
    return client.post(f"/stock-takes/{st}/seen", data=_f(client, code=code))


def _seen_json(client, st: int, code: str):
    return client.post(f"/stock-takes/{st}/seen", data=_f(client, code=code), headers=JSON)


def _flash(client, path: str) -> str:
    return client.get(path).text


def _no_inline(html: str) -> None:
    assert INLINE.search(html) is None, INLINE.search(html).group(0)


def _post(page, action):
    return one(document_fromstring(page).xpath("//form[@method='post'][@action=$url]", url=action), action)


def _assert_seen(page, st, count):
    href = f"/stock-takes/{st}"
    row = one(document_fromstring(page).xpath("//tbody/tr[td//a[@href=$url]]", url=href), href)
    headings = [text(th) for th in row.xpath("ancestor::table[1]/thead/tr/th[@scope='col']")]
    assert headings.count("Seen") == 1
    cells = dict(zip(headings, row.findall("td")[:len(headings)], strict=True))  # DDR-018: the card cells follow the columns
    assert "num" in cells["Seen"].classes and text(cells["Seen"]) == str(count)


# --------------------------------------------------------------------------- list and start, by role

def test_the_list_and_the_start_form_by_role(app, db, world, clients):
    editor = clients["editor"]
    page = editor.get("/stock-takes")
    assert page.status_code == 200
    form = _post(page.text, "/stock-takes/new")
    select = one(form.xpath(".//select[@name='location_id']"), "stock-take locations")
    assert text(one(form.xpath(".//label[@for=$id]", id=select.get("id")), "location label")) == "Location"
    assert text(one(select.xpath(".//option[@value='']"), "all locations")) == "Any location"
    head = one(select.xpath(".//option[@value=$id]", id=str(world["head"].id)), "head office")
    assert text(head) == "Head office"
    viewer = clients["viewer"]
    page = viewer.get("/stock-takes")
    assert page.status_code == 200 and "/stock-takes/new" not in page.text and "Any location" not in page.text
    assert viewer.post("/stock-takes/new", data=_f(viewer, location_id="")).status_code == 403
    assert clients["staff"].get("/stock-takes").status_code == 403
    assert clients["staff"].post("/stock-takes/new", data=_f(clients["staff"], location_id="")).status_code == 403
    assert clients["admin"].get("/stock-takes").status_code == 200


def test_custom_roles_need_the_action_and_the_view(app, world, clients):
    runner, filer, blind = clients["runner"], clients["filer"], clients["blind"]
    page = runner.get("/stock-takes")
    assert page.status_code == 200
    _post(page.text, "/stock-takes/new")
    page = filer.get("/stock-takes")
    assert page.status_code == 200 and "/stock-takes/new" not in page.text
    assert filer.post("/stock-takes/new", data=_f(filer, location_id="")).status_code == 403
    assert runner.post("/stock-takes/new", data=_f(runner, location_id="")).status_code == 303
    assert blind.get("/stock-takes").status_code == 403  # the action without the view is not enough to read
    refused = blind.post("/stock-takes/new", data=_f(blind, location_id=""))  # the action passes the route; the service says no
    assert refused.status_code == 303
    assert "You cannot run stock-takes." in _flash(blind, "/account")  # the list itself is refused, so the flash waits


def test_start_with_any_location_and_refused_locations(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor)
    db.expire_all()
    assert db.get(StockTake, st).location_id is None
    assert "any location" in editor.get(f"/stock-takes/{st}").text
    for bad in ("abc", "999999"):
        response = editor.post("/stock-takes/new", data=_f(editor, location_id=bad))
        assert response.status_code == 303 and response.headers["location"] == "/stock-takes"
        assert "Choose a location from the list." in _flash(editor, "/stock-takes")


# --------------------------------------------------------------------------- scanning: typed, scanned, JSON

def test_typed_and_scanned_codes_and_the_json_answer(app, db, world, clients):
    site.save_register_address(db, "http://testserver", False, "tests")  # links are read by the saved address only
    db.commit()
    editor = clients["editor"]
    head, laptop, server, spare = world["head"], world["laptop"], world["server"], world["spare"]
    st = _start(editor, head.id)
    url = f"/stock-takes/{st}"
    response = _seen(editor, st, laptop.asset_tag.lower())  # typed, lower case: the service upper-cases it
    assert response.status_code == 303 and response.headers["location"] == url
    assert f"{laptop.asset_tag} Laptop one seen" in _flash(editor, url)
    _seen(editor, st, laptop.asset_tag)
    assert f"{laptop.asset_tag} Laptop one already seen" in _flash(editor, url)
    _seen(editor, st, f"http://testserver/a/{server.asset_tag}")  # a scanned link of this register
    assert f"{server.asset_tag} Server two seen" in _flash(editor, url)
    _seen(editor, st, f"https://elsewhere.example/a/{spare.asset_tag}")  # another site's link: refused
    assert "not one of this register" in _flash(editor, url)
    _seen(editor, st, "no way!")
    assert "Type an asset tag" in _flash(editor, url)
    _seen(editor, st, "HW-999999")
    assert "No asset HW-999999 that you can see." in _flash(editor, url)
    answer = _seen_json(editor, st, spare.asset_tag)  # the spare is recorded elsewhere: wrong place, still seen
    assert answer.status_code == 200 and answer.headers["content-type"].startswith("application/json")
    body = answer.json()
    assert set(body) == {"ok", "message", "tag", "name", "found", "wrong", "total"}
    assert body == {"ok": True, "message": f"{spare.asset_tag} Spare drive seen", "tag": spare.asset_tag,
                    "name": "Spare drive", "found": 2, "wrong": 1, "total": 3}
    refused = _seen_json(editor, st, "not a tag!")
    assert refused.status_code == 422 and refused.headers["content-type"].startswith("application/json")
    assert refused.json()["ok"] is False and "Type an asset tag" in refused.json()["message"]
    missing = _seen_json(editor, 999999, laptop.asset_tag)
    assert missing.status_code == 404 and missing.json()["ok"] is False
    db.expire_all()
    items = {i.asset_tag: i for i in db.query(StockTakeItem).filter_by(stock_take_id=st)}
    assert items[laptop.asset_tag].how == "typed" and items[server.asset_tag].how == "scan"
    assert items[spare.asset_tag].how == "typed"
    assert len(items) == 3  # the refused codes recorded nothing


def test_the_scanning_page_offers_the_camera_only_with_script(app, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    page = editor.get(f"/stock-takes/{st}").text
    form = _post(page, f"/stock-takes/{st}/seen")
    one(form.xpath(".//input[@name='code'][@id='f-code']"), "asset tag input")
    assert text(one(form.xpath(".//label[@for='f-code']"), "code label")) == "Asset tag"
    assert "autofocus" not in page
    camera = one(document_fromstring(page).xpath("//*[@data-camera][@hidden]"), "hidden camera")
    assert camera.xpath(".//video")
    assert text(one(camera.xpath(".//button[@data-start]"), "start button")) == "Start camera"
    one(camera.xpath(".//*[@data-scan-result][@aria-live='polite']"), "polite scan result")
    scripts = document_fromstring(page).xpath("//script[@defer]/@src")
    assert any(re.fullmatch(r"/static/vendor/jsqr/jsQR\.js\?v=[0-9a-f]{12}", src) for src in scripts)
    assert any(re.fullmatch(r"/static/js/stocktake\.js\?v=[0-9a-f]{12}", src) for src in scripts)
    assert page.index("jsQR.js") < page.index("stocktake.js")
    for html in (page, clients["viewer"].get(f"/stock-takes/{st}").text, editor.get("/stock-takes").text):
        _no_inline(html)
    viewer_page = clients["viewer"].get(f"/stock-takes/{st}").text
    assert not document_fromstring(viewer_page).xpath("//*[@action=$url]", url=f"/stock-takes/{st}/seen")
    assert "stocktake.js" not in viewer_page


# --------------------------------------------------------------------------- pause, resume and finish

def test_pause_resume_and_finish(app, db, world, clients):
    editor, viewer = clients["editor"], clients["viewer"]
    laptop = world["laptop"]
    st = _start(editor, world["head"].id)
    assert editor.post(f"/stock-takes/{st}/pause", data=_f(editor)).status_code == 303
    paused = editor.get(f"/stock-takes/{st}").text
    assert "This stock-take is paused" in paused
    assert not document_fromstring(paused).xpath("//*[@action=$url]", url=f"/stock-takes/{st}/seen")
    refused = _seen_json(editor, st, laptop.asset_tag)
    assert refused.status_code == 422 and refused.json()["message"] == "Resume the stock-take first."
    assert editor.post(f"/stock-takes/{st}/resume", data=_f(editor)).status_code == 303
    _post(editor.get(f"/stock-takes/{st}").text, f"/stock-takes/{st}/seen")
    assert _seen(editor, st, laptop.asset_tag).status_code == 303
    assert editor.post(f"/stock-takes/{st}/finish", data=_f(editor)).status_code == 303  # no confirm: not finished
    db.expire_all()
    assert db.get(StockTake, st).status == "open"
    assert "Tick the box" in _flash(editor, f"/stock-takes/{st}")
    done = editor.post(f"/stock-takes/{st}/finish", data=_f(editor, confirm="1"))
    assert done.status_code == 303 and done.headers["location"] == f"/stock-takes/{st}/results"
    db.expire_all()
    stock_take = db.get(StockTake, st)
    assert stock_take.status == "finished" and stock_take.finished_by == "editor@example.test"
    assert editor.get(f"/stock-takes/{st}").headers["location"] == f"/stock-takes/{st}/results"
    assert _seen_json(editor, st, world["server"].asset_tag).json()["message"] == "This stock-take is finished."
    assert editor.post(f"/stock-takes/{st}/pause", data=_f(editor)).status_code == 303
    assert "This stock-take is finished." in _flash(editor, f"/stock-takes/{st}/results")
    assert viewer.get(f"/stock-takes/{st}/results").status_code == 200
    assert "Finished by" in viewer.get(f"/stock-takes/{st}/results").text
    assert "Finished" in viewer.get("/stock-takes").text


def test_unknown_stock_take_is_not_found(app, clients):
    editor = clients["editor"]
    assert editor.get("/stock-takes/999999").status_code == 404
    assert editor.get("/stock-takes/999999/results").status_code == 404
    assert editor.post("/stock-takes/999999/pause", data=_f(editor)).status_code == 404


# --------------------------------------------------------------------------- results, move and mark missing

def test_results_lists_move_and_mark_missing(app, db, world, clients):
    editor, viewer = clients["editor"], clients["viewer"]
    head, laptop, spare, gone = world["head"], world["laptop"], world["spare"], world["gone"]
    laptop.missing_since, laptop.missing_stock_take_id = date(2026, 11, 1), None
    db.commit()
    st = _start(editor, head.id)
    _seen(editor, st, laptop.asset_tag)
    _seen(editor, st, spare.asset_tag)
    results = editor.get(f"/stock-takes/{st}/results").text
    assert "Found (1)" in results and "Wrong place (1)" in results and "Missing (3)" in results
    move = _post(results, f"/stock-takes/{st}/move")
    assert text(one(move.xpath(".//button[@type='submit']"), "move button")) == "Move to Head office"
    assert not document_fromstring(results).xpath("//*[@action=$url]", url=f"/stock-takes/{st}/missing")
    assert "Finish the stock-take to mark these as missing." in results
    _no_inline(results)
    viewer_results = viewer.get(f"/stock-takes/{st}/results").text
    assert "Found (1)" in viewer_results and "Move to" not in viewer_results
    doc = document_fromstring(viewer_results)
    for operation in ("move", "missing"):
        assert not doc.xpath("//*[@action=$url]", url=f"/stock-takes/{st}/{operation}")
    assert not doc.xpath("//*[@name='ids']")
    refused = viewer.post(f"/stock-takes/{st}/move", data=_f(viewer, ids=[str(spare.id)]))
    assert refused.status_code == 403
    moved = editor.post(f"/stock-takes/{st}/move", data=_f(editor, ids=[str(spare.id), "abc", ""]))
    assert moved.status_code == 303 and moved.headers["location"] == f"/stock-takes/{st}/results"
    db.expire_all()
    assert db.get(Asset, spare.id).location_id == head.id
    event = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=spare.id).order_by(AuditEvent.id).all()[-1]
    assert event.summary == f"Moved to Head office after stock-take {st}" and event.changes == {"location": ["Store", "Head office"]}
    assert "Moved 1 asset to Head office." in _flash(editor, f"/stock-takes/{st}/results")
    early = editor.post(f"/stock-takes/{st}/missing", data=_f(editor, ids=[str(gone.id)]))
    assert early.status_code == 303
    assert "Finish the stock-take first." in _flash(editor, f"/stock-takes/{st}/results")
    db.expire_all()
    assert db.get(Asset, gone.id).missing_since is None
    assert editor.post(f"/stock-takes/{st}/finish", data=_f(editor, confirm="1")).status_code == 303
    results = editor.get(f"/stock-takes/{st}/results").text
    missing = _post(results, f"/stock-takes/{st}/missing")
    assert text(one(missing.xpath(".//button[@type='submit']"), "missing button")) == "Mark as missing"
    viewer_page = viewer.get(f"/stock-takes/{st}/results").text
    assert not document_fromstring(viewer_page).xpath("//*[@action=$url]", url=f"/stock-takes/{st}/missing")
    marked = editor.post(f"/stock-takes/{st}/missing", data=_f(editor, ids=[str(gone.id), "x y", "12345678901234"]))
    assert marked.status_code == 303
    db.expire_all()
    gone_row = db.get(Asset, gone.id)
    assert gone_row.missing_since == today_utc() and gone_row.missing_stock_take_id == st
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=gone.id).filter(
        AuditEvent.summary == f"Marked missing after stock-take {st} at Head office").count() == 1
    assert "Marked 1 asset as missing." in _flash(editor, f"/stock-takes/{st}/results")
    # Seen in a stock-take: the old missing mark goes, and the History line says so (one per seen asset).
    db.expire_all()
    assert db.get(Asset, laptop.id).missing_since is None
    seen_on = db.query(StockTakeItem).filter_by(stock_take_id=st, asset_id=laptop.id).one().seen_at
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=laptop.id).filter(
        AuditEvent.summary == f"Seen in stock-take {st} at Head office on {seen_on:%d %b %Y}").count() == 1


def test_a_stock_take_with_no_location_has_no_missing_list(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor)
    _seen(editor, st, world["spare"].asset_tag)
    results = editor.get(f"/stock-takes/{st}/results").text
    assert "Found (1)" in results and "Wrong place (0)" in results
    assert "This stock-take has no location, so nothing can be missing from it." in results
    assert "Move to" not in results


# --------------------------------------------------------------------------- CSV

def test_the_csv_has_the_three_lists_and_neutralises_formulas(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    _seen(editor, st, world["spreadsheet"].asset_tag)
    _seen(editor, st, world["spare"].asset_tag)
    response = editor.get(f"/stock-takes/{st}/results.csv")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith("attachment; filename=\"stock-take-%d-" % st)
    rows = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert rows[0] == ["Result", "Tag", "Name", "Recorded location", "Seen at", "Seen by", "How"]
    names = [row[2] for row in rows[1:]]
    assert "'=SUM(1) risk" in names and "=SUM(1) risk" not in names
    for row in rows[1:]:
        for cell in row:
            assert cell[:1] not in ("=", "+", "-", "@")
    labels = {row[0] for row in rows[1:]}
    assert labels == {"Found", "Wrong place", "Missing"}
    assert [row[0] for row in rows[1:] if row[1] == world["spare"].asset_tag] == ["Wrong place"]
    assert clients["viewer"].get(f"/stock-takes/{st}/results.csv").status_code == 200
    assert clients["staff"].get(f"/stock-takes/{st}/results.csv").status_code == 403
    assert clients["blind"].get(f"/stock-takes/{st}/results.csv").status_code == 403


# --------------------------------------------------------------------------- clear missing

def test_clear_the_missing_mark_on_the_asset(app, db, world, clients):
    editor, viewer, limited = clients["editor"], clients["viewer"], clients["limited"]
    gone, server, laptop = world["gone"], world["server"], world["laptop"]
    gone.missing_since, gone.missing_stock_take_id = date(2026, 11, 1), None
    server.missing_since = date(2026, 11, 2)
    db.commit()
    response = editor.post(f"/assets/{gone.id}/missing/clear", data=_f(editor))
    assert response.status_code == 303 and response.headers["location"] == f"/assets/{gone.id}"
    db.expire_all()
    assert db.get(Asset, gone.id).missing_since is None
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=gone.id, summary="Cleared the missing mark").count() == 1
    assert viewer.post(f"/assets/{server.id}/missing/clear", data=_f(viewer)).status_code == 403
    assert limited.post(f"/assets/{laptop.id}/missing/clear", data=_f(limited)).status_code == 404  # outside the limit
    assert limited.post(f"/assets/{server.id}/missing/clear", data=_f(limited)).status_code == 303
    db.expire_all()
    assert db.get(Asset, server.id).missing_since is None
    assert editor.post("/assets/999999/missing/clear", data=_f(editor)).status_code == 404


def test_the_clear_missing_partial_shows_only_to_editors(app, db, world):
    gone = world["gone"]
    take = StockTake(location_id=world["head"].id, location_name="Head office", status="finished", started_by=ACTOR,
                     finished_by=ACTOR)
    db.add(take)
    db.commit()
    gone.missing_since, gone.missing_stock_take_id = date(2026, 11, 1), take.id
    db.commit()
    template = app.state.templates.get_template("_missing_clear.html")
    shown = template.render(asset=gone, csrf_token="tok", can=lambda area, level="view": True)
    form = _post(shown, f"/assets/{gone.id}/missing/clear")
    assert f"Missing since 01 Nov 2026 (stock-take {take.id})" in shown
    token = one(form.xpath(".//input[@type='hidden'][@name='csrf_token']"), "clear missing token")
    assert token.get("value") == "tok"
    assert template.render(asset=gone, csrf_token="tok", can=lambda area, level="view": False).strip() == ""
    gone.missing_since = None
    assert template.render(asset=gone, csrf_token="tok", can=lambda area, level="view": True).strip() == ""


# --------------------------------------------------------------------------- tag-limited Editor

def test_a_tag_limited_editor_sees_only_their_part(app, db, world, clients):
    admin, limited = clients["admin"], clients["limited"]
    laptop, server = world["laptop"], world["server"]
    st = _start(admin, world["head"].id)
    _seen(admin, st, laptop.asset_tag)  # recorded by an unlimited Admin
    typed = _seen(limited, st, laptop.asset_tag)
    assert typed.status_code == 303
    assert f"No asset {laptop.asset_tag} that you can see." in _flash(limited, f"/stock-takes/{st}")
    assert _seen_json(limited, st, laptop.asset_tag).json()["ok"] is False
    assert _seen(limited, st, server.asset_tag).status_code == 303
    results = limited.get(f"/stock-takes/{st}/results").text
    assert server.asset_tag in results and laptop.asset_tag not in results
    assert "Found (1)" in results
    assert "Printer" not in results and "=SUM(1) risk" not in results  # the head office assets it cannot see
    csv_text = limited.get(f"/stock-takes/{st}/results.csv").text
    assert laptop.asset_tag not in csv_text and server.asset_tag in csv_text
    assert "Seen by" in csv_text
    _assert_seen(admin.get("/stock-takes").text, st, 2)
    _assert_seen(limited.get("/stock-takes").text, st, 1)


# --------------------------------------------------------------------------- JavaScript off and the rules

def test_the_pages_work_as_plain_forms_and_links(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    list_page = editor.get("/stock-takes").text
    assert document_fromstring(list_page).xpath("//a[@href=$url]", url=f"/stock-takes/{st}")
    scan = editor.get(f"/stock-takes/{st}").text
    _post(scan, f"/stock-takes/{st}/seen")
    _post(scan, f"/stock-takes/{st}/pause")
    finish = _post(scan, f"/stock-takes/{st}/finish")
    box = one(finish.xpath(".//input[@type='checkbox'][@name='confirm'][@required]"), "finish confirmation")
    assert text(one(box.xpath("ancestor::label"), "finish label"))
    assert document_fromstring(scan).xpath("//a[@href=$url]", url=f"/stock-takes/{st}/results")
    for html in (list_page, scan, editor.get(f"/stock-takes/{st}/results").text):
        _no_inline(html)
    _no_inline(clients["admin"].get("/stock-takes").text)
    assert "Stock-take not found" not in scan


def test_the_list_counts_each_seen_asset_once(app, db, world, clients):
    editor = clients["editor"]
    st = _start(editor, world["head"].id)
    _seen(editor, st, world["laptop"].asset_tag)
    _seen(editor, st, world["laptop"].asset_tag)
    _seen(editor, st, world["server"].asset_tag)
    page = editor.get("/stock-takes").text
    _assert_seen(page, st, 2)


# --------------------------------------------------------------------------- #369 pause, resume and finish

def test_a_tag_limited_editor_cannot_pause_resume_or_finish_a_stock_take_holding_hidden_assets(db, world, clients):
    admin, limited = clients["admin"], clients["limited"]
    st = _start(admin)
    _seen(admin, st, world["laptop"].asset_tag)  # outside the limited person's tags
    _seen(admin, st, world["server"].asset_tag)
    for action in ("pause", "resume", "finish"):
        limited.post(f"/stock-takes/{st}/{action}", data=_f(limited, confirm="1"))
    db.expire_all()
    row = db.get(StockTake, st)
    assert row.status == "open" and row.finished_at is None
    assert "outside your access" in _flash(limited, f"/stock-takes/{st}")
    assert not [e for e in db.query(AuditEvent) if "Seen in stock-take" in (e.summary or "")]
    assert admin.post(f"/stock-takes/{st}/pause", data=_f(admin)).status_code == 303
    db.expire_all()
    assert db.get(StockTake, st).status == "paused"


def test_a_tag_limited_editor_can_run_a_stock_take_that_holds_only_their_assets(db, world, clients):
    limited = clients["limited"]
    st = _start(limited)
    _seen(limited, st, world["server"].asset_tag)
    limited.post(f"/stock-takes/{st}/pause", data=_f(limited))
    db.expire_all()
    assert db.get(StockTake, st).status == "paused"
    limited.post(f"/stock-takes/{st}/resume", data=_f(limited))
    limited.post(f"/stock-takes/{st}/finish", data=_f(limited, confirm="1"))
    db.expire_all()
    assert db.get(StockTake, st).status == "finished"


def test_only_the_scanning_page_may_use_the_camera(app, db, world, clients):
    """#367: camera=(self) on GET /stock-takes/{id} only; every other page keeps camera=()."""
    editor = clients["editor"]
    st = _start(editor)
    page = editor.get(f"/stock-takes/{st}")
    assert page.status_code == 200
    assert page.headers["Permissions-Policy"].startswith("camera=(self)")
    assert editor.get("/stock-takes").headers["Permissions-Policy"].startswith("camera=()")
    assert editor.get(f"/stock-takes/{st}/results").headers["Permissions-Policy"].startswith("camera=()")


def test_unicode_digits_and_out_of_range_ids_never_raise_on_stocktake_routes(app, db, world, clients):
    editor = clients["editor"]
    head, spare, gone = world["head"], world["spare"], world["gone"]
    for bad_loc in ("²", "0", "-1", "99999999999999"):
        resp = editor.post("/stock-takes/new", data=_f(editor, location_id=bad_loc))
        assert resp.status_code == 303 and resp.headers["location"] == "/stock-takes", bad_loc
        assert "Choose a location from the list." in _flash(editor, "/stock-takes"), bad_loc
    st = _start(editor, head.id)
    _seen(editor, st, spare.asset_tag)
    moved = editor.post(f"/stock-takes/{st}/move",
                        data=_f(editor, ids=[str(spare.id), "²", "0", "-1", "99999999999999"]))
    assert moved.status_code == 303
    db.expire_all()
    assert db.get(Asset, spare.id).location_id == head.id
    assert editor.post(f"/stock-takes/{st}/finish", data=_f(editor, confirm="1")).status_code == 303
    marked = editor.post(f"/stock-takes/{st}/missing",
                         data=_f(editor, ids=[str(gone.id), "²", "0", "-1", "99999999999999"]))
    assert marked.status_code == 303
    db.expire_all()
    assert db.get(Asset, gone.id).missing_since == today_utc()



def test_the_stock_take_list_is_phone_cards_and_the_chip_shows_only_until_finished(app, db, world, clients):
    """DDR-018: where it was taken is the title, linking to the stock-take; the status chip goes once it is finished."""
    editor = clients["editor"]
    open_id = _start(editor, world["head"].id)
    done_id = _start(editor)
    db.get(StockTake, done_id).status = "finished"
    db.commit()
    doc = document_fromstring(editor.get("/stock-takes").text)
    table = one(doc.xpath("//table[contains(concat(' ', @class, ' '), ' is-cards ')]"), "stock-take cards table")
    rows = table.xpath("./tbody/tr")
    assert len(rows) == 2 and all(len(row.xpath("./td[@data-card='title']")) == 1 for row in rows)
    running = one([row for row in rows if row.xpath(f".//td[@data-card='title']/a[@href='/stock-takes/{open_id}']")], "open stock-take")
    finished = one([row for row in rows if row.xpath(f".//td[@data-card='title']/a[@href='/stock-takes/{done_id}/results']")], "finished stock-take")
    assert text(running.xpath("./td[@data-card='title']")[0]) == "Head office"
    assert "0 assets seen" in text(running.xpath("./td[@class='card-summary']")[0])
    assert text(running.xpath("./td[@class='card-chip']")[0]) == "In progress"
    assert text(finished.xpath("./td[@class='card-chip']")[0]) == ""
