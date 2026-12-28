"""The filter builder's script (2.39.0, design call 27) and the two attributes the markup gives it.

The section of app.js that enhances the builder is checked as text and with `node --check`; the pages are
rendered with no script, which pins the markup the script hooks onto: the field list, the operator step, the
values form with its search, the live status line inside the panel and the capped-list marker. The command
palette section stays the file's last one, so the builder section sits between the 2.25.0 filter bar section
and the tables section.
"""
from __future__ import annotations

from tests.template_files import template_path
import html
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import User
from app.register.services import filter_values as fv
from tests.html_query import one, text

ROOT = Path(__file__).resolve().parent.parent
JS_PATH = ROOT / "app" / "static" / "js" / "app.js"
CSS_PATH = ROOT / "app" / "static" / "css" / "app.css"
MACRO_PATH = template_path("_macros.html")

BUILDER_HEAD = "// ---- filter builder (2.39.0)"
TABLES_HEAD = "// ---- tables: copy each column heading"
FILTERBAR_HEAD = "// ---- list filter bar"
CSS_HEAD = "/* ---------- Filter builder (2.39.0, issue 244) ---------- */"

_n = [0]


def _js() -> str:
    return JS_PATH.read_text(encoding="utf-8")


def _section() -> str:
    """The builder's own section: from its heading to the next section's heading."""
    src = _js()
    start = src.index(BUILDER_HEAD)
    return src[start:src.index(TABLES_HEAD, start)]


def _one_line(chunk: str) -> str:
    return " ".join(chunk.split())


def _css_block() -> str:
    css = CSS_PATH.read_text(encoding="utf-8")
    start = css.index(CSS_HEAD)
    return css[start:css.index("/* ---------- ", start + len(CSS_HEAD))]


def _css_rule(selector: str) -> str:
    block = _css_block()
    rule = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", block)
    assert rule, f"no rule for {selector} in the filter builder block"
    return _one_line(rule.group(1))


def _macro() -> str:
    text = MACRO_PATH.read_text(encoding="utf-8")
    start = text.index("{% macro filter_builder(")
    return text[start:text.index("endmacro %}", start)]


def _user(db, role: str = "viewer") -> User:
    _n[0] += 1
    user = User(email=f"fbjs{_n[0]}@example.test", display_name=f"Fb Person {_n[0]}", role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def _sign_in(app, user: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _page(client: TestClient, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, f"{url} -> {response.status_code}"
    return response.text


def _panel(doc):
    menu = one(doc.xpath("//*[@data-builder]/details[@data-builder-menu]"), "Add filter disclosure")
    panel = one(doc.xpath("//*[@data-builder-panel]"), "builder panel")
    assert panel.getparent() is menu
    return panel


def _assert_live_status(doc):
    """The live line must survive swapping the panel and closing its disclosure."""
    panel = _panel(doc)
    menu = panel.getparent()
    assert panel.getnext() is None and not (panel.tail or "").strip()
    status = one(doc.xpath("//*[@data-builder-status]"), "builder live status")
    assert menu.getnext() is status and not (menu.tail or "").strip()
    assert "visually-hidden" in status.classes and status.get("aria-live") == "polite"
    assert not len(status) and not text(status)


def _values_form(page: str):
    panel = _panel(document_fromstring(page))
    form = one(panel.xpath("//form[@data-builder-values]"), "builder values form")
    assert panel in form.iterancestors()
    assert form.get("method") == "get" and "fb-values" in form.classes
    return form.attrib


def _three_active_people(db) -> None:
    while db.query(User).filter(User.is_active.is_(True)).count() < 3:
        _user(db)


# ------------------------------------------------------------------ the script as code


def test_the_script_still_parses():
    done = subprocess.run(["node", "--check", str(JS_PATH)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_builder_section_is_there_once_between_the_filter_bar_and_the_tables():
    src = _js()
    assert src.count(BUILDER_HEAD) == 1
    assert src.index(FILTERBAR_HEAD) < src.index(BUILDER_HEAD) < src.index(TABLES_HEAD)
    assert src.index(TABLES_HEAD) < src.index("// ---- command palette")  # the palette stays the last section


def test_the_field_list_becomes_a_combobox_over_a_grouped_listbox():
    section = _section()
    for needle in ('"role", "combobox"', '"role", "listbox"', '"role", "option"', '"role", "group"',
                   '"role", "presentation"', '"aria-controls", "fb-fields"', '"aria-autocomplete", "list"',
                   '"aria-expanded"', '"aria-selected"', '"aria-labelledby"', "tabIndex = -1",
                   "aria-activedescendant"):
        assert needle in section, needle


def test_the_search_field_is_a_combobox_with_the_list_as_its_popup():
    section = _section()
    assert 'input.setAttribute("role", "combobox")' in section
    assert 'list.setAttribute("role", "listbox")' in section
    assert 'list.setAttribute("aria-labelledby", "fb-title")' in section
    assert 'input.hidden = false;' in section


def test_a_step_link_loads_the_servers_panel_in_place():
    section = _section()
    for needle in ("new DOMParser().parseFromString(text, \"text/html\")", "document.importNode(next, true)",
                   "current.replaceWith(next)", 'doc.querySelector("[data-builder-panel]")'):
        assert needle in section, needle


def test_a_link_is_fetched_and_a_failed_fetch_follows_the_link_as_a_page():
    section = _section()
    assert 'fetch(href, {credentials: "same-origin", headers: {Accept: "text/html"}})' in section
    assert "response.status !== 200" in section
    assert section.count("window.location.assign(href)") >= 3
    assert ".catch(function () {" in section


def test_an_answer_to_a_superseded_request_is_ignored():
    section = _section()
    assert "var request = 0;" in section
    assert "var mine = ++request;" in section
    assert section.count("if (mine !== request)") >= 3


def test_the_script_never_builds_markup_from_text():
    src = _js()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function", "document.write"):
        assert banned not in src, banned


def test_the_section_listens_for_the_events_the_builder_needs():
    section = _section()
    assert 'menu.addEventListener("toggle", function () {' in section
    assert 'input.addEventListener("input", filterFields);' in section
    assert 'input.addEventListener("keydown", function (event) {' in section
    assert 'row.addEventListener("click", function (event) {' in section
    assert 'search.form.addEventListener("submit", function (event) {' in section
    assert 'panel.querySelector("#fb-search")' in section
    assert 'panel.querySelector("[data-builder-valsearch]")' in section


def test_the_arrow_home_end_and_enter_keys_move_the_current_option():
    section = _section()
    assert "options[(at + step + options.length) % options.length]" in section   # wrapping among the visible ones
    assert 'event.key === "Home" ? options[0] : options[options.length - 1]' in section
    assert "setCurrent(panel, input, options[0] || null);" in section           # typing makes the first current
    assert 'input.setAttribute("aria-activedescendant", option.id);' in section


def test_the_section_captures_no_key_beyond_the_five():
    assert set(re.findall(r'event\.key === "([^"]+)"', _section())) == {"ArrowDown", "ArrowUp", "Home", "End",
                                                                       "Enter"}


def test_the_section_adds_nothing_for_the_key_that_already_closes_the_menu():
    assert "Escape" not in _section()


def test_the_status_line_counts_out_loud_400_ms_after_the_last_keystroke():
    section = _section()
    assert "var SPEAK = 400;" in section
    assert 'return n === 1 ? "1 " + word : n + " " + word + "s";' in section     # "1 field", "12 fields"
    assert 'say(row, plural("field", options.length));' in _one_line(section)
    assert 'say(row, plural("value", shown));' in _one_line(section)
    assert _one_line(section).count("window.clearTimeout(timer)") == 2


def test_only_a_shown_option_counts_and_a_group_without_one_is_hidden():
    section = _one_line(_section())
    assert 'return !group || !group.hidden;' in section
    assert 'link.hidden = !words.every(function (word) { return text.indexOf(word) !== -1; });' in section
    assert 'group.hidden = !group.querySelector(\'[role="option"]:not([hidden])\');' in section


def test_the_value_search_filters_the_tick_boxes_and_hides_an_empty_group():
    section = _one_line(_section())
    assert 'values.querySelectorAll(".fb-options").forEach(function (fieldset) {' in section
    assert 'label.hidden = !!text && label.textContent.toLowerCase().indexOf(text) === -1;' in section
    assert "fieldset.hidden = inFieldset === 0;" in section


def test_a_capped_value_list_asks_the_server_and_keeps_every_tick_made_before_the_search():
    section = _one_line(_section())
    assert "values.hasAttribute(\"data-builder-truncated\")" in section
    assert "new URLSearchParams(new FormData(search.form))" in section
    assert 'var hidden = document.createElement("input");' in section
    assert 'hidden.type = "hidden";' in section
    assert "form.appendChild(hidden);" in section
    assert "search.setSelectionRange(end, end);" in section


def test_an_uncapped_list_never_asks_the_server_and_only_filters_what_is_on_the_page():
    section = _one_line(_section())
    assert 'if (!values.hasAttribute("data-builder-truncated")) { say(row, plural("value", filterValues()));' in section


def test_focus_goes_to_the_field_search_or_to_the_steps_first_control():
    section = _section()
    assert 'if (search && panel.querySelector("[data-builder-fields]")) { return search; }' in section
    assert 'var op = panel.querySelector("[data-builder-op]");' in section
    assert 'input[type="checkbox"], input[type="text"], input[type="date"], input[type="number"]' in section
    assert 'var target = focusTarget(fresh);' in section


def test_a_chip_opens_the_menu_and_loads_its_edit_step_in_place():
    section = _section()
    assert "a.fchip__text" in section
    assert "if (fromChip && !menu.open) { menu.open = true; }" in section
    assert "follow(row, link.href, {openMenu: fromChip});" in section


def test_a_plain_click_only_and_no_second_handler_for_links_that_are_not_steps():
    section = _one_line(_section())
    assert "event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey" in section
    assert 'if (!link || link.tagName !== "A" || !link.href) { return; }' in section


def test_closing_the_menu_puts_the_panel_back_as_the_page_delivered_it():
    section = _section()
    assert "var initial = delivered.cloneNode(true);" in section
    assert "var deliveredStep = menu.open && !delivered.querySelector(\"[data-builder-fields]\");" in section
    assert "panel.replaceWith(initial.cloneNode(true));" in _one_line(section)


def test_the_script_adds_no_inline_style_and_no_script_of_its_own():
    section = _section()
    for banned in ("style.", "style=", "<script", "innerHTML"):
        assert banned not in section, banned


def test_the_status_line_and_the_capped_marker_come_from_the_markup():
    macro = _macro()
    assert '{% if b.step.values and b.step.values.truncated %} data-builder-truncated{% endif %}' in macro
    assert 'class="fb-values" data-builder-values' in macro
    assert '<p class="visually-hidden" data-builder-status aria-live="polite"></p>' in macro


def test_the_status_line_sits_after_the_panel_so_a_swap_never_replaces_it():
    macro = _macro()
    assert re.search(r'</div>\s*</details>\s*<p class="visually-hidden" data-builder-status aria-live="polite"></p>',
                     macro), "the live status line is not straight after the Add filter disclosure"
    panel = macro[macro.index("data-builder-panel"):macro.index("</details>")]
    assert "data-builder-status" not in panel


# ------------------------------------------------------------------ the CSS of the current option


def test_the_current_option_gets_a_three_pixel_accent_bar_and_a_tint():
    rule = _css_rule('.fb-group ul a[aria-selected="true"]')
    assert "background: var(--accent-tint)" in rule
    assert "box-shadow: inset 3px 0 0 var(--accent)" in rule


def test_the_field_search_keeps_the_two_pixel_accent_outline_as_its_focus_ring():
    rule = _css_rule('.add-filter__search[aria-expanded="true"]')
    assert "outline: 2px solid var(--accent)" in rule


def test_the_builder_css_block_still_holds_the_panel_it_was_written_for():
    block = _css_block()
    for selector in (".add-filter__title", ".fb-fields", ".fb-options", ".fb-valsearch", ".add-filter__foot"):
        assert selector in block, selector


# ------------------------------------------------------------------ the pages the script enhances


def test_the_asset_list_has_its_live_status_line_after_the_panel(admin_client, make_asset):
    make_asset(name="One")  # DDR-019: a list with nothing in it yet has no toolbar
    _assert_live_status(document_fromstring(_page(admin_client, "/assets")))


def test_a_capped_owner_list_marks_its_values_form(admin_client, db, monkeypatch):
    _three_active_people(db)
    monkeypatch.setattr(fv, "MAX_OPTIONS", 2)
    page = _page(admin_client, "/assets?fb=owner&fbop=is")
    assert "data-builder-truncated" in _values_form(page)


def test_an_uncapped_owner_list_leaves_its_values_form_unmarked(admin_client, db, monkeypatch):
    _three_active_people(db)
    monkeypatch.setattr(fv, "MAX_OPTIONS", 99)
    page = _page(admin_client, "/assets?fb=owner&fbop=is")
    assert "data-builder-truncated" not in _values_form(page)


def test_the_text_and_date_steps_render_without_the_capped_marker(admin_client, db):
    for url in ("/assets?fb=name&fbop=contains", "/assets?fb=warranty_end&fbop=before"):
        page = _page(admin_client, url)
        assert "data-builder-truncated" not in _values_form(page), url


# DDR-019: a list with nothing in it yet has no toolbar, so each bare list gets a record (or, for requests, a scope).
@pytest.mark.parametrize("url", ["/assets", "/contracts", "/requests?decision=approved", "/assets?fb=owner&fbop=is",
                                 "/contracts?fb=owner&fbop=is", "/requests?fb=decision&fbop=is"])
def test_every_builder_page_still_renders_the_panel_with_its_live_line(app, db, url, make_asset, make_contract):
    make_asset(name="One")
    make_contract(name="One")
    client = _sign_in(app, _user(db))
    _assert_live_status(document_fromstring(_page(client, url)))


def test_a_chips_edit_link_and_the_panel_survive_a_filtered_list(admin_client, db):
    viewer = _user(db)
    page = _page(admin_client, f"/assets?owner={viewer.id}")
    doc = document_fromstring(page)
    links = doc.xpath("//*[@data-builder]//li/a[@href]")
    edit = one([a for a in links if "fchip__text" in a.classes], "owner chip edit link")
    assert edit.get("href") and edit.get("aria-label", "").startswith("Change filter: Owner ")
    _assert_live_status(doc)
    assert "data-builder-truncated" not in html.unescape(page)
