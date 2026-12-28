"""Shared filters (2.15.0), task F1 (docs/SHARED-FILTERS-SPEC.md): the asset list, the CSV export and the
API answer every filter query string with exactly the same assets — one filter, three surfaces.

Before 2.15.0 the three drifted (the API had no department and no cf_<key> filter; the list read the owner
id with int(), so owner=99999999999 reached PostgreSQL as a DataError). Each test below names the parity
it proves; the reasoning for which ones would have failed pre-2.15.0 is in the notes at the bottom.
"""
from __future__ import annotations

import csv
import io

import pytest

from app.models import SourceRecord, User, utcnow
from app.register.services import custom_fields
from tests.html_query import asset_tags
from tests.test_filter_builder_pages import _page_two_links, _query

SEED_KEYS = ("web", "db01", "lonely", "guest", "wildcard")


def _field(db, key="tier", kind="choice", choices=("Gold", "Silver")):
    field = custom_fields.add(db, key.title(), kind, [], False, "", list(choices), "admin@example.test", key=key)
    db.commit()
    return field


def _list_tags(page: str) -> list[str]:
    return sorted(set(asset_tags(page)))


def _csv_tags(text: str) -> list[str]:
    return sorted(row["asset_tag"] for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


@pytest.fixture()
def seeded(db, make_asset):
    """Five assets, a tier choice field, one owner and two sightings; every filter splits the set."""
    _field(db)
    owner = User(email="parity@example.test", display_name="Parity Owner", role="viewer", is_active=True)
    db.add(owner)
    db.commit()
    web = make_asset(name="web-01", category="hardware", lifecycle_stage="in_use", owner_id=owner.id,
                     classification="Internal", source="manual", department="Ops",
                     attributes={"custom": {"tier": "Gold"}})
    db01 = make_asset(name="db-01", category="software", lifecycle_stage="retired", owner_group="Team",
                      classification="Confidential", source="intune", department="IT",
                      attributes={"custom": {"tier": "Silver"}})
    lonely = make_asset(name="lonely-01", category="hardware", lifecycle_stage="in_use",
                        classification="", source="manual", department="Ops")
    guest = make_asset(name="new-guest", category="hardware", lifecycle_stage="planned", owner_id=owner.id,
                       classification="Internal", source="intune", department="")
    guest.discovered = True  # the named filter "discovered" reads Asset.discovered
    wildcard = make_asset(name="web_%safe", category="software", lifecycle_stage="in_use", owner_group="Team",
                          classification="", source="manual", department="Ops")
    db.add(SourceRecord(source="vcenter", external_id="vm-1", asset_id=db01.id, synced_at=utcnow()))
    db.add(SourceRecord(source="tenable", external_id="scan-1", asset_id=guest.id, synced_at=utcnow()))
    db.add(SourceRecord(source="vcenter", external_id="vm-0", asset_id=web.id, synced_at=utcnow()))
    db.add(SourceRecord(source="tenable", external_id="scan-0", asset_id=web.id, synced_at=utcnow()))
    db.commit()
    return {"owner": str(owner.id), "web": web.asset_tag, "db01": db01.asset_tag, "lonely": lonely.asset_tag,
            "guest": guest.asset_tag, "wildcard": wildcard.asset_tag}


def _surfaces(admin_client, raw: str) -> tuple[list[str], list[str], list[str]]:
    """(list page, CSV export, API) tags for one query string; every surface must answer 200."""
    page = admin_client.get(f"/assets?{raw}")
    assert page.status_code == 200, raw
    export = admin_client.get(f"/export/assets.csv?{raw}")
    assert export.status_code == 200, raw
    api = admin_client.get(f"/api/v1/assets?{raw}")
    assert api.status_code == 200, raw
    return (_list_tags(page.text), _csv_tags(export.text),
            sorted(item["asset_tag"] for item in api.json()["items"]))


# ------------------------------------------------------------------ one filter, three surfaces
# (query string, seeded keys that must match). "%25" keeps a literal % in the q value.
PARITY = [
    ("q=web", ["web", "wildcard"]),
    ("q=web_%25safe", ["wildcard"]),                    # % and _ match literally, not as wildcards
    ("category=software", ["db01", "wildcard"]),
    ("category=hardware", ["web", "lonely", "guest"]),
    ("stage=in_use", ["web", "lonely", "wildcard"]),
    ("stage=retired", ["db01"]),
    ("stage=planned", ["guest"]),
    ("owner={owner}", ["web", "guest"]),
    ("owner=none", ["lonely"]),
    ("classification=Internal", ["web", "guest"]),
    ("classification=Confidential", ["db01"]),
    ("source=manual", ["web", "lonely", "wildcard"]),
    ("source=intune", ["db01", "guest"]),
    ("department=Ops", ["web", "lonely", "wildcard"]),  # API ignored this before 2.15.0
    ("department=IT", ["db01"]),
    ("filter=no_owner", ["lonely"]),
    ("filter=unclassified", ["lonely", "wildcard"]),
    ("filter=discovered", ["guest"]),
    ("cf_tier=Gold", ["web"]),                          # API ignored cf_* before 2.15.0
    ("cf_tier=Silver", ["db01"]),
    ("seen_by=vcenter", ["web", "db01"]),
    ("seen_by=tenable", ["web", "guest"]),
    ("not_seen_by=vcenter", ["lonely", "guest", "wildcard"]),
    ("seen_by=vcenter&seen_by=tenable", ["web"]),          # repeated parameter: seen by both
    ("seen_by=vcenter&not_seen_by=tenable", ["db01"]),       # seen_by with not_seen_by
    ("department=Ops&cf_tier=Gold", ["web"]),                # custom field with another parameter
    ("category=hardware&stage=in_use", ["web", "lonely"]),   # two parameters at once
    ("owner=none&department=Ops", ["lonely"]),
    ("cf_tier=Silver&category=software", ["db01"]),          # custom field with a category
    ("classification=Confidential&department=IT", ["db01"]),
    ("category=software&seen_by=vcenter", ["db01"]),
]


@pytest.mark.parametrize("raw,keys", PARITY)
def test_list_export_and_api_answer_alike(admin_client, seeded, raw, keys):
    """Every parameter, alone or combined: the same tags through the list, the CSV and the API."""
    raw = raw.format(**seeded)
    expected = sorted(seeded[k] for k in keys)
    everything = sorted(seeded[k] for k in SEED_KEYS)
    assert 0 < len(expected) < len(everything), raw  # the filter must actually matter
    listed, exported, api = _surfaces(admin_client, raw)
    assert listed == exported == api == expected, raw


@pytest.mark.parametrize("raw,name", [
    ("category=nope", "category"),
    ("stage=nope", "stage"),
    ("filter=nope", "filter"),
    ("source=nope", "source"),
    ("seen_by=nope", "seen_by"),
    ("not_seen_by=nope", "not_seen_by"),
    ("cf_tier=Bronze", "cf_tier"),      # a value the field does not offer
    ("cf_nope=Gold", "cf_nope"),        # a field that does not exist
    ("owner=99999999999", "owner"),     # past PostgreSQL's integer range (a DataError pre-2.15.0)
    ("owner=abc", "owner"),
])
def test_unknown_values_pause_the_list_and_refuse_the_export_and_api(admin_client, seeded, raw, name):
    """An invalid condition cannot silently expand the list or export (#119)."""
    listed, exported, api = _surfaces(admin_client, "")
    assert listed == exported == api == sorted(seeded[k] for k in SEED_KEYS)
    page = admin_client.get(f"/assets?{raw}")
    assert page.status_code == 200 and "View paused" in page.text and not _list_tags(page.text), raw
    export = admin_client.get(f"/export/assets.csv?{raw}")
    assert export.status_code == 400 and name in export.text, raw
    refused = admin_client.get(f"/api/v1/assets?{raw}")
    assert refused.status_code == 400 and name in refused.text, raw


# ------------------------------------------------------------------ the edges in between
def test_no_filter_every_surface_returns_the_whole_seed(admin_client, seeded):
    listed, exported, api = _surfaces(admin_client, "")
    assert listed == exported == api == sorted(seeded[k] for k in SEED_KEYS)


def test_a_query_nobody_matches_is_agreed_empty_by_all_three(admin_client, seeded):
    listed, exported, api = _surfaces(admin_client, "q=zz-no-such-thing")
    assert listed == exported == api == []


def test_unknown_classification_and_department_are_never_refused_but_match_exactly(admin_client, seeded):
    """Free-text parameters (spec decision 6): a 200 everywhere, not a single match, no 400."""
    raw = "classification=Defunct+level&department=Ghost+Team"
    page = admin_client.get(f"/assets?{raw}")
    export = admin_client.get(f"/export/assets.csv?{raw}")
    api = admin_client.get(f"/api/v1/assets?{raw}")
    assert (page.status_code, export.status_code, api.status_code) == (200, 200, 200)
    assert _list_tags(page.text) == _csv_tags(export.text) == sorted(i["asset_tag"] for i in api.json()["items"]) == []


def test_a_bookmarked_filter_link_survives_the_pager(admin_client, db, make_asset):
    """The list's page-2 link must keep the filters, or the next page stops honouring them."""
    _field(db)
    for i in range(55):
        make_asset(name=f"pager-{i:02d}", department="Ops", attributes={"custom": {"tier": "Gold"}})
    page = admin_client.get("/assets?department=Ops&cf_tier=Gold&sort=name&dir=desc").text
    for link in _page_two_links(page, "/assets"):
        for part in ("department=Ops", "cf_tier=Gold", "sort=name", "dir=desc"):
            assert part in link and tuple(part.split("=")) in _query(link)
