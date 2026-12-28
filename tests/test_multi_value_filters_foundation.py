"""Filters with more than one choice (2.33.0, FINAL; docs/MULTI-VALUE-FILTERS-SPEC.md): app/register/services/asset_filters.py
takes several values per filter. Values of one filter widen the list (any of them); different filters narrow it
(all of them); seen_by and not_seen_by keep their 2.7.0 meaning. Strict parsing names the parameter.

Core's tests. Those that need ee/ are in ee/tests/test_multi_value_filters_foundation.py.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlencode

import pytest
from starlette.datastructures import QueryParams

from app.models import SourceRecord, User, utcnow
from app.register.services import asset_filters as af, custom_fields
from tests.html_query import asset_tags  # noqa: F401
from tests.test_filter_builder_pages import _chip  # noqa: F401


def _tags(query) -> list[str]:
    return sorted(a.asset_tag for a in query.all())


def _field(db, key="tier", kind="choice", choices=("Gold", "Silver", "Bronze")):
    field = custom_fields.add(db, key.title(), kind, [], False, "", list(choices), "admin@example.test", key=key)
    db.commit()
    return field


@pytest.fixture()
def estate(db, make_asset):
    """Six assets that differ on every filter, two owners, a tier field and tool sightings."""
    _field(db)
    ann = User(email="ann@example.test", display_name="Ann", role="viewer", is_active=True)
    bob = User(email="bob@example.test", display_name="Bob", role="viewer", is_active=True)
    db.add_all([ann, bob])
    db.commit()
    a = make_asset(name="laptop-a", category="hardware", subtype="Laptop", lifecycle_stage="in_use", owner_id=ann.id,
                   classification="Internal", source="intune", department="Sales",
                   attributes={"custom": {"tier": "Gold"}})
    b = make_asset(name="server-b", category="hardware", subtype="Server", lifecycle_stage="in_use", owner_id=bob.id,
                   classification="Confidential", source="manual", department="IT", next_review=date(2020, 1, 1),
                   attributes={"custom": {"tier": "Silver"}})
    c = make_asset(name="vm-c", category="hardware", subtype="Virtual machine", lifecycle_stage="in_stock",
                   owner_group="Infra", classification="Internal", source="vcenter", department="IT",
                   attributes={"custom": {"tier": "Bronze"}})
    d = make_asset(name="app-d", category="software", subtype="SaaS", lifecycle_stage="retired",
                   classification="Public", source="manual", department="Sales")
    e = make_asset(name="switch-e", category="hardware", subtype="Network device", lifecycle_stage="in_use",
                   classification="", source="manual", department="")
    f = make_asset(name="phone-f", category="hardware", subtype="Phone", lifecycle_stage="planned",
                   owner_id=ann.id, classification="Internal", source="intune", department="Ops")
    now = utcnow()
    for asset, kind in ((a, "intune"), (a, "defender"), (b, "tenable"), (c, "vcenter"), (c, "tenable"), (f, "intune")):
        db.add(SourceRecord(source=kind, external_id=f"{kind}-{asset.id}", asset_id=asset.id, synced_at=now))
    db.commit()
    return {"ann": str(ann.id), "bob": str(bob.id), **{k: v.asset_tag for k, v in
                                                        dict(a=a, b=b, c=c, d=d, e=e, f=f).items()}}


def run(db, raw: str, strict: bool = False) -> list[str]:
    return _tags(af.asset_query(db, af.parse(db, QueryParams(raw), strict=strict)))


def keys(estate, *names) -> list[str]:
    return sorted(estate[n] for n in names)


# ------------------------------------------------------------------ any of them within, all of them across
@pytest.mark.parametrize("raw,expected", [
    ("category=software&category=hardware", "abcdef"),
    ("subtype=Laptop&subtype=Server", "ab"),
    ("stage=in_use&stage=planned", "abef"),
    ("owner={ann}&owner={bob}", "abf"),
    ("owner=none&owner={bob}", "bde"),
    ("classification=Internal&classification=Public", "acdf"),
    ("source=vcenter&source=manual", "bcde"),
    ("department=IT&department=Ops", "bcf"),
    ("filter=no_owner&filter=unclassified", "e"),
    ("filter=unclassified&filter=review_overdue", "be"),
    ("cf_tier=Gold&cf_tier=Bronze", "ac"),
    ("cf_tier=Gold&cf_tier=Silver&cf_tier=Bronze", "abc"),
])
def test_several_values_of_one_filter_match_any_of_them(db, estate, raw, expected):
    assert run(db, raw.format(**estate)) == keys(estate, *expected)


@pytest.mark.parametrize("raw,expected", [
    ("subtype=Laptop&subtype=Server&stage=in_use", "ab"),
    ("department=IT&department=Sales&classification=Internal", "ac"),
    ("owner={ann}&owner={bob}&source=intune", "af"),
    ("stage=in_use&stage=in_stock&cf_tier=Gold&cf_tier=Bronze", "ac"),
    ("category=hardware&subtype=SaaS", ""),
])
def test_different_filters_must_all_match(db, estate, raw, expected):
    assert run(db, raw.format(**estate)) == keys(estate, *expected)


def test_seen_by_keeps_meaning_every_tool_and_not_seen_by_none_of_them(db, estate):
    assert run(db, "seen_by=intune&seen_by=defender") == keys(estate, "a")
    assert run(db, "seen_by=vcenter&seen_by=tenable") == keys(estate, "c")
    assert run(db, "not_seen_by=intune&not_seen_by=tenable") == keys(estate, "d", "e")


def test_a_single_value_matches_as_before(db, estate):
    assert run(db, "stage=in_use") == keys(estate, "a", "b", "e")
    assert run(db, "subtype=Phone") == keys(estate, "f")
    assert run(db, f"owner={estate['bob']}") == keys(estate, "b")


def test_owner_none_still_excludes_team_owned_assets(db, estate):
    assert run(db, "owner=none") == keys(estate, "d", "e")


def test_quick_filters_still_count_active_assets_only(db, estate):
    assert estate["d"] not in run(db, "filter=no_owner&filter=unclassified")


def test_subtype_and_department_match_exactly(db, estate):
    assert run(db, "subtype=laptop") == []
    assert run(db, "department=Sale") == []


# ------------------------------------------------------------------ lenient and strict parsing
@pytest.mark.parametrize("raw,name", [
    ("category=hardware&category=nope", "category"), ("stage=in_use&stage=nope", "stage"),
    ("owner=none&owner=abc", "owner"), ("owner=1&owner=99999999999", "owner"),
    ("source=manual&source=nope", "source"), ("filter=stale&filter=nope", "filter"),
    ("cf_tier=Gold&cf_tier=Tin", "cf_tier"),
])
def test_lenient_drops_only_the_unknown_value_and_strict_names_the_parameter(db, estate, raw, name):
    flt = af.parse(db, QueryParams(raw))
    known = raw.split("&")[0].split("=", 1)[1]
    assert [p for p in flt.query_pairs() if p[0] == name] == [(name, known)]  # the known value, not the unknown one
    with pytest.raises(af.FilterError, match=f"^Unknown {name}: "):
        af.parse(db, QueryParams(raw), strict=True)


def test_one_stale_value_of_several_narrows_on_the_rest(db, estate):
    assert run(db, "subtype=Laptop&category=hardware&category=gone") == keys(estate, "a")


def test_duplicates_are_dropped(db, estate):
    flt = af.parse(db, QueryParams("stage=in_use&stage=in_use&stage= in_use "), strict=True)
    assert flt.stage == ("in_use",)


def test_blank_values_are_ignored(db, estate):
    flt = af.parse(db, QueryParams("stage=&stage=in_use&category=&cf_tier="), strict=True)
    assert flt.query_pairs() == [("stage", "in_use")]


def test_too_many_values_strict_refused_lenient_capped(db):
    raw = urlencode([("department", f"D{i:03d}") for i in range(af.MAX_VALUES + 5)])
    with pytest.raises(af.FilterError, match="^Too many values for department"):
        af.parse(db, QueryParams(raw), strict=True)
    assert af.parse(db, QueryParams(raw)).department == tuple(f"D{i:03d}" for i in range(af.MAX_VALUES))  # the first 50
    exactly = urlencode([("department", f"D{i:03d}") for i in range(af.MAX_VALUES)])
    assert len(af.parse(db, QueryParams(exactly), strict=True).department) == af.MAX_VALUES


def test_the_limit_counts_different_values(db):
    raw = urlencode([("department", "Same")] * (af.MAX_VALUES + 5))
    assert af.parse(db, QueryParams(raw), strict=True).department == ("Same",)


def test_search_text_takes_one_value_the_last_as_before(db, estate):
    flt = af.parse(db, QueryParams("q=laptop&q=server"), strict=True)
    assert flt.q == "server" and run(db, "q=laptop&q=server") == keys(estate, "b")  # 2.32.3 read the last value


def test_unknown_custom_field_strict_named(db, estate):
    with pytest.raises(af.FilterError, match="^Unknown custom field: cf_nope"):
        af.parse(db, QueryParams("cf_nope=1"), strict=True)
    assert not af.parse(db, QueryParams("cf_nope=1"))


def test_plain_mappings_take_lists(db, estate):
    flt = af.parse(db, {"stage": ["in_use", "planned"], "owner": "none"}, strict=True)
    assert flt.stage == ("planned", "in_use") and flt.owner == ("none",)  # lifecycle order


# ------------------------------------------------------------------ canonical order
def test_query_pairs_are_canonical_whatever_the_input_order(db, estate):
    a = af.parse(db, QueryParams(f"stage=planned&stage=in_use&owner={estate['bob']}&owner=none&owner={estate['ann']}"
                                 "&department=Sales&department=IT&cf_tier=Bronze&cf_tier=Gold&category=software"
                                 "&category=hardware&q=x&subtype=b&subtype=a"), strict=True)
    b = af.parse(db, QueryParams(f"q=x&category=hardware&category=software&subtype=a&subtype=b&cf_tier=Gold"
                                 f"&cf_tier=Bronze&department=IT&department=Sales&owner=none&owner={estate['ann']}"
                                 f"&owner={estate['bob']}&stage=in_use&stage=planned"), strict=True)
    assert a.query_pairs() == b.query_pairs()
    names = [k for k, _v in a.query_pairs()]
    assert names == ["q", "category", "category", "subtype", "subtype", "stage", "stage", "owner", "owner", "owner",
                     "department", "department", "cf_tier", "cf_tier"]
    assert [v for k, v in a.query_pairs() if k == "owner"][0] == "none"
    assert [v for k, v in a.query_pairs() if k == "cf_tier"] == ["Bronze", "Gold"]  # as text: options can be reordered
    assert [v for k, v in a.query_pairs() if k == "category"] == ["hardware", "software"]  # keys as text


def test_owner_ids_sort_as_numbers(db):
    flt = af.parse(db, QueryParams("owner=10&owner=9&owner=none"), strict=True)
    assert flt.owner == ("none", "9", "10")


def test_round_trip(db, estate):
    raw = f"q=x&category=hardware&subtype=Laptop&subtype=Server&stage=in_use&owner=none&owner={estate['ann']}" \
          "&classification=Internal&source=manual&source=intune&department=IT&filter=stale&cf_tier=Gold" \
          "&seen_by=vcenter&not_seen_by=tenable"
    flt = af.parse(db, QueryParams(raw), strict=True)
    assert af.parse(db, QueryParams(flt.query_pairs()), strict=True) == flt


def test_params_and_selected_for_templates(db, estate):
    flt = af.parse(db, QueryParams("q=x&stage=in_use&stage=planned&filter=stale"))
    params = flt.params()
    assert params["q"] == "x" and params["stage"] == ("planned", "in_use") and params["filter"] == ("stale",)
    assert flt.selected("filter") == ("stale",) and flt.selected("owner") == ()


def test_is_filter_param(db):
    assert all(af.is_filter_param(n) for n in ("q", "subtype", "filter", "cf_x", "seen_by", "not_seen_by"))
    assert not any(af.is_filter_param(n) for n in ("sort", "dir", "page", "alert", "limit"))


def test_text_choices_are_capped(db, estate, monkeypatch):
    from app.models import Asset
    monkeypatch.setattr(af, "MAX_TEXT_CHOICES", 2)
    assert af.text_choices(db, Asset.subtype) == ["Laptop", "Network device"]  # the first two in use, by text


def test_strict_names_the_first_bad_parameter_in_the_old_order(db, estate):
    for raw, name in (("seen_by=nope&category=nope", "category"), ("cf_missing=1&stage=nope", "stage"),
                      ("filter=nope&owner=x", "owner"), ("not_seen_by=nope&source=nope", "source")):
        with pytest.raises(af.FilterError, match=f"^Unknown {name}: "):
            af.parse(db, QueryParams(raw), strict=True)


def test_text_choices_offer_values_in_use_suggestions_and_choices(db, estate):
    from app.models import Asset
    values = af.text_choices(db, Asset.subtype, ("Not in use",), ("Tablet",))
    assert {"Laptop", "Server", "SaaS", "Tablet", "Not in use"} <= set(values)
    assert values == sorted(values, key=lambda v: (v.casefold(), v))
    assert "" not in af.text_choices(db, Asset.department)


# ------------------------------------------------------------------ the API
@pytest.mark.parametrize("raw,name", [
    ("stage=in_use&stage=nope", "stage"), ("category=hardware&category=nope", "category"),
    ("owner=none&owner=x", "owner"), ("source=manual&source=nope", "source"),
    ("filter=stale&filter=nope", "filter"), ("seen_by=vcenter&seen_by=nope", "seen_by"),
])
def test_api_answers_400_naming_the_parameter(admin_client, raw, name):
    response = admin_client.get(f"/api/v1/assets?{raw}")
    assert response.status_code == 400 and f"Unknown {name}" in response.json()["detail"]


def test_api_too_many_values_is_400(admin_client):
    raw = urlencode([("department", f"D{i}") for i in range(af.MAX_VALUES + 1)])
    response = admin_client.get(f"/api/v1/assets?{raw}")
    assert response.status_code == 400 and "department" in response.json()["detail"]


def test_list_export_and_api_agree_on_several_values(admin_client, db, estate):
    import csv
    import io
    raw = "subtype=Laptop&subtype=Server&subtype=Phone&stage=in_use&stage=planned"
    page = admin_client.get(f"/assets?{raw}").text
    listed = sorted(set(asset_tags(page)))
    export = admin_client.get(f"/export/assets.csv?{raw}").text
    exported = sorted(r["asset_tag"] for r in csv.DictReader(io.StringIO(export.lstrip("\ufeff"))))
    api = sorted(i["asset_tag"] for i in admin_client.get(f"/api/v1/assets?{raw}").json()["items"])
    assert listed == exported == api == keys(estate, "a", "b", "f")


def test_chips_name_deactivated_owners_with_one_statement(admin_client, db, estate, app):
    from sqlalchemy import event

    from app.models import User
    gone = [User(email=f"gone{i}@example.test", display_name=f"Gone {i}", role="viewer", is_active=False)
            for i in range(2)]  # two fit inside the chip's three-value cap
    db.add_all(gone)
    db.commit()
    def count(raw):
        statements = []
        listener = lambda *a, **k: statements.append(a[2])  # noqa: E731
        event.listen(app.state.engine, "before_cursor_execute", listener)
        try:
            page = admin_client.get(f"/assets?{raw}").text
        finally:
            event.remove(app.state.engine, "before_cursor_execute", listener)
        return page, len(statements)

    count(f"owner={gone[0].id}&owner={estate['ann']}")  # warm the per-session caches
    _one, one = count(f"owner={gone[0].id}&owner={estate['ann']}")  # the same rows as below, one deactivated owner
    page, three = count("&".join(f"owner={u.id}" for u in gone) + f"&owner={estate['ann']}")
    chip = _chip(page, "Owner is")["value"]
    for u in gone:
        assert u.display_name in chip  # the chip names deactivated owners, not "Unknown person"
    assert "Ann" in chip
    assert three == one  # every deactivated owner in one statement, not one each
