"""The panel script's pure rules under Node (2.40.0, docs/SIDE-PANELS-SPEC.md, design calls 3, 5, 7, 8 and 9): which
links open a panel, what a response leads to, which attributes a summary copy keeps, and which history entries the
script owns. The browser part is checked by dev/probes/aurora_keyboard.py."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "panels.js"
ORIGIN = "https://register.example.test"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")

RUNNER = """
const api = require(process.argv[1]);
const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = cases.map(([fn, args]) => {
  const value = typeof api[fn] === 'function' ? api[fn](...args) : api[fn];
  return value === undefined ? null : value;
});
process.stdout.write(JSON.stringify(out));
"""


def _run(cases: list) -> list:
    done = subprocess.run(["node", "-e", RUNNER, str(SCRIPT)], input=json.dumps(cases), capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_record_paths_are_exactly_one_of_the_five_kinds_on_the_same_origin():
    good = ["/assets/12", "/people/3", "/contracts/9", "/suppliers/4", "/requests/77", f"{ORIGIN}/assets/12"]
    bad = ["/assets/12/edit", "/assets/12?tab=history", "/assets/12#top", "/assets/new", "/assets/", "/assets",
           "/teams/2", "/licences/1", "/locations/1", "https://evil.example/assets/1", "//evil.example/assets/1",
           "javascript:alert(1)", "/assets/1%2F..%2F..", "/assets/12345678901", "", "/ASSETS/1",
           "https://u" + ":p@register.example.test/assets/1", "/assets/1/", "/people?q=x"]
    results = _run([["recordPath", [href, ORIGIN]] for href in good + bad])
    assert results[:len(good)] == ["/assets/12", "/people/3", "/contracts/9", "/suppliers/4", "/requests/77",
                                   "/assets/12"]
    assert results[len(good):] == [None] * len(bad)


def test_kinds():
    assert _run([["kindOf", ["/people/1"]], ["kindOf", ["/teams/1"]], ["KINDS", []]]) == [
        "people", None, ["assets", "people", "contracts", "suppliers", "requests"]]


def test_only_the_same_records_edit_page_is_copied_into_the_foot():
    cases = [["editPathFor", ["/assets/12", "/assets/12/edit", ORIGIN]],
             ["editPathFor", ["/assets/12", f"{ORIGIN}/assets/12/edit", ORIGIN]],
             ["editPathFor", ["/assets/12", "/assets/13/edit", ORIGIN]],
             ["editPathFor", ["/assets/12", "/assets/12/delete", ORIGIN]],
             ["editPathFor", ["/assets/12", "/assets/12/edit?x=1", ORIGIN]],
             ["editPathFor", ["/assets/12", "https://evil.example/assets/12/edit", ORIGIN]],
             ["editPathFor", ["/teams/1", "/teams/1/edit", ORIGIN]]]
    assert _run(cases) == [True, True, False, False, False, False, False]


def test_responses_lead_to_content_a_refusal_or_the_whole_window():
    cases = [["classify", [{"type": "basic", "status": 200}]],
             ["classify", [{"type": "opaqueredirect", "status": 0}]],
             ["classify", [{"type": "basic", "status": 403}]],
             ["classify", [{"type": "basic", "status": 404}]],
             ["classify", [{"type": "basic", "status": 500}]],
             ["classify", [{"type": "basic", "status": 303}]],
             ["classify", [{"type": "basic", "status": 401}]],
             ["classify", [None]]]
    assert _run(cases) == ["content", "page", "refused", "missing", "page", "page", "page", "page"]


def test_summary_copies_lose_event_attributes_styles_and_script_urls():
    keep = [["class", "record"], ["href", "/assets/1"], ["href", "#identity"], ["aria-label", "x"], ["id", "a"],
            ["src", "/static/icons/sprite.svg"], ["data-panel-summary", ""], ["title", "javascript: is text here"]]
    drop = [["onclick", "x()"], ["ONMOUSEOVER", "x()"], ["onfocus", ""], ["style", "color:red"],
            ["href", "javascript:alert(1)"], ["href", " JaVaScRiPt:alert(1)"], ["href", "java\tscript:alert(1)"],
            ["href", "java\nscript:alert(1)"], ["href", "data:text/html,<script>"], ["src", "data:image/svg+xml,x"],
            ["action", "javascript:x"], ["formaction", "javascript:x"], ["xlink:href", "javascript:x"],
            ["href", "vbscript:x"], ["srcdoc", "<script>"]]
    results = _run([["keepAttribute", pair] for pair in keep + drop])
    assert results[:len(keep)] == [True] * len(keep)
    assert results[len(keep):] == [False] * len(drop)


def test_the_tags_a_copy_loses():
    tags = _run([["DROP_TAGS", []]])[0]
    for tag in ("script", "style", "link", "meta", "base", "iframe", "object", "embed", "template", "noscript", "form"):
        assert tag in tags


def test_the_script_owns_only_its_own_history_entries():
    cases = [["sheetState", [{"sheet": "view", "path": "/assets/1"}]], ["sheetState", [{"sheet": "form"}]],
             ["sheetState", [None]], ["sheetState", [{"sheet": "palette"}]], ["sheetState", ["view"]],
             ["sheetState", [{}]]]
    assert _run(cases) == ["view", "form", None, None, None, None]


def test_explore_and_quick_assign_allow_lists():
    explore_cases = [
        ["explorePathFor", ["/explore/asset/12", ORIGIN]],
        ["explorePathFor", ["/explore/person/3", ORIGIN]],
        ["explorePathFor", ["https://evil.example/explore/asset/12", ORIGIN]],
        ["explorePathFor", ["javascript:alert(1)", ORIGIN]],
        ["explorePathFor", ["/explore/unknown/12", ORIGIN]],
    ]
    assert _run(explore_cases) == ["/explore/asset/12", "/explore/person/3", None, None, None]

    assign_cases = [
        ["assignPathFor", ["/assets/12", "/assets/12/quick-owner", ORIGIN]],
        ["assignPathFor", ["/assets/12", f"{ORIGIN}/assets/12/quick-owner", ORIGIN]],
        ["assignPathFor", ["/assets/12", "/assets/13/quick-owner", ORIGIN]],
        ["assignPathFor", ["/people/3", "/people/3/quick-owner", ORIGIN]],
        ["assignPathFor", ["/assets/12", "https://evil.example/assets/12/quick-owner", ORIGIN]],
        ["assignPathFor", ["/assets/12", "/assets/12/delete", ORIGIN]],
    ]
    assert _run(assign_cases) == [True, True, False, False, False, False]

