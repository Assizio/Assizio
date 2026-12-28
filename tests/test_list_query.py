"""Query ribbon (DDR-009 rendered refinement, #673): the server-rendered query tree and its no-script links."""
import json
from urllib.parse import parse_qs, urlsplit

from app.register.services import list_filters

EXPR = {"v": 1, "root": {"match": "all", "children": [
    {"field": "manufacturer", "op": "contains", "values": ["Apple"]},
    {"match": "any", "children": [
        {"field": "model", "op": "contains", "values": ["Pro"]},
        {"field": "warranty_end", "op": "before", "values": ["2027-06-30"]}]},
    {"field": "stage", "op": "any_of", "values": ["in_use"]}]}}
FIELDS = [
    {"key": "manufacturer", "label": "Manufacturer", "kind": "text", "choices": []},
    {"key": "model", "label": "Model", "kind": "text", "choices": []},
    {"key": "warranty_end", "label": "Warranty end", "kind": "date", "choices": []},
    {"key": "stage", "label": "Lifecycle stage", "kind": "choice", "choices": [{"value": "in_use", "label": "In use"}]},
]


def model(**extra):
    return dict(key="assets_hardware", action="/assets", expr=EXPR, fields=FIELDS, q="mac",
                hidden=[("area", "hardware"), ("page", "3")], columns=[{"key": "name"}], selected=["name"], **extra)


def expr_of(href):
    query = parse_qs(urlsplit(href).query)
    assert "page" not in query, "a changed filter starts again on page 1"
    assert query["area"] == ["hardware"] and query["q"] == ["mac"] and query["columns"] == ["name"]
    return json.loads(query["expr"][0]) if "expr" in query else None


def test_tree_words_counts_and_paths():
    tree = list_filters.query_tree(model())
    assert (tree["kind"], tree["match"], tree["count"], tree["path"]) == ("group", "all", 4, [])
    first, group, stage = tree["children"]
    assert first["sentence"] == "Manufacturer contains Apple"
    assert group["match"] == "any" and group["count"] == 2 and group["path"] == [1]
    assert group["children"][1]["sentence"] == "Warranty end is before 30 Jun 2027"
    assert group["children"][1]["path"] == [1, 1]
    assert stage["value"] == "In use", "choice values read as their labels"
    assert tree["sentence"] == ("Manufacturer contains Apple and (Model contains Pro or Warranty end is before 30 Jun 2027)"
                                " and Lifecycle stage is any of In use")


def test_remove_drops_one_condition_and_empty_groups():
    tree = list_filters.query_tree(model())
    root = expr_of(tree["children"][0]["remove_href"])["root"]
    assert [c.get("field") for c in root["children"]] == [None, "stage"]
    nested = tree["children"][1]
    after = expr_of(nested["children"][0]["remove_href"])["root"]
    assert after["children"][1] == {"match": "any", "children": [EXPR["root"]["children"][1]["children"][1]]}
    only = dict(EXPR, root={"match": "all", "children": [EXPR["root"]["children"][0]]})
    single = list_filters.query_tree(dict(model(), expr=only))
    assert expr_of(single["children"][0]["remove_href"]) is None, "removing the last condition clears the filter"


def test_mode_switch_flips_only_its_group():
    tree = list_filters.query_tree(model())
    assert expr_of(tree["toggle_href"])["root"]["match"] == "any"
    assert expr_of(tree["toggle_href"])["root"]["children"][1]["match"] == "any"
    flipped = expr_of(tree["children"][1]["toggle_href"])["root"]
    assert flipped["match"] == "all" and flipped["children"][1]["match"] == "all"


def test_no_expression_has_no_tree():
    assert list_filters.query_tree(dict(model(), expr=None)) is None


def test_quick_filters_build_valid_no_js_get_links():
    fields = [
        {"key": "name", "label": "Name", "kind": "text", "ops": ["contains"], "choices": []},
        {"key": "stage", "label": "Lifecycle stage", "kind": "choice", "ops": ["is", "is_not"],
         "choices": [{"value": "in_use", "label": "In use"}, {"value": "retired", "label": "Retired"}]},
        {"key": "auto_renew", "label": "Auto-renew", "kind": "boolean", "ops": ["true", "false"], "choices": []},
    ]
    groups = list_filters.quick_filters(dict(model(), fields=fields, expr=None))
    assert [g["label"] for g in groups] == ["Lifecycle stage", "Auto-renew"]
    assert [o["label"] for o in groups[0]["options"]] == ["In use", "Retired"]
    assert [o["label"] for o in groups[1]["options"]] == ["Yes", "No"]
    assert expr_of(groups[0]["options"][0]["href"]) == {
        "v": 1, "root": {"match": "all", "children": [{"field": "stage", "op": "is", "values": ["in_use"]}]}}
    assert expr_of(groups[1]["options"][1]["href"]) == {
        "v": 1, "root": {"match": "all", "children": [{"field": "auto_renew", "op": "false", "values": []}]}}
    # When an existing OR root is active, appending wraps it so OR precedence is preserved.
    or_expr = {"v": 1, "root": {"match": "any", "children": [
        {"field": "name", "op": "contains", "values": ["a"]},
        {"field": "name", "op": "contains", "values": ["b"]},
    ]}}
    wrapped = list_filters.quick_filters(dict(model(), fields=fields, expr=or_expr))
    root = expr_of(wrapped[0]["options"][0]["href"])["root"]
    assert root["match"] == "all" and root["children"][0] == or_expr["root"]
    assert root["children"][1] == {"field": "stage", "op": "is", "values": ["in_use"]}
