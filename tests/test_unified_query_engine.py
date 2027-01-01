"""Wave 18 (Item 13) — Unified Core SQL query engine, all 9 custom field types,
canonical NULL/blank semantics, access controls, and Personal Views edit/delete lifecycle."""
from __future__ import annotations

import json
from datetime import date

import pytest
from starlette.datastructures import QueryParams

from app.models import (
    AccessLimit,
    Asset,
    AssetTag,
    Company,
    CustomField,
    CustomRole,
    ListView,
    Location,
    SavedFilter,
    SignInAccount,
    Tag,
    Team,
    TeamMember,
    User,
)
from app.platform import extensions
from app.platform.services import permissions
from app.register.services import asset_fields, asset_filters, custom_fields, filter_values, list_filters, list_views, saved_filters
from app.register.services.search_scope import scope_for
from app.reporting.services import field_registry, query_engine


def _make_user(db, *, role="viewer", email=None, name="Alex Reader", company_id=None, custom_role_id=None) -> User:
    cid = company_id or db.query(Company.id).order_by(Company.id).first()[0]
    email = email or f"{role}-{id(object())}@example.test"
    u = User(
        email=email,
        display_name=name,
        company_id=cid,
        is_active=True,
        role=role,
        custom_role_id=custom_role_id,
    )
    db.add(u)
    db.flush()
    return u


def _seed_all_nine_custom_fields(db) -> dict[str, CustomField]:
    defs = [
        ("cf_txt", "Short note", "text", None),
        ("cf_long", "Long description", "long_text", None),
        ("cf_url", "Docs link", "url", None),
        ("cf_num", "Rack units", "number", None),
        ("cf_date", "Audit date", "date", None),
        ("cf_ynu", "Encrypted", "yes_no_unknown", None),
        ("cf_chk", "Critical backup", "checkbox", None),
        ("cf_choice", "Environment", "choice", ["prod", "staging", "dev"]),
        ("cf_person", "Technical lead", "person", None),
    ]
    out: dict[str, CustomField] = {}
    for rank, (key, label, ctype, choices) in enumerate(defs, start=1):
        row = CustomField(
            key=key,
            label=label,
            type=ctype,
            categories=[],
            required=False,
            help_text="",
            choices=choices or [],
            rank=rank,
            is_active=True,
        )
        db.add(row)
        out[key] = row
    db.flush()
    custom_fields.invalidate(db)
    return out


# ------------------------------------------------------------------ 1. All 9 custom field types in Core query_engine & asset_fields
def test_all_nine_custom_field_types_in_query_engine_and_list_filters(db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    lead = _make_user(db, role="viewer", email="lead@example.test", name="Sam Lead")
    _seed_all_nine_custom_fields(db)

    a1 = make_asset(
        name="Alpha Server",
        attributes={
            "custom": {
                "cf_txt": "Primary",
                "cf_long": "Handles nightly settlement jobs",
                "cf_url": "https://docs.example.test/alpha",
                "cf_num": 4,
                "cf_date": "2026-06-15",
                "cf_ynu": "yes",
                "cf_chk": True,
                "cf_choice": "prod",
                "cf_person": lead.id,
            }
        },
    )
    # Unticked checkbox omitted from JSONB, blank/missing other custom fields
    a2 = make_asset(
        name="Beta Server",
        attributes={
            "custom": {
                "cf_txt": "   ",
                "cf_num": 12.5,
                "cf_date": "2025-01-10",
                "cf_ynu": "no",
                "cf_choice": "staging",
            }
        },
    )
    a3 = make_asset(name="Gamma Bare", attributes={})
    db.commit()

    def run_ids(flt):
        return set(query_engine.execute_matching_ids(db, admin, {"entity": "asset", "filters": [flt]}))

    # 1. text
    assert run_ids({"field": "custom.cf_txt", "op": "eq", "value": "Primary"}) == {a1.id}
    assert run_ids({"field": "custom.cf_txt", "op": "is_blank"}) == {a2.id, a3.id}
    assert run_ids({"field": "custom.cf_txt", "op": "is_not_blank"}) == {a1.id}
    # 2. long_text
    assert run_ids({"field": "custom.cf_long", "op": "contains", "value": "settlement"}) == {a1.id}
    # 3. url
    assert run_ids({"field": "custom.cf_url", "op": "contains", "value": "docs.example.test"}) == {a1.id}
    # 4. number
    assert run_ids({"field": "custom.cf_num", "op": "gt", "value": 5}) == {a2.id}
    assert run_ids({"field": "custom.cf_num", "op": "between", "value": [1, 5]}) == {a1.id}
    # 5. date
    assert run_ids({"field": "custom.cf_date", "op": "gte", "value": "2026-01-01"}) == {a1.id}
    assert run_ids({"field": "custom.cf_date", "op": "lt", "value": "2026-01-01"}) == {a2.id}
    # 6. yes_no_unknown
    assert run_ids({"field": "custom.cf_ynu", "op": "eq", "value": "yes"}) == {a1.id}
    assert run_ids({"field": "custom.cf_ynu", "op": "neq", "value": "yes"}) == {a2.id, a3.id}
    # 7. checkbox — CRITICAL: unstored JSONB keys MUST match eq=False!
    assert run_ids({"field": "custom.cf_chk", "op": "eq", "value": True}) == {a1.id}
    assert run_ids({"field": "custom.cf_chk", "op": "eq", "value": False}) == {a2.id, a3.id}
    # 8. choice
    assert run_ids({"field": "custom.cf_choice", "op": "in", "value": ["prod", "dev"]}) == {a1.id}
    assert run_ids({"field": "custom.cf_choice", "op": "not_in", "value": ["prod"]}) == {a2.id, a3.id}
    # 9. person
    assert run_ids({"field": "custom.cf_person", "op": "eq", "value": lead.id}) == {a1.id}
    assert run_ids({"field": "custom.cf_person", "op": "is_blank"}) == {a2.id, a3.id}

    # Verify asset_fields.fields_for exposes all 9 custom field types and checkbox false works!
    scope = scope_for(admin)
    af = {f.key: f for f in asset_fields.fields_for(db, scope, options=True)}
    for k in ("cf_cf_txt", "cf_cf_long", "cf_cf_url", "cf_cf_num", "cf_cf_date",
              "cf_cf_ynu", "cf_cf_chk", "cf_cf_choice", "cf_cf_person"):
        assert k in af, f"Missing grouped filter field {k}"

    def list_ids(field_key, op, *vals):
        expr = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
            {"field": field_key, "op": op, "values": list(vals)},
        ]}})
        params = filter_values.permitted("assets", QueryParams({"expr": expr}), scope)
        flt = asset_filters.parse(db, params)
        return {a.id for a in asset_filters.asset_query(db, flt).all()}

    assert list_ids("cf_cf_chk", "true") == {a1.id}
    assert list_ids("cf_cf_chk", "false") == {a2.id, a3.id}
    assert list_ids("cf_cf_num", "gt", "5") == {a2.id}
    assert list_ids("cf_cf_date", "after", "2026-01-01") == {a1.id}
    assert list_ids("cf_cf_txt", "empty") == {a2.id, a3.id}
    assert list_ids("cf_cf_txt", "not_contains", "Primary") == {a2.id, a3.id}
    assert list_ids("cf_cf_person", "is", str(lead.id)) == {a1.id}


# ------------------------------------------------------------------ 2. Canonical NULL / blank parity
def test_canonical_null_and_blank_semantics_parity(db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    a_null = make_asset(name="Null Model", model=None)
    a_space = make_asset(name="Space Model", model="   ")
    a_val = make_asset(name="Val Model", model="Latitude 7440")
    a_other = make_asset(name="Other Model", model="ThinkPad X1")
    db.commit()

    def qe_ids(flt):
        return set(query_engine.execute_matching_ids(db, admin, {"entity": "asset", "filters": [flt]}))

    # is_blank / is_null / not_exists treat NULL and whitespace identically
    for blank_op in ("is_blank", "is_null", "not_exists"):
        assert qe_ids({"field": "model", "op": blank_op}) == {a_null.id, a_space.id}
    for nonblank_op in ("is_not_blank", "is_not_null", "exists"):
        assert qe_ids({"field": "model", "op": nonblank_op}) == {a_val.id, a_other.id}

    # neq / not_contains / not_in all include NULL & whitespace rows consistently
    assert qe_ids({"field": "model", "op": "neq", "value": "Latitude 7440"}) == {a_null.id, a_space.id, a_other.id}
    assert qe_ids({"field": "model", "op": "not_contains", "value": "latitude"}) == {a_null.id, a_space.id, a_other.id}
    assert qe_ids({"field": "model", "op": "not_in", "value": ["Latitude 7440"]}) == {a_null.id, a_space.id, a_other.id}

    # Exact parity with list_filters on Asset.model
    scope = scope_for(admin)

    def lf_ids(op, *vals):
        expr = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
            {"field": "model", "op": op, "values": list(vals)},
        ]}})
        flt = asset_filters.parse(db, filter_values.permitted("assets", QueryParams({"expr": expr}), scope))
        return {a.id for a in asset_filters.asset_query(db, flt).all()}

    assert lf_ids("empty") == {a_null.id, a_space.id}
    assert lf_ids("not_empty") == {a_val.id, a_other.id}
    assert lf_ids("ne", "Latitude 7440") == {a_null.id, a_space.id, a_other.id}
    assert lf_ids("not_contains", "latitude") == {a_null.id, a_space.id, a_other.id}


# ------------------------------------------------------------------ 3. Access control & Core isolation
def test_custom_person_field_and_core_entities_enforce_permissions_and_tags(db, make_asset):
    _seed_all_nine_custom_fields(db)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    other_co = Company(name="Other Co", name_key="other co")
    db.add(other_co)
    db.flush()

    tag_ok = Tag(name="VisibleTag", name_key="visibletag")
    tag_hidden = Tag(name="HiddenTag", name_key="hiddentag")
    db.add_all([tag_ok, tag_hidden])
    db.flush()

    loc = Location(name="London HQ", kind="office", address="1 Fleet St")
    team = Team(name="Platform", name_key="platform", source="manual")
    db.add_all([loc, team])
    db.flush()

    a_vis = make_asset(name="Visible Asset", location_id=loc.id, owner_group="Platform")
    a_hid = make_asset(name="Hidden Asset", location_id=loc.id, owner_group="Platform")
    a_other = make_asset(name="Other Co Asset", company_id=other_co.id, location_id=loc.id)
    db.add_all([
        AssetTag(asset_id=a_vis.id, tag_id=tag_ok.id),
        AssetTag(asset_id=a_hid.id, tag_id=tag_hidden.id),
    ])

    no_people_role = CustomRole(
        name="Assets Only Viewer",
        name_key="assets only viewer",
        permissions=permissions.to_json(permissions.clean({"areas": {"assets": "view", "people": "none"}, "actions": []})),
    )
    db.add(no_people_role)
    db.flush()
    blind_viewer = _make_user(db, role="custom", email="blind@example.test", custom_role_id=no_people_role.id)
    db.add(AccessLimit(tag_id=tag_ok.id, user_id=blind_viewer.id))
    db.commit()

    # Tag-limited reader sees ONLY a_vis (never a_hid or a_other)
    assert query_engine.execute_matching_ids(db, blind_viewer, {"entity": "asset"}) == [a_vis.id]

    # people:none reader is forbidden from querying custom person field!
    with pytest.raises(query_engine.QueryError) as exc_info:
        query_engine.execute_register_query(
            db, blind_viewer, {"entity": "asset", "filters": [{"field": "custom.cf_person", "op": "is_not_blank"}]}
        )
    assert exc_info.value.status == 403

    # asset_fields omits custom person field when scope disallows people
    blind_fields = {f.key for f in asset_fields.fields_for(db, scope_for(blind_viewer), options=False)}
    assert "cf_cf_person" not in blind_fields
    assert "cf_cf_txt" in blind_fields

    # Core entities location & team execute cleanly and respect tag & company boundaries
    loc_res = query_engine.execute_register_query(
        db, admin, {"entity": "location", "fields": ["name", "assets.count"]},
    )
    assert len(loc_res["rows"]) == 1
    assert loc_res["rows"][0]["name"] == "London HQ"
    assert loc_res["rows"][0]["assets.count"] == 2

    team_res = query_engine.execute_register_query(
        db, admin, {"entity": "team", "fields": ["name", "assets.count"]},
    )
    assert any(r["name"] == "Platform" and r["assets.count"] == 2 for r in team_res["rows"])


def test_core_query_engine_works_with_ee_disabled(db, make_asset):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    a1 = make_asset(name="Core Only Asset", category="hardware")
    db.commit()
    try:
        extensions.reset_for_tests(allow_ee=False)
        ents = field_registry.get_entities()
        assert {"asset", "business_app", "supplier", "contract", "person", "location", "team", "licence"} <= set(ents)
        res = query_engine.execute_register_query(
            db, admin, {"entity": "asset", "filters": [{"field": "name", "op": "contains", "value": "Core Only"}]},
        )
        assert [r["id"] for r in res["rows"]] == [a1.id]
    finally:
        extensions.reset_for_tests(allow_ee=True)


# ------------------------------------------------------------------ 4. Personal Views & Saved Filters full edit/delete lifecycle
def test_personal_views_full_lifecycle_and_no_js_manager(db, app, admin_client, make_asset):
    from tests.test_saved_filters_pages import _client

    make_asset(name="View Asset 1")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    other = _make_user(db, role="viewer", email="other-viewer@example.test", name="Other Viewer")
    db.commit()
    other_client = _client(app, other)

    # 1. Save two views via POST /list-views
    for name, default in (("First View", "1"), ("Second View", "0")):
        resp = admin_client.post(
            "/list-views?action=/assets",
            data={
                "csrf_token": admin_client.csrf_token,
                "key": "assets",
                "name": name,
                "query": "q=View&columns=asset_tag,name",
                "default": default,
            },
        )
        assert resp.status_code == 303

    v1 = db.query(ListView).filter_by(user_id=admin.id, name="First View").one()
    v2 = db.query(ListView).filter_by(user_id=admin.id, name="Second View").one()
    assert v1.is_default is True
    assert v2.is_default is False

    # 2. No-JS manage page renders both views & cap counter
    manage = admin_client.get("/list-views/manage?key=assets&action=/assets")
    assert manage.status_code == 200
    assert "First View" in manage.text and "Second View" in manage.text
    assert "2 of 50 personal views used" in manage.text

    # 3. Other user cannot update, toggle default, or delete admin's view
    assert other_client.post(
        f"/list-views/{v1.id}/update?action=/assets",
        data={"csrf_token": other_client.csrf_token, "key": "assets", "name": "Hijack"},
    ).status_code == 404
    assert other_client.post(
        f"/list-views/{v1.id}/delete?action=/assets",
        data={"csrf_token": other_client.csrf_token, "key": "assets"},
    ).status_code == 404

    # 4. Rename v1 and unset default via POST /list-views/{id}/update
    upd = admin_client.post(
        f"/list-views/{v1.id}/update?action=/assets",
        data={
            "csrf_token": admin_client.csrf_token,
            "key": "assets",
            "name": "Renamed View",
            "default_present": "1",
            "return_to": "manage",
        },
    )
    assert upd.status_code == 303
    db.refresh(v1)
    assert v1.name == "Renamed View"
    assert v1.is_default is False

    # 5. Toggle v2 as default, then unset it via POST /list-views/{id}/default
    assert admin_client.post(
        f"/list-views/{v2.id}/default?action=/assets",
        data={"csrf_token": admin_client.csrf_token, "key": "assets", "default": "1"},
    ).status_code == 303
    db.refresh(v2)
    assert v2.is_default is True

    assert admin_client.post(
        f"/list-views/{v2.id}/default?action=/assets",
        data={"csrf_token": admin_client.csrf_token, "key": "assets", "default": "0"},
    ).status_code == 303
    db.refresh(v2)
    assert v2.is_default is False

    # 6. Delete v1 and v2 -> user can free slots so 50-view cap is never a dead end
    for vid in (v1.id, v2.id):
        res = admin_client.post(
            f"/list-views/{vid}/delete?action=/assets",
            data={"csrf_token": admin_client.csrf_token, "key": "assets", "return_to": "manage"},
        )
        assert res.status_code == 303
    assert db.query(ListView).filter_by(user_id=admin.id, list_key="assets").count() == 0

    # 7. Save column preference and reset it
    assert admin_client.post(
        "/list-views?action=/assets",
        data={"csrf_token": admin_client.csrf_token, "key": "assets", "preference": "1", "query": "columns=name,asset_tag"},
    ).status_code == 303
    assert list_views.options(db, admin, "assets", "/assets")["has_column_pref"] is True
    assert admin_client.post(
        "/list-views/column-preference/reset?action=/assets",
        data={"csrf_token": admin_client.csrf_token, "key": "assets"},
    ).status_code == 303
    assert list_views.options(db, admin, "assets", "/assets")["has_column_pref"] is False

    # 8. SavedFilter personal rename works & rejects other users
    sf_resp = admin_client.post(
        "/assets/saved-filters",
        data={"csrf_token": admin_client.csrf_token, "name": "Old Filter", "query": "q=View"},
    )
    assert sf_resp.status_code == 303
    sf = db.query(SavedFilter).filter_by(user_id=admin.id, name="Old Filter").one()
    assert other_client.post(
        f"/assets/saved-filters/{sf.id}/rename",
        data={"csrf_token": other_client.csrf_token, "name": "Stolen"},
    ).status_code == 404
    assert admin_client.post(
        f"/assets/saved-filters/{sf.id}/rename",
        data={"csrf_token": admin_client.csrf_token, "name": "Renamed Filter"},
    ).status_code == 303
    db.refresh(sf)
    assert sf.name == "Renamed Filter"


def test_slice_18_1_review_regressions(db, make_asset, admin_client):
    """Regressions from Slice 18.1 adversarial review: custom role areas, joined supplier.criticality,
    malformed custom JSONB safety, checkbox is_blank parity, person_clause empty/merged, no-JS manage query."""
    from app.models import Supplier

    _seed_all_nine_custom_fields(db)
    admin = db.query(User).filter_by(email="admin@example.test").one()
    sup = Supplier(name="Acme Corp", criticality=4)
    loc = Location(name="Bristol Office", kind="office", address="2 High St")
    team = Team(name="SecOps", name_key="secops", source="manual")
    db.add_all([sup, loc, team])
    db.flush()

    a_good = make_asset(name="Good Asset", supplier_id=sup.id, location_id=loc.id, owner_id=admin.id)
    a_bad_json = make_asset(
        name="Malformed JSONB",
        attributes={
            "custom": {
                "cf_chk": "yes",  # malformed non-boolean string
                "cf_date": "2026-02-31",  # impossible calendar date
                "cf_person": "99999999999999999999",  # >32-bit int overflow
                "cf_num": "1.5e2",  # scientific notation
            }
        },
    )
    a_merged = make_asset(name="Merged Asset", merged_into_asset_id=a_good.id)
    db.commit()

    # 1. Custom role with assets+people view can query location, team, and asset.location.name
    full_custom = CustomRole(
        name="Full Viewer",
        name_key="full viewer",
        permissions=permissions.to_json(permissions.clean({"areas": {"assets": "view", "people": "view"}, "actions": []})),
    )
    db.add(full_custom)
    db.flush()
    custom_user = _make_user(db, role="custom", email="full-custom@example.test", custom_role_id=full_custom.id)
    db.commit()
    assert query_engine.execute_register_query(db, custom_user, {"entity": "location"})["rows"][0]["name"] == "Bristol Office"
    assert any(r["name"] == "SecOps" for r in query_engine.execute_register_query(db, custom_user, {"entity": "team"})["rows"])
    loc_filtered = query_engine.execute_matching_ids(
        db, custom_user, {"entity": "asset", "filters": [{"field": "location.name", "op": "eq", "value": "Bristol Office"}]}
    )
    assert loc_filtered == [a_good.id]

    # 2. Joined supplier.criticality maps to enum string (never crashes with integer DataError)
    sup_res = query_engine.execute_register_query(
        db,
        admin,
        {
            "entity": "asset",
            "filters": [{"field": "supplier.criticality", "op": "eq", "value": "critical"}],
            "fields": ["name", "supplier.criticality"],
        },
    )
    assert len(sup_res["rows"]) == 1
    assert sup_res["rows"][0]["supplier.criticality"] == "critical"

    # 3. Malformed JSONB never crashes PostgreSQL; scientific notation works; checkbox is_blank matches unticked
    assert query_engine.execute_matching_ids(
        db, admin, {"entity": "asset", "filters": [{"field": "custom.cf_num", "op": "eq", "value": 150}]}
    ) == [a_bad_json.id]
    assert query_engine.execute_matching_ids(
        db, admin, {"entity": "asset", "filters": [{"field": "custom.cf_date", "op": "is_blank"}]}
    ) == sorted([a_good.id, a_bad_json.id, a_merged.id])
    assert query_engine.execute_matching_ids(
        db, admin, {"entity": "asset", "filters": [{"field": "custom.cf_person", "op": "is_blank"}]}
    ) == sorted([a_good.id, a_bad_json.id, a_merged.id])
    assert query_engine.execute_matching_ids(
        db, admin, {"entity": "asset", "filters": [{"field": "custom.cf_chk", "op": "is_blank"}]}
    ) == sorted([a_good.id, a_bad_json.id, a_merged.id])
    assert query_engine.execute_matching_ids(
        db, admin, {"entity": "asset", "filters": [{"field": "custom.cf_chk", "op": "is_not_blank"}]}
    ) == []

    # 4. person_clause empty/not_empty/is_not exclude merged assets
    scope = scope_for(admin)
    for op, vals, expected in (
        ("empty", [], {a_bad_json.id}),
        ("not_empty", [], {a_good.id}),
        ("is_not", [str(admin.id)], {a_bad_json.id}),
    ):
        expr = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
            {"field": "person", "op": op, "values": vals},
        ]}})
        flt = asset_filters.parse(db, filter_values.permitted("assets", QueryParams({"expr": expr}), scope))
        got = {a.id for a in asset_filters.asset_query(db, flt).all()}
        assert a_merged.id not in got
        assert got == expected

    # 5. No-JS Manage views link carries active query string so Save current view form appears
    page = admin_client.get("/assets?q=Good")
    assert page.status_code == 200
    assert "/list-views/manage?key=assets&amp;action=%2Fassets&amp;query=q%3DGood" in page.text
    manage_page = admin_client.get("/list-views/manage?key=assets&action=/assets&query=q%3DGood")
    assert manage_page.status_code == 200
    assert "Save current view" in manage_page.text

