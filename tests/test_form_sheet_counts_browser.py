"""After 3.19.1: a form section counts a group of tick boxes or radio buttons as one field (DDR-021's counts)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "app.js"

FORM = """<!doctype html><form class="form-sheet">
<fieldset><legend>Name</legend><input type="text" name="name" value="Weekly"></fieldset>
<fieldset><legend>Pairs</legend>
  <input type="checkbox" name="pairs" value="a" checked><input type="checkbox" name="pairs" value="b" checked>
  <input type="checkbox" name="pairs" value="c"></fieldset>
<fieldset><legend>Actions</legend>
  <input type="checkbox" name="action_a" data-sheet-group="actions">
  <input type="checkbox" name="action_b" data-sheet-group="actions">
  <input type="checkbox" name="alone">
  <input type="radio" name="level" value="view" checked><input type="radio" name="level" value="edit"></fieldset>
<p class="form-actions"><button type="submit" class="btn">Save</button></p>
</form>"""


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        chrome = os.getenv("ASSIZIO_PLAYWRIGHT_CHROME") or pw.chromium.executable_path
        if not Path(chrome).is_file():
            pytest.skip("Playwright Chromium binary is not installed")
        instance = pw.chromium.launch(executable_path=chrome)
        yield instance
        instance.close()


def test_a_group_of_choices_is_one_field(browser):
    page = browser.new_page()
    page.set_content(FORM)
    page.add_script_tag(path=str(APP_JS))
    counts = page.locator(".form-outline .form-outline-count")
    assert counts.all_inner_texts() == ["1/1", "1/1", "1/3"]
    assert page.locator(".form-filled").inner_text() == "3 fields filled"
    page.locator("[name=action_a]").check()
    page.locator("[name=action_b]").check()
    page.wait_for_function("document.querySelector('.form-filled').textContent === '4 fields filled'")
    assert counts.all_inner_texts() == ["1/1", "1/1", "2/3"]
    page.close()
