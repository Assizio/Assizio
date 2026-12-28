"""Filters built from a field, an operator and values (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 20 to
30): what the builder offers each person, through the 2.37.0 search access scope, and the builder's chips and steps.

Access limited by tag (#82) extends these tests: its limit goes into SearchScope.asset_clause(), and the "own" scope
tests below show values read from assets follow that clause.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import QueryParams

from app.models import Asset, Supplier, User
from app.register.services import asset_filters as af
from app.register.services import custom_fields, filter_builder as fb, filter_values as fv
from app.register.services.search_scope import LEVEL_OWN, NOTHING, SearchScope, scope_for


def client_as(app, user: User) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    assert c.post(f"/test/sign-in/{user.id}").status_code == 200
    return c


@pytest.fixture()
def people(db, make_asset):
    viewer = User(email="vera@example.test", display_name="Vera Viewer", role="viewer", is_active=True)
    staff = User(email="sam@example.test", display_name="Sam Staff", role="staff", is_active=True)
    gone = User(email="gone@example.test", display_name="Gone Person", role="viewer", is_active=False)
    db.add_all([viewer, staff, gone, Supplier(name="Acme 50% off")])
    db.commit()
    make_asset(name="Sam laptop", category="hardware", subtype="Laptop", department="Sales", assigned_user_id=staff.id)
    make_asset(name="Server", category="hardware", subtype="Server", department="Secret ops")
    make_asset(name="Rack VM", category="virtual", subtype="Container", department="Infra")
    make_asset(name="Odd one", category="hardware", subtype="Robot arm", department="")
    return {"viewer": viewer, "staff": staff, "gone": gone}


def _values(v: fv.Values) -> list[str]:
    return [o.value for g in v.groups for o in g.options]


# ---------------------------------------------------------------- who sees which values
def test_staff_cannot_open_any_list_or_its_value_lists(app, people):
    c = client_as(app, people["staff"])
    for path in ("/assets?fb=owner&fbop=is", "/assets?fb=department&fbop=is&fbq=Secret", "/contracts?fb=owner&fbop=is",
                 "/contracts?fb=supplier&fbop=is", "/requests?fb=decision&fbop=is"):
        assert c.get(path).status_code == 403, path


def test_a_viewer_is_offered_the_active_people_and_no_one_else(db, people):
    scope = scope_for(people["viewer"])
    owners = fv.options(db, "assets", "owner", scope)
    assert _values(owners)[0] == "none"
    assert str(people["viewer"].id) in _values(owners) and str(people["staff"].id) in _values(owners)
    assert str(people["gone"].id) not in _values(owners)
    chosen = fv.options(db, "assets", "owner", scope, chosen=(str(people["gone"].id),))
    assert chosen.groups[0].options[0] == fv.Option(str(people["gone"].id), "Gone Person", True)
    assert "none" not in _values(fv.options(db, "contracts", "owner", scope))


def test_a_scope_that_refuses_people_offers_no_people_and_pauses_owner_filters(db, people):
    own = SearchScope(LEVEL_OWN, people["staff"].id, "staff")
    assert not own.allows("person")
    assert _values(fv.options(db, "assets", "owner", own)) == []
    assert "owner" not in [f.key for f in fb.fields_for("assets", own)]
    assert "supplier" not in [f.key for f in fb.fields_for("contracts", own)]
    kept = fv.permitted("assets", QueryParams("owner=1&not_owner=none&category=hardware"), own)
    assert kept.get("expr") == "unavailable" and kept.get("category") == "hardware"
    with pytest.raises(fv.FilterRefused, match="^Not allowed: not_owner$"):
        fv.permitted("assets", QueryParams("category=hardware&not_owner=none"), own, strict=True)
    with pytest.raises(fv.FilterRefused, match="^Not allowed: supplier$"):
        fv.permitted("contracts", QueryParams("supplier=1"), own, strict=True)


def test_values_read_from_assets_go_through_the_scope_asset_clause(db, people):
    """An own scope (as #82's tag limit will be) offers only the subtypes and departments of the person's items."""
    own = SearchScope(LEVEL_OWN, people["staff"].id, "staff", company_id=people["staff"].company_id)
    assert _values(fv.options(db, "assets", "department", own)) == ["Sales"]
    in_use = [o.value for g in fv.options(db, "assets", "subtype", own).groups for o in g.options]
    assert "Laptop" in in_use and "Robot arm" not in in_use and "Server" in in_use   # Server is a suggestion
    assert _values(fv.options(db, "assets", "department", NOTHING)) == []
    register = scope_for(people["viewer"])
    assert _values(fv.options(db, "assets", "department", register)) == ["Infra", "Sales", "Secret ops"]
    assert "Robot arm" in [o.value for g in fv.options(db, "assets", "subtype", register).groups for o in g.options]


def test_the_register_level_offers_what_the_2_38_0_panel_offered(db, people):
    scope = scope_for(people["viewer"])
    assert [f.key for f in fb.fields_for("assets", scope)][:5] == ["category", "subtype", "classification", "seen_by",
                                                                  "source"]
    assert _values(fv.options(db, "assets", "seen_by", scope)) == ["defender", "intune", "tenable", "snow", "vcenter",
                                                                   "configmgr", "azure"]
    labels = [o.label for o in fv.options(db, "assets", "seen_by", scope).groups[0].options]
    assert "Snow License Manager" in labels and "Configuration Manager" in labels and "Snow" not in labels
    sources = dict((o.value, o.label) for o in fv.options(db, "assets", "source", scope).groups[0].options)
    assert sources["manual"] == "Added in the register" and sources["snow"] == "Snow License Manager"


# ---------------------------------------------------------------- subtypes follow categories
def test_subtypes_follow_the_chosen_categories_grouped_by_category(db, people):
    scope = scope_for(people["viewer"])
    every = fv.options(db, "assets", "subtype", scope)
    labels = [g.label for g in every.groups]
    assert labels[:2] == ["Information", "Hardware"] and "Virtual machine / container" in labels
    hardware = fv.options(db, "assets", "subtype", scope, context={"categories": ("hardware",)})
    assert [g.label for g in hardware.groups] == ["Hardware"]
    subs = [o.value for o in hardware.groups[0].options]
    assert "Robot arm" in subs and "Laptop" in subs and "Container" not in subs
    two = fv.options(db, "assets", "subtype", scope, context={"categories": ("hardware", "virtual")})
    assert [g.label for g in two.groups] == ["Hardware", "Virtual machine / container"]
    chosen = fv.options(db, "assets", "subtype", scope, chosen=("Container",), context={"categories": ("hardware",)})
    assert chosen.groups[0] == fv.OptionGroup("Chosen", (fv.Option("Container", "Container", True),))


def test_the_builder_passes_the_chosen_categories_to_the_subtype_step(db, people):
    scope = scope_for(people["viewer"])
    flt = af.parse(db, QueryParams("category=virtual"))
    b = fb.build(db, "assets", "/assets", flt.query_pairs(), QueryParams("fb=subtype&fbop=is"), scope)
    assert [g.label for g in b.step.values.groups] == ["Virtual machine / container"]
    flt = af.parse(db, QueryParams("not_category=virtual"))
    b = fb.build(db, "assets", "/assets", flt.query_pairs(), QueryParams("fb=subtype&fbop=is"), scope)
    assert len(b.step.values.groups) > 2                       # Category is not does not narrow them


# ---------------------------------------------------------------- caps and search
def test_long_lists_are_capped_and_the_search_reaches_the_rest(db, people, monkeypatch):
    for i in range(12):
        db.add(User(email=f"p{i}@example.test", display_name=f"Person {i:02d}", role="viewer", is_active=True))
    db.commit()
    monkeypatch.setattr(fv, "MAX_OPTIONS", 5)
    scope = scope_for(people["viewer"])
    capped = fv.options(db, "assets", "owner", scope)
    assert capped.truncated and len(_values(capped)) == 6               # No owner plus five people
    found = fv.options(db, "assets", "owner", scope, search="person 11")
    assert [o.label for o in found.groups[0].options] == ["Person 11"] and not found.truncated
    chosen = str(db.query(User).filter_by(email="p3@example.test").one().id)
    kept = fv.options(db, "assets", "owner", scope, chosen=(chosen,), search="person 11")
    assert [o.label for o in kept.groups[0].options] == ["Person 03", "Person 11"]   # chosen stays, ticked


def test_value_search_takes_percent_and_underscore_literally(db, people):
    scope = scope_for(people["viewer"])
    assert [o.label for o in fv.options(db, "contracts", "supplier", scope, search="50%").groups[0].options] == \
        ["Acme 50% off"]
    assert fv.options(db, "contracts", "supplier", scope, search="5_%").count == 0
    assert fv.clean_search("  a   b  ") == "a b" and len(fv.clean_search("x" * 500)) == fv.MAX_SEARCH


# ---------------------------------------------------------------- chips and steps
def _query(href: str) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(href).query, keep_blank_values=True)


def test_chips_read_as_sentences_and_keep_sort_and_hand_back(db, people):
    scope = scope_for(people["viewer"])
    raw = (f"category=hardware&category=software&not_owner={people['viewer'].id}&not_owner=none&name_contains=lap"
           "&warranty_end_within=30&warranty_end_before=2027-01-01&seen_by=vcenter&seen_by=tenable&seen_by_any=snow"
           "&q=x")
    flt = af.parse(db, QueryParams(raw))
    keep = [("sort", "name"), ("dir", "desc"), ("alert", "new")]
    b = fb.build(db, "assets", "/assets", flt.query_pairs(), QueryParams(raw), scope, keep=keep)
    sentences = [c.sentence for c in b.chips]
    assert sentences == [
        "Category is Hardware or Software", "Seen by is all of Tenable and vCenter", "Seen by is Snow License Manager",
        "Owner is none of No owner, Vera Viewer", "Name contains lap", "Warranty end before 1 Jan 2027",
        "Warranty end within the last 30 days"]
    legacy = b.chips[1]
    assert legacy.edit_href is None                              # the old parameter can be removed, not edited
    removed = _query(b.chips[0].remove_href)
    assert ("category", "hardware") not in removed and ("not_owner", "none") in removed and ("q", "x") in removed
    assert removed[-3:] == keep
    assert _query(b.chips[3].edit_href)[-2:] == [("fb", "owner"), ("fbop", "is_not")]
    assert ("q", "x") not in b.hidden and ("category", "hardware") in b.hidden and b.hidden[-3:] == tuple(keep)
    assert b.clear_href == "/assets?sort=name&dir=desc&alert=new"


def test_more_than_three_values_are_counted(db, people):
    scope = scope_for(people["viewer"])
    flt = af.parse(db, QueryParams("stage=planned&stage=ordered&stage=in_stock&stage=in_use&stage=retired"))
    chip = fb.build(db, "assets", "/assets", flt.query_pairs(), {}, scope).chips[0]
    assert chip.sentence == "Lifecycle stage is Planned, Ordered, In stock and 2 more"


def test_steps_choose_a_field_then_an_operator_then_values(db, people):
    scope = scope_for(people["viewer"])
    flt = af.parse(db, QueryParams("category=hardware&stage=in_use"))
    pairs = flt.query_pairs()
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=list"), scope, keep=[("sort", "name")])
    assert b.adding and b.step is None
    seen = next(link for g in b.groups for link in g.fields if link.key == "seen_by")
    assert _query(seen.href)[-1] == ("fb", "seen_by")
    name = next(link for g in b.groups for link in g.fields if link.key == "name")
    assert _query(name.href)[-2:] == [("fb", "name"), ("fbop", "contains")]       # one operator: straight to values
    assert next(link for g in b.groups for link in g.fields if link.key == "category").used
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=category"), scope)
    assert b.step.op is None and [o.words for o in b.step.ops] == ["is", "is not"]
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=category&fbop=nope"), scope)
    assert b.step.op is None
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=category&fbop=is_not"), scope, keep=[("sort", "name")])
    assert b.step.param == "not_category" and b.step.input == "choice"
    assert list(b.step.hidden) == [("category", "hardware"), ("stage", "in_use"), ("sort", "name")]
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=category&fbop=is"), scope)
    assert b.step.param == "category" and ("category", "hardware") not in b.step.hidden
    assert [o.value for o in b.step.values.groups[0].options if o.checked] == ["hardware"]
    assert b.step.search_hidden[-2:] == (("fb", "category"), ("fbop", "is"))
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=warranty_end&fbop=within"), scope)
    assert b.step.input == "days" and b.step.param == "warranty_end_within"
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=warranty_end&fbop=after"), scope)
    assert b.step.input == "date"
    b = fb.build(db, "assets", "/assets", pairs, QueryParams("fb=nothing"), scope)
    assert b.step is None and b.adding


def test_custom_fields_are_fields_and_contracts_and_requests_have_their_own(db, people):
    custom_fields.add(db, "Tier", "choice", [], False, "", ["Gold"], "admin@example.test", key="tier")
    db.commit()
    scope = scope_for(people["viewer"])
    fields = fb.fields_for("assets", scope, {"custom_fields": custom_fields.filterable_fields(db)})
    tier = fields[-1]
    assert (tier.key, tier.group, tier.ops) == ("cf_tier", "Custom fields", (("is", "cf_tier"), ("is_not", "not_cf_tier")))
    assert [f.key for f in fb.fields_for("contracts", scope)] == ["kind", "status", "supplier", "due", "owner",
                                                                  "end_date", "start_date", "name", "reference"]
    assert [f.key for f in fb.fields_for("requests", scope)] == ["decision", "application_type", "decision_date",
                                                                 "application_name", "requester_email"]


def test_every_builder_parameter_is_one_its_parser_reads(db, people):
    from app.register.services import contract_filters
    from app.collaboration.services import request_filters

    scope = scope_for(people["viewer"])
    for list_name, known in (("assets", af.is_filter_param), ("contracts", contract_filters.is_filter_param),
                             ("requests", request_filters.is_filter_param)):
        for f in fb.fields_for(list_name, scope, {"custom_fields": []}):
            for _op, param in f.ops:
                assert known(param), (list_name, param)


# ---------------------------------------------------------------- the routes check the person, not only the page
def test_the_api_and_the_list_pause_on_a_field_the_scope_refuses(app, db, people, monkeypatch, make_contract):
    """With a scope that refuses people (as #82 may for some), owner filters are a 400 on the API and pause
    the list. The routes take the scope from scope_for, so the test swaps it there."""
    from app.platform.routes import api as api_routes
    from app.register.routes import assets as asset_routes
    from app.register.routes import contracts as contract_routes

    own = lambda user: SearchScope(LEVEL_OWN, user.id, "viewer")  # noqa: E731
    for module in (api_routes, asset_routes, contract_routes):
        monkeypatch.setattr(module, "scope_for", own)
    c = client_as(app, people["viewer"])
    response = c.get(f"/api/v1/assets?owner={people['viewer'].id}")
    assert response.status_code == 400 and response.json()["detail"] == "Not allowed: owner"
    response = c.get("/api/v1/contracts?not_supplier=1")
    assert response.status_code == 400 and response.json()["detail"] == "Not allowed: not_supplier"
    listed = c.get(f"/assets?owner={people['viewer'].id}&fb=owner&fbop=is")
    assert listed.status_code == 200 and "View paused" in listed.text and "Sam laptop" not in listed.text
    make_contract(name="Kept contract", owner_id=people["staff"].id)
    listed = c.get(f"/contracts?owner={people['viewer'].id}")
    assert listed.status_code == 400 and "Kept contract" not in listed.text


# ---------------------------------------------------------------- review of 2.39.0
def test_the_people_list_asks_the_database_for_one_row_more_than_it_shows(db, people):
    from sqlalchemy import event

    statements = []
    engine = db.get_bind()

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        fv.options(db, "assets", "owner", scope_for(people["viewer"]))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    users = [(s, p) for s, p in statements if "FROM users" in s and "LIMIT" in s]
    assert users, statements
    assert fv.MAX_OPTIONS + 1 in (users[0][1].values() if isinstance(users[0][1], dict) else users[0][1])


def test_a_capped_subtype_list_keeps_the_chosen_categories_values(db, people, make_asset, monkeypatch):
    make_asset(name="Pod one", category="virtual", subtype="Pod")
    monkeypatch.setattr(fv, "MAX_OPTIONS", 2)   # three hardware subtypes in use would fill it first
    got = fv.options(db, "assets", "subtype", scope_for(people["viewer"]), context={"categories": ("virtual",)})
    assert "Pod" in [o.value for g in got.groups for o in g.options]


def test_an_id_written_with_a_leading_zero_is_still_named(db, people):
    scope = scope_for(people["viewer"])
    raw = f"owner=0{people['gone'].id}"
    flt = af.parse(db, QueryParams(raw))
    chip = fb.build(db, "assets", "/assets", flt.query_pairs(), QueryParams(raw), scope).chips[0]
    assert chip.sentence == "Owner is Gone Person"
    step = fb.build(db, "assets", "/assets", flt.query_pairs(), QueryParams(raw + "&fb=owner&fbop=is"), scope).step
    assert step.values.groups[0].options[0] == fv.Option(f"0{people['gone'].id}", "Gone Person", True)


def test_an_old_seen_by_link_naming_one_tool_reads_seen_by_is(db, people):
    scope = scope_for(people["viewer"])
    flt = af.parse(db, QueryParams("seen_by=vcenter"))
    chip = fb.build(db, "assets", "/assets", flt.query_pairs(), {}, scope).chips[0]
    assert chip.sentence == "Seen by is vCenter" and chip.edit_href is None
