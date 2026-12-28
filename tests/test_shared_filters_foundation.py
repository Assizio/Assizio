"""Shared filters (2.15.0): app/register/services/asset_filters.py parses and applies every asset filter for the list, the
CSV export and the API (docs/SHARED-FILTERS-SPEC.md; FINAL). Task F1 adds the full parity matrix."""
from __future__ import annotations

from datetime import timedelta

import pytest
from starlette.datastructures import QueryParams

from app.models import SourceRecord, User, utcnow
from app.register.services import asset_filters as af
from app.register.services import custom_fields
from tests.html_query import asset_tags
from tests.test_filter_builder_pages import _page_two_links, _query


def _tags(query) -> list[str]:
    return sorted(a.asset_tag for a in query.all())


def _field(db, key="tier", kind="choice", choices=("Gold", "Silver")):
    field = custom_fields.add(db, key.title(), kind, [], False, "", list(choices), "admin@example.test", key=key)
    db.commit()
    return field


# ------------------------------------------------------------------ parsing
def test_blank_parameters_mean_no_filter(db):
    flt = af.parse(db, QueryParams("q=&category=&owner=&filter="))
    assert not flt and flt.query_pairs() == []


@pytest.mark.parametrize("query,name", [("category=nope", "category"), ("stage=nope", "stage"),
                                        ("owner=abc", "owner"), ("owner=99999999999", "owner"),
                                        ("source=nope", "source"), ("filter=nope", "filter"),
                                        ("seen_by=nope", "seen_by"), ("not_seen_by=nope", "not_seen_by")])
def test_lenient_drops_and_strict_names_the_parameter(db, query, name):
    assert not af.parse(db, QueryParams(query))
    with pytest.raises(af.FilterError, match=f"^Unknown {name}"):
        af.parse(db, QueryParams(query), strict=True)


def test_seen_and_not_seen_naming_one_tool_is_refused_strictly(db):
    with pytest.raises(af.FilterError, match="both name vcenter"):
        af.parse(db, QueryParams("seen_by=vcenter&not_seen_by=vcenter"), strict=True)


def test_custom_fields(db):
    _field(db)
    flt = af.parse(db, QueryParams("cf_tier=Gold&cf_nope=1&cf_tier2="))
    assert [(f.key, v) for f, v in flt.custom] == [("tier", ("Gold",))]  # a tuple of values from 2.33.0
    assert not af.parse(db, QueryParams("cf_tier=Bronze")).custom
    with pytest.raises(af.FilterError, match="cf_tier"):
        af.parse(db, QueryParams("cf_tier=Bronze"), strict=True)
    with pytest.raises(af.FilterError, match="custom field"):
        af.parse(db, QueryParams("cf_nope=1"), strict=True)


def test_classification_and_department_are_free_text(db):
    flt = af.parse(db, QueryParams("classification=Retired level&department=Ops"), strict=True)
    assert (flt.classification, flt.department) == (("Retired level",), ("Ops",))  # tuples from 2.33.0


def test_query_pairs_round_trip(db):
    _field(db)
    raw = "q=web&category=hardware&stage=in_use&owner=none&source=manual&department=Ops&filter=no_owner" \
          "&cf_tier=Gold&seen_by=vcenter&not_seen_by=tenable&classification=Internal"
    flt = af.parse(db, QueryParams(raw), strict=True)
    again = af.parse(db, QueryParams(flt.query_pairs()), strict=True)
    assert again == flt and len(flt.query_pairs()) == 11


def test_plain_mappings_work_too(db):
    flt = af.parse(db, {"stage": "in_use", "seen_by": ["vcenter", "azure"]})
    assert flt.stage == ("in_use",) and flt.tools.seen == ("vcenter", "azure")


# ------------------------------------------------------------------ applying
def test_each_filter_narrows(db, make_asset):
    owner = User(email="o@example.test", display_name="O", role="viewer", is_active=True)
    db.add(owner)
    db.commit()
    a = make_asset(name="web-01", owner_id=owner.id, department="Ops", source="intune")
    b = make_asset(name="db-01", category="software", lifecycle_stage="retired", classification="Confidential")
    c = make_asset(name="WEB_%", owner_group="Team")
    run = lambda raw: _tags(af.asset_query(db, af.parse(db, QueryParams(raw))))  # noqa: E731
    assert run("q=web") == sorted([a.asset_tag, c.asset_tag])
    assert run("q=_%") == [c.asset_tag]  # % and _ match literally
    assert run("category=software") == [b.asset_tag]
    assert run("stage=retired") == [b.asset_tag]
    assert run(f"owner={owner.id}") == [a.asset_tag]
    assert run("owner=none") == [b.asset_tag]
    assert run("classification=Confidential") == [b.asset_tag]
    assert run("source=intune") == [a.asset_tag]
    assert run("department=Ops") == [a.asset_tag]
    assert run("filter=no_owner") == []  # b has no owner but is retired: named filters count active assets
    assert run("owner=99999999999") == sorted([a.asset_tag, b.asset_tag, c.asset_tag])  # ignored, no error


def test_custom_and_tool_filters_apply(db, make_asset):
    _field(db)
    gold = make_asset(name="gold", attributes={"custom": {"tier": "Gold"}})
    make_asset(name="silver", attributes={"custom": {"tier": "Silver"}})
    seen = make_asset(name="seen")
    db.add(SourceRecord(source="vcenter", external_id="vm-1", asset_id=seen.id, synced_at=utcnow() - timedelta(days=1)))
    db.commit()
    assert _tags(af.asset_query(db, af.parse(db, QueryParams("cf_tier=Gold")))) == [gold.asset_tag]
    assert _tags(af.asset_query(db, af.parse(db, QueryParams("seen_by=vcenter")))) == [seen.asset_tag]
    assert seen.asset_tag not in _tags(af.asset_query(db, af.parse(db, QueryParams("not_seen_by=vcenter"))))


# ------------------------------------------------------------------ the three surfaces agree
def _list_tags(page: str) -> list[str]:
    return sorted(set(asset_tags(page)))


def _csv_tags(text: str) -> list[str]:
    import csv
    import io
    return sorted(row["asset_tag"] for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


@pytest.mark.parametrize("raw", ["department=Ops", "cf_tier=Gold", "owner=none&stage=in_use", "q=web"])
def test_list_export_and_api_agree(admin_client, db, make_asset, raw):
    """Before 2.15.0 the API ignored department and cf_<key>, so it answered with every asset."""
    _field(db)
    make_asset(name="web-gold", department="Ops", attributes={"custom": {"tier": "Gold"}})
    make_asset(name="db-plain", owner_group="Team")
    make_asset(name="other")
    listed = _list_tags(admin_client.get(f"/assets?{raw}").text)
    exported = _csv_tags(admin_client.get(f"/export/assets.csv?{raw}").text)
    api = sorted(item["asset_tag"] for item in admin_client.get(f"/api/v1/assets?{raw}").json()["items"])
    assert listed == exported == api and 0 < len(listed) < 3


def test_impossible_owner_id_no_longer_reaches_the_database(admin_client, make_asset):
    asset = make_asset(name="one")
    assert asset.asset_tag in admin_client.get("/assets").text
    assert asset.asset_tag in admin_client.get("/export/assets.csv").text
    page = admin_client.get("/assets?owner=99999999999")
    assert page.status_code == 200 and "View paused" in page.text and asset.asset_tag not in page.text
    export = admin_client.get("/export/assets.csv?owner=99999999999")
    assert export.status_code == 400 and asset.asset_tag not in export.text
    response = admin_client.get("/api/v1/assets?owner=99999999999")
    assert response.status_code == 400 and "Unknown owner" in response.text


def test_api_names_an_unknown_custom_field(admin_client):
    response = admin_client.get("/api/v1/assets?cf_missing=x")
    assert response.status_code == 400 and "cf_missing" in response.text


def test_pager_links_keep_every_filter(admin_client, db, make_asset):
    _field(db)
    for i in range(55):
        make_asset(name=f"web-{i:02d}", department="Ops", attributes={"custom": {"tier": "Gold"}})
    page = admin_client.get("/assets?q=web&department=Ops&cf_tier=Gold&seen_by=&sort=name&dir=desc").text
    for link in _page_two_links(page, "/assets"):
        for part in ("q=web", "department=Ops", "cf_tier=Gold", "sort=name", "dir=desc"):
            assert part in link and tuple(part.split("=")) in _query(link)
