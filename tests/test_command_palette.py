"""The command palette (2.32.0): its pages per level, the asset search route, the markup and the script's rules.

Core's tests. Those that need ee/ are in ee/tests/test_command_palette.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import event

from app.models import User
from app.platform.routes.help import PAGES
from app.platform.services import nav
from app.register.routes import search
from tests.html_query import asset_tags, one  # noqa: F401


pytestmark = pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): these pages belong to optional modules


APP_JS = (Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "app.js").read_text(encoding="utf-8")


def _client(app, db, role: str, email: str) -> TestClient:
    user = User(email=email, display_name=f"{role.title()} Person", role=role, is_active=True)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    return client


@pytest.fixture()
def viewer_client(app, db):
    return _client(app, db, "viewer", "viewer@example.test")


@pytest.fixture()
def staff_client(app, db):
    return _client(app, db, "staff", "staff@example.test")


def _hrefs(role):
    return [page["href"] for page in nav.palette_pages(role, problem_reports=False, telemetry_notice=False)]


@pytest.mark.parametrize("role", ["viewer", "editor", "admin"])
def test_every_go_to_entry_opens_for_that_level(app, db, admin_client, role):
    client = admin_client if role == "admin" else _client(app, db, role, f"{role}@example.test")
    def opens(href: str) -> bool:
        response = client.get(href)
        if href.startswith("/assets/area/"):  # an area is All assets filtered to it (#272): a redirect there
            return response.status_code == 303 and response.headers["location"].startswith("/assets?")
        return response.status_code == 200

    wrong = [href for href in _hrefs(role) if not opens(href)]
    assert wrong == []


def test_the_palette_is_rendered_for_viewers_and_up_with_their_pages_and_every_help_page(viewer_client, make_asset):
    make_asset(category="hardware")
    page = viewer_client.get("/assets").text
    doc = document_fromstring(page)
    dialog = one([d for d in doc.iter("dialog") if "palette" in d.classes], "command palette")
    combo = one(dialog.xpath(".//*[@role='combobox']"), "palette combobox")
    assert combo.get("aria-expanded") == "true" and combo.get("aria-controls") == "palette-list"
    box = one(doc.xpath("//*[@id='palette-list']"), "palette list")
    assert dialog in box.iterancestors() and "palette__list" in box.classes and box.get("role") == "listbox"
    options = dialog.xpath(".//*[@role='option']")
    assert options == box.xpath(".//a[@role='option']")
    expected = [
        p["href"] for p in nav.palette_pages("viewer", areas=["hardware"], problem_reports=False, telemetry_notice=False)
    ]
    assert [p for p in expected if p.startswith("/assets/area/") or p == "/software"] == [
        "/assets/area/hardware", "/software"]
    assert [a.get("href") for a in options] == expected + [f"/help/{slug}" for slug in PAGES]
    assert len({a.get("id") for a in options}) == len(options)
    for option in options:
        assert re.fullmatch(r"palette-[ph]-\d+", option.get("id", ""))
        assert option.get("aria-selected") == "false" and option.get("tabindex") == "-1"

    # The plain search form stays for no script. The palette opener starts hidden.
    bar = one([h for h in doc.iter("header") if "appbar" in h.classes], "path bar")
    form = one(bar.find_class("search-form"), "plain search")
    assert form.tag == "form" and form.get("role") == "search"
    assert form.get("method") == "get" and form.get("action") == "/search"
    opener = one(bar.xpath(".//button[@data-palette-open]"), "palette opener")
    assert opener.get("type") == "button" and "search-btn" in opener.classes and "hidden" in opener.attrib
    assert opener.get("aria-keyshortcuts") == "Control+K Meta+K"


def test_staff_get_the_plain_search_form_and_no_palette(staff_client):
    page = staff_client.get("/my-assets").text
    doc = document_fromstring(page)
    assert "data-palette" not in page and not doc.find_class("search-btn")
    assert one(doc.find_class("search-form"), "plain search").tag == "form"


def test_signed_out_pages_have_no_palette(client):
    assert "data-palette" not in client.get("/login").text


# ------------------------------------------------------------------ the asset search route
def test_search_needs_the_viewer_level(app, db, client, staff_client, viewer_client):
    assert staff_client.get("/search/assets?q=x").status_code == 403
    response = client.get("/search/assets?q=x")
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
    assert viewer_client.get("/search/assets?q=x").status_code == 200
    assert viewer_client.post("/search/assets", data={"q": "x"}).status_code == 405


def test_search_matches_what_the_asset_list_matches_in_its_order(viewer_client, make_asset):
    make_asset(name="Finance laptop", hostname="fin-01")
    make_asset(name="Desk phone", serial_number="SN-LAPX-9")
    make_asset(name="Printer", manufacturer="Laptronic")
    make_asset(name="Router", model="LAP-200")
    make_asset(name="Server", hostname="lap-host")
    make_asset(name="Unrelated")
    data = viewer_client.get("/search/assets?q=lap").json()
    listed = asset_tags(viewer_client.get("/assets?q=lap").text, r".+")
    assert [r["tag"] for r in data["results"]] == listed[: search.MAX_RESULTS]
    assert len(data["results"]) == 5 and data["more"] is False
    assert all(set(r) == {"tag", "name", "host", "href"} for r in data["results"])
    assert {r["name"] for r in data["results"]} == {"Finance laptop", "Desk phone", "Printer", "Router", "Server"}
    finance = next(r for r in data["results"] if r["name"] == "Finance laptop")
    assert finance["host"] == "fin-01" and re.fullmatch(r"/assets/\d+", finance["href"])


def test_search_shows_at_most_six_and_says_there_are_more(viewer_client, make_asset):
    for n in range(8):
        make_asset(name=f"Laptop {n}")
    data = viewer_client.get("/search/assets?q=laptop").json()
    assert len(data["results"]) == search.MAX_RESULTS == 6 and data["more"] is True


def test_search_treats_percent_and_underscore_literally_and_a_blank_query_finds_nothing(viewer_client, make_asset):
    make_asset(name="Disk 50% full")
    make_asset(name="Disk 5000")
    assert [r["name"] for r in viewer_client.get("/search/assets?q=50%25").json()["results"]] == ["Disk 50% full"]
    assert viewer_client.get("/search/assets?q=%20%20").json() == {"results": [], "more": False}
    assert viewer_client.get("/search/assets").json() == {"results": [], "more": False}


def test_search_answers_json_that_is_never_cached(viewer_client, make_asset):
    make_asset(name="<script>alert(1)</script> laptop")
    response = viewer_client.get("/search/assets?q=laptop")
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["results"][0]["name"] == "<script>alert(1)</script> laptop"


def test_search_costs_one_statement_whatever_the_number_of_matches(app, viewer_client, make_asset):
    def statements_for(query: str) -> list[str]:
        seen: list[tuple[str, object]] = []

        def record(conn, cursor, statement, params, context, executemany):
            seen.append((statement, params))

        event.listen(app.state.engine, "before_cursor_execute", record)
        try:
            assert viewer_client.get(f"/search/assets?q={query}").status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", record)
        return seen

    make_asset(name="Widget one")
    one = statements_for("widget")
    for n in range(12):
        make_asset(name=f"Widget {n}")
    many = statements_for("widget")
    assert len(many) == len(one)
    asset_statements = [(s, p) for s, p in many if "FROM assets" in s]
    assert len(asset_statements) == 1
    statement, params = asset_statements[0]
    assert "LIMIT" in statement and search.MAX_RESULTS + 1 in dict(params).values()  # one row more than shown


# ------------------------------------------------------------------ the script
def test_the_shortcut_needs_ctrl_or_cmd_and_results_are_built_as_text():
    block = APP_JS[APP_JS.index("command palette (2.32.0)"):]
    assert "!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey" in block
    assert 'fetch("/search/all?q=" + encodeURIComponent(query)' in block
    assert "textContent" in block and "innerHTML" not in block
    # A newer keystroke drops the request still in flight (after 3.19.1), and each request can be dropped.
    fetching = block[block.index("function fetchGroups"):block.index("function filter()")]
    assert fetching.index("search.abort()") < fetching.index("window.setTimeout")
    assert "new window.AbortController()" in fetching and "signal: search ? search.signal : undefined" in fetching
    assert '/^\\/(assets\\/[0-9]+|my-assets|teams\\/[0-9]+|contracts\\/[0-9]+|requests\\/[0-9]+|licences\\/[0-9]+|people\\/[0-9]+|suppliers\\/[0-9]+|(locations|search)\\?[^#\\s]*)$/.test(href)' in block  # only links the search page hands out
    assert "plainForm.hidden = true" in block and "opener.hidden = false" in block
