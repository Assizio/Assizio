"""Phase 2, step C (C1): every runtime reader of the categories follows the registry.

Each test here is red on the read-only snapshot at /workspace/snapshots/before-c1, where
the routes, the reports and the templates still read app/constants.py: a relabelled,
re-prefixed, hidden or custom category therefore disagrees with itself across the app.
A few assertions are regression guards (a relabelled filter, the unknown category the API
still rejects): they are green on the snapshot by design and are marked as such.

Core's tests. Those that need ee/ are in ee/tests/test_categories_registry_use.py.
"""

from __future__ import annotations

import io
import json
import re
import tokenize
from pathlib import Path

from lxml.html import HtmlElement, document_fromstring

from app.models import Asset
from app.register.services import categories as cats
from app.reporting.services import reports
from tests.asset_edit import asset_form  # noqa: F401
from tests.html_query import filter_group, one, text  # noqa: F401
from tests.template_files import product_code  # noqa: F401


ACTOR = "admin@example.test"


ROOT = Path(__file__).resolve().parents[1]


APP_DIR = ROOT / "app"


JS_PATH = APP_DIR / "static" / "js" / "asset-form.js"


# The four constants that used to be read all over the app.
CONSTANT_NAMES = ("CATEGORIES", "CATEGORY_HIDDEN_FIELDS", "CATEGORY_FIELD_LABELS", "CATEGORY_DETAIL_FIELDS")


# The only Python that may still read them, because it *is* the source or the bridge.
CONSTANT_OWNERS = frozenset({"app/constants.py", "app/register/services/assets.py", "app/templating.py"})


# render() puts the registry under these names into every template; two templates use them.
RENDER_CONTEXT_NAMES = frozenset({"CATEGORY_DETAIL_FIELDS", "CATEGORY_HIDDEN_FIELDS", "CATEGORY_FIELD_LABELS"})


TEMPLATE_USES = {
    "app/register/templates/asset_form.html": RENDER_CONTEXT_NAMES,
    "app/register/templates/asset_detail.html": RENDER_CONTEXT_NAMES,
    # DDR-025: the Overview's recorded fields moved from asset_detail.html into this partial.
    "app/register/templates/_asset_overview_fields.html": RENDER_CONTEXT_NAMES,
}


def _form(**overrides: str) -> dict[str, str]:
    """The smallest valid asset form post (as in the categories foundation tests)."""
    base = {"name": "Thing", "category": "hardware", "lifecycle_stage": "in_use", "currency": "GBP"}
    base.update(overrides)
    return base


def _post_new(admin_client, **overrides: str):
    return admin_client.post(
        "/assets/new", data={"csrf_token": admin_client.csrf_token, **_form(**overrides)}
    )


def _category(page: str) -> HtmlElement:
    form = asset_form(page)
    select = one(form.xpath(".//select[@id='category' and @name='category']"), "category select")
    one(form.xpath(".//label[@for='category']"), "category label")
    return select


def _options(page: str) -> dict[str, str]:
    options = _category(page).xpath(".//option")
    choices = {option.attrib["value"]: text(option) for option in options}
    assert len(choices) == len(options), "Duplicate category choice"
    return choices


def _category_boxes(page: str) -> list[HtmlElement]:
    group = filter_group(page, "Category is")
    boxes = group.xpath(".//input[@type='checkbox' and @name='category']")
    for box in boxes:
        assert re.fullmatch(r"fb-v-\d+-\d+", box.get("id"))
        assert box.get("value") and text(box.getparent())
    assert len({box.get("id") for box in boxes}) == len(boxes), "Duplicate category ID"
    assert len({box.get("value") for box in boxes}) == len(boxes), "Duplicate category value"
    return boxes


def _tick_values(page: str) -> dict[str, str]:
    return {box.get("value"): text(box.getparent()) for box in _category_boxes(page)}


def _is_ticked(page: str, key: str) -> bool:
    return any(box.get("value") == key and "checked" in box.attrib for box in _category_boxes(page))


def _is_selected(page: str, key: str) -> bool:
    selected = one(_category(page).xpath(".//option[@selected]"), "selected category")
    return selected.get("value") == key


def _heading(page: str, label: str) -> bool:
    """Match the register section label separately from its count."""
    for heading in document_fromstring(page).xpath("//section/h2"):
        badges = heading.find_class("badge")
        if len(badges) != 1:
            continue
        count = text(badges[0])
        if count.isdigit() and text(heading).endswith(count):
            badges[0].drop_tree()
            if text(heading) == label:
                return True
    return False


def _subtypes(form: HtmlElement) -> list[str]:
    field = one(form.xpath(".//input[@id='subtype' and @name='subtype']"), "subtype")
    assert field.get("type") == "text" and field.get("list") == "subtype-options"
    one(form.xpath(".//label[@for='subtype']"), "subtype label")
    choices = one(form.xpath(".//datalist[@id=$target]", target=field.get("list")), "subtype suggestions")
    return [option.attrib["value"] for option in choices.iter("option")]


def _py_code(text: str) -> str:
    """Python with comments and docstrings blanked out, so the scan reads code, not prose."""
    kept: list[str] = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return text  # unparsable: fall back to the raw text so a read cannot hide there
    for token in tokens:
        if token.type in (tokenize.COMMENT, tokenize.STRING):
            continue
        kept.append(token.string)
    return "\n".join(kept)


def _scannable_text(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".py":
        return _py_code(text)
    if path.suffix == ".js":
        return "\n".join("" if line.strip().startswith("//") else line for line in text.splitlines())
    return re.sub(r"{#.*?#}", "", text, flags=re.S)  # Jinja comments


# ---------------------------------------------------------------------- relabel and re-prefix
def test_relabelled_builtin_shows_its_new_label_everywhere(admin_client, db, make_asset):
    """One rename in the categories table reaches every reader at once."""
    existing = make_asset(name="Relabelled laptop", category="hardware", lifecycle_stage="in_use")
    make_asset(name="Accounting suite", category="software", lifecycle_stage="in_use")
    cats.update(db, "hardware", "End-user devices", "HW", "", ACTOR)
    db.commit()

    listing = admin_client.get("/assets").text
    ticking = _tick_values(admin_client.get("/assets?fb=category&fbop=is").text)
    assert ticking["hardware"] == "End-user devices"
    assert "Relabelled laptop" in listing
    assert "Hardware" not in ticking.values()

    assert "End-user devices" in admin_client.get(f"/assets/{existing.id}").text
    assert "End-user devices" in admin_client.get("/").text
    assert _heading(admin_client.get("/export/register").text, "End-user devices")
    assert ("hardware", "End-user devices", 1) in reports.dashboard_metrics(db)["by_category"]


def test_relabelled_filter_still_lists_the_category_when_chosen(admin_client, db, make_asset):
    """The list filter keeps working after a rename: same key, new label, still selected."""
    make_asset(name="Relabelled laptop", category="hardware", lifecycle_stage="in_use")
    cats.update(db, "hardware", "End-user devices", "HW", "", ACTOR)
    db.commit()

    page = admin_client.get("/assets", params={"category": "hardware"}).text
    step = admin_client.get("/assets", params={"category": "hardware", "fb": "category", "fbop": "is"}).text
    assert _tick_values(step)["hardware"] == "End-user devices"
    assert _is_ticked(step, "hardware")
    assert "Relabelled laptop" in page


def test_reprefixed_builtin_category_uses_the_new_prefix_for_new_assets(admin_client, db):
    """A new prefix reaches the tag generator through the registry (guard: the service already did)."""
    cats.update(db, "facility", "Estates", "EST", "Desk\nChair", ACTOR)
    db.commit()

    created = _post_new(admin_client, name="Reception desk", category="facility")
    assert created.status_code == 303, created.text
    asset = db.query(Asset).filter_by(name="Reception desk").one()
    assert asset.asset_tag == "EST-000001"
    assert "Estates" in admin_client.get(f"/assets/{asset.id}").text


def test_custom_category_reaches_the_dashboard_and_the_reports(admin_client, db):
    """The dashboard and the report metrics count it under its own label."""
    cats.add(db, "Lab equipment", "LAB", "", [], ACTOR)
    db.commit()
    _post_new(admin_client, name="Signal generator", category="lab_equipment")

    assert ("lab_equipment", "Lab equipment", 1) in reports.dashboard_metrics(db)["by_category"]
    page = admin_client.get("/").text
    assert "Lab equipment" in page
    assert "/assets?category=lab_equipment" in page


def test_register_gives_an_unknown_category_its_own_final_section(admin_client, db):
    """An asset whose category is not in the registry is not silently dropped."""
    db.add(Asset(asset_tag="ZED-000001", name="Mystery box", category="gadget",
                 lifecycle_stage="in_use", currency="GBP", classification="Internal"))
    db.commit()

    register = admin_client.get("/export/register").text
    assert _heading(register, "gadget")
    assert "Mystery box" in register


# ---------------------------------------------------------------------- hidden categories
def test_hidden_category_is_offered_only_where_an_asset_already_has_it(admin_client, db, make_asset):
    """Hiding a built-in removes it from new assets, keeps it findable and exportable."""
    desk = make_asset(name="Meeting desk", category="facility", lifecycle_stage="in_use")
    make_asset(name="Control laptop", category="hardware", lifecycle_stage="in_use")
    assert cats.set_active(db, "facility", False, ACTOR) is True
    db.commit()

    new_page = admin_client.get("/assets/new").text
    assert not document_fromstring(new_page).xpath("//option[@value='facility']")
    assert _is_selected(new_page, "hardware")

    preselect = admin_client.get("/assets/new", params={"category": "facility"}).text
    assert not document_fromstring(preselect).xpath("//option[@value='facility']")
    assert _is_selected(preselect, "hardware")

    edit_page = admin_client.get(f"/assets/{desk.id}/edit").text
    assert _options(edit_page)["facility"] == "Facility (hidden)"
    assert _is_selected(edit_page, "facility")

    listing = admin_client.get("/assets?fb=category&fbop=is").text
    assert _tick_values(listing)["facility"] == "Facility (hidden)"

    api = admin_client.get("/api/v1/assets", params={"category": "facility"})
    assert api.status_code == 200
    assert [item["name"] for item in api.json()["items"]] == ["Meeting desk"]

    exported = admin_client.get("/export/assets.csv", params={"category": "facility"})
    assert "Meeting desk" in exported.text
    assert "Control laptop" not in exported.text

    assert _heading(admin_client.get("/export/register").text, "Facility")


def test_hidden_custom_category_is_offered_on_its_own_asset_only(admin_client, db):
    """Same rule for a custom category the admin hid again."""
    cats.add(db, "Lab equipment", "LAB", "Oscilloscope", [], ACTOR)
    db.commit()
    created = _post_new(admin_client, name="Spectrum analyser", category="lab_equipment")
    assert created.status_code == 303, created.text
    asset = db.query(Asset).filter_by(name="Spectrum analyser").one()
    cats.set_active(db, "lab_equipment", False, ACTOR)
    db.commit()

    new_page = admin_client.get("/assets/new").text
    assert "lab_equipment" not in _options(new_page)
    assert not document_fromstring(new_page).xpath("//option[@value='lab_equipment']")
    edit_page = admin_client.get(f"/assets/{asset.id}/edit").text
    assert _options(edit_page)["lab_equipment"] == "Lab equipment (hidden)"
    assert _is_ticked(admin_client.get("/assets", params={"category": "lab_equipment", "fb": "category",
                                                           "fbop": "is"}).text,
                      "lab_equipment")
    assert "Lab equipment (hidden)" in admin_client.get("/assets?fb=category&fbop=is").text


# ---------------------------------------------------------------------- subtype suggestions
def test_subtype_suggestions_come_from_the_registry(admin_client, db):
    """The subtype field suggests the selected category's subtypes and stays free text."""
    cats.add(db, "Lab equipment", "LAB", "Oscilloscope\nAnalyser", [], ACTOR)
    db.commit()

    page = admin_client.get("/assets/new", params={"category": "lab_equipment"}).text
    form = asset_form(page)
    suggestions = _subtypes(form)
    assert len(suggestions) == 2 and set(suggestions) == {"Oscilloscope", "Analyser"}

    payload = json.loads(form.attrib["data-category-subtypes"])
    registry = cats.registry(db)
    assert payload == {key: [entry[0], entry[1], entry[2]] for key, entry in registry.categories.items()}
    assert payload["lab_equipment"][2] == ["Oscilloscope", "Analyser"]

    script = JS_PATH.read_text(encoding="utf-8")
    assert 'createElement("option")' in script and "innerHTML" not in script
    assert "data-category-subtypes" in script


def test_subtype_datalist_follows_the_default_category(admin_client, db):
    """Without ?category=, the datalist matches the category the select shows."""
    page = admin_client.get("/assets/new").text
    hardware = cats.registry(db).categories["hardware"][2]
    suggestions = _subtypes(asset_form(page))
    assert suggestions == hardware
    assert _is_selected(page, "hardware")


# ---------------------------------------------------------------------- guards
def test_unknown_category_is_still_rejected_by_the_api(admin_client):
    """A key nobody knows is still a 400 naming it (guard: green on the snapshot too)."""
    response = admin_client.get("/api/v1/assets", params={"category": "nope"})
    assert response.status_code == 400
    assert "Unknown category: nope" in response.json()["detail"]


def test_no_runtime_reader_of_the_category_constants_is_left():
    """Only the constants module, the service bridge and the migration may name them."""
    assert APP_DIR.is_dir()
    offenders: list[str] = []
    files = product_code(".py", ".html", ".js")
    assert len(files) >= 60, f"the scan only looked at {len(files)} files"
    for path in files:
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith("app/migrations/") or relative in CONSTANT_OWNERS:
            continue
        allowed = TEMPLATE_USES.get(relative, frozenset())
        text = _scannable_text(path)
        for name in CONSTANT_NAMES:
            if name in allowed:
                continue
            if re.search(rf"\b{name}\b", text):
                offenders.append(f"{relative}: {name}")
    assert offenders == []
    # The scan really did look at the readers this task moved.
    assert (APP_DIR / "platform" / "routes" / "api.py").is_file()
