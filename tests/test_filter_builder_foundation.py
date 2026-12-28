"""Filters built from a field, an operator and values (2.39.0, FINAL; docs/FILTER-BUILDER-SPEC.md, design calls 8 to
19): the new operators on the asset, contract and software request filters, their edges, the canonical order, the
strict messages and the API's 400s.

Core's tests. Those that need ee/ are in ee/tests/test_filter_builder_foundation.py.
"""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlencode

import pytest
from starlette.datastructures import QueryParams

from app import constants
from app.collaboration.services import request_filters as rf
from app.models import Asset, Contract, SoftwareRequest, SourceRecord, Supplier, User, today_utc, utcnow
from app.register.services import asset_filters as af, contract_filters as cf, custom_fields, filter_ops


def _tags(db, raw: str, strict: bool = False, today=None) -> list[str]:
    flt = af.parse(db, QueryParams(raw), strict=strict, today=today)
    return sorted(a.asset_tag for a in af.apply(db.query(Asset), flt, db, today).all())


@pytest.fixture()
def estate(db, make_asset):
    custom_fields.add(db, "Tier", "choice", [], False, "", ["Gold", "Silver"], "admin@example.test", key="tier")
    custom_fields.add(db, "Encrypted", "checkbox", [], False, "", [], "admin@example.test", key="encrypted")
    db.commit()
    ann = User(email="ann@example.test", display_name="Ann", role="viewer", is_active=True)
    db.add(ann)
    db.commit()
    today = today_utc()
    a = make_asset(name="Laptop 100% A", category="hardware", subtype="Laptop", lifecycle_stage="in_use",
                   owner_id=ann.id, classification="Internal", source="intune", department="Sales",
                   manufacturer="Lenovo", model="T14", hostname="lap-a", serial_number="SN_1", os_name="Windows 11",
                   warranty_end=today, purchase_date=today - timedelta(days=30),
                   attributes={"custom": {"tier": "Gold", "encrypted": True}})
    b = make_asset(name="Server B", category="hardware", subtype="Server", lifecycle_stage="in_use",
                   owner_group="Infra", classification="Confidential", source="manual", department="IT",
                   manufacturer="Dell", hostname="srv-b", serial_number="SN-2", os_name="Ubuntu",
                   warranty_end=today - timedelta(days=30), next_review=today - timedelta(days=31),
                   attributes={"custom": {"tier": "Silver"}})
    c = make_asset(name="Unknown C", category="software", lifecycle_stage="retired", classification="",
                   source="vcenter", warranty_end=today + timedelta(days=1), purchase_date=today - timedelta(days=31))
    d = make_asset(name="Phone D", category="hardware", subtype="Phone", lifecycle_stage="planned",
                   classification="Internal", source="import", department="Sales", manufacturer="lenovo",
                   warranty_end=today - timedelta(days=31))
    now = utcnow()
    for asset, kind in ((a, "intune"), (a, "defender"), (b, "tenable"), (c, "vcenter"), (c, "tenable")):
        db.add(SourceRecord(source=kind, external_id=f"{kind}-{asset.id}", asset_id=asset.id, synced_at=now))
    db.commit()
    return {"ann": str(ann.id), "today": today, **{k: v.asset_tag for k, v in dict(a=a, b=b, c=c, d=d).items()}}


# ---------------------------------------------------------------- is not: the exact complement
COMPLEMENTS = [
    ("category", ["hardware"]), ("category", ["hardware", "software"]), ("subtype", ["Laptop"]),
    ("subtype", ["Laptop", "Phone"]), ("stage", ["in_use"]), ("owner", ["none"]), ("owner", ["{ann}"]),
    ("owner", ["none", "{ann}"]), ("classification", ["Internal"]), ("classification", ["Confidential", "Gone"]),
    ("source", ["manual", "intune"]), ("department", ["Sales"]), ("filter", ["no_owner"]),
    ("filter", ["warranty_expired", "unclassified"]), ("cf_tier", ["Gold"]), ("cf_encrypted", ["no"]),
    ("cf_encrypted", ["yes"]),
]


@pytest.mark.parametrize("name,values", COMPLEMENTS)
def test_is_not_is_the_exact_complement_of_is_empty_values_included(db, estate, name, values):
    values = [v.format(**estate) for v in values]
    every = _tags(db, "")
    yes = _tags(db, urlencode([(name, v) for v in values]))
    no = _tags(db, urlencode([("not_" + name, v) for v in values]))
    assert sorted(yes + no) == every and not set(yes) & set(no)


def test_subtype_is_not_lists_assets_with_no_subtype(db, estate):
    assert estate["c"] in _tags(db, "not_subtype=Laptop")
    assert _tags(db, "not_category=hardware") == [estate["c"]]


def test_seen_by_any_matches_any_tool_and_not_seen_by_is_its_complement(db, estate):
    assert _tags(db, "seen_by_any=intune&seen_by_any=vcenter") == sorted([estate["a"], estate["c"]])
    assert _tags(db, "seen_by=intune&seen_by=vcenter") == []                        # seen_by keeps "every tool"
    yes = _tags(db, "seen_by_any=tenable&seen_by_any=defender")
    no = _tags(db, "not_seen_by=tenable&not_seen_by=defender")
    assert sorted(yes + no) == _tags(db, "") and not set(yes) & set(no)
    assert _tags(db, "seen_by=tenable&seen_by_any=vcenter&seen_by_any=intune") == [estate["c"]]


def test_contradictions_are_allowed_and_match_nothing(db, estate):
    assert _tags(db, "category=hardware&not_category=hardware", strict=True) == []
    with pytest.raises(af.FilterError, match="seen_by and not_seen_by both name tenable"):
        af.parse(db, QueryParams("seen_by=tenable&not_seen_by=tenable"), strict=True)


# ---------------------------------------------------------------- contains
def test_contains_ignores_case_takes_percent_literally_and_matches_any_value(db, estate):
    assert _tags(db, "manufacturer_contains=LENOVO") == sorted([estate["a"], estate["d"]])
    assert _tags(db, "name_contains=100%25") == [estate["a"]]
    assert _tags(db, "name_contains=%25") == [estate["a"]]
    assert _tags(db, "serial_number_contains=SN_") == [estate["a"]]       # _ is not a wildcard
    assert _tags(db, "hostname_contains=lap&hostname_contains=srv") == sorted([estate["a"], estate["b"]])
    assert _tags(db, "os_name_contains=win&model_contains=t1") == [estate["a"]]


def test_contains_refuses_a_value_over_100_characters(db, estate):
    long = "x" * 101
    with pytest.raises(af.FilterError, match="Too long a value for name_contains \\(at most 100 characters\\)"):
        af.parse(db, QueryParams(f"name_contains={long}"), strict=True)
    assert not af.parse(db, QueryParams(f"name_contains={long}")).contains
    assert af.parse(db, QueryParams("name_contains=" + "x" * 100), strict=True).contains == (("name", ("x" * 100,)),)


# ---------------------------------------------------------------- dates at the edges
def test_before_and_after_never_include_the_day_itself(db, estate):
    today = estate["today"]
    assert _tags(db, f"warranty_end_before={today.isoformat()}", today=today) == sorted([estate["b"], estate["d"]])
    assert _tags(db, f"warranty_end_after={today.isoformat()}", today=today) == [estate["c"]]
    day = (today - timedelta(days=30)).isoformat()
    assert _tags(db, f"warranty_end_after={(today - timedelta(days=31)).isoformat()}&warranty_end_before="
                     f"{(today + timedelta(days=1)).isoformat()}", today=today) == sorted([estate["a"], estate["b"]])
    assert estate["b"] not in _tags(db, f"warranty_end_before={day}", today=today)


def test_within_the_last_n_days_runs_from_n_days_ago_to_today_inclusive(db, estate):
    today = estate["today"]
    assert _tags(db, "warranty_end_within=30", today=today) == sorted([estate["a"], estate["b"]])   # today and today-30
    assert _tags(db, "warranty_end_within=29", today=today) == [estate["a"]]
    assert _tags(db, "warranty_end_within=31", today=today) == sorted([estate["a"], estate["b"], estate["d"]])
    assert estate["c"] not in _tags(db, "warranty_end_within=3650", today=today)                 # tomorrow is not
    assert _tags(db, "next_review_within=31", today=today) == [estate["b"]]
    assert _tags(db, "purchase_date_within=30", today=today) == [estate["a"]]


def test_a_record_with_no_date_never_matches_a_date_filter(db, estate):
    today = estate["today"]
    for raw in ("support_end_before=2999-01-01", "support_end_after=1900-01-01", "support_end_within=3650"):
        assert _tags(db, raw, today=today) == []


def test_today_is_the_utc_day_and_moves_with_the_day_passed_in(db, estate):
    today = estate["today"]
    assert _tags(db, "warranty_end_within=1", today=today + timedelta(days=1)) == sorted([estate["a"], estate["c"]])


@pytest.mark.parametrize("raw,message", [
    ("warranty_end_before=2026-02-30", "Not a date for warranty_end_before: 2026-02-30 (use YYYY-MM-DD)"),
    ("warranty_end_after=1/1/2026", "Not a date for warranty_end_after: 1/1/2026 (use YYYY-MM-DD)"),
    ("warranty_end_before=\u0662026-01-01", "Not a date for warranty_end_before"),
    ("warranty_end_within=0", "Not a number of days for warranty_end_within: 0 (1 to 3650)"),
    ("warranty_end_within=3651", "Not a number of days for warranty_end_within: 3651 (1 to 3650)"),
    ("warranty_end_within=1e3", "Not a number of days for warranty_end_within: 1e3 (1 to 3650)"),
    ("warranty_end_within=\u0663", "Not a number of days for warranty_end_within"),
    ("warranty_end_within=30&warranty_end_within=60", "Only one value for warranty_end_within"),
])
def test_strict_parsing_refuses_bad_dates_and_day_counts_by_name(db, estate, raw, message):
    with pytest.raises(af.FilterError) as caught:
        af.parse(db, QueryParams(raw), strict=True)
    assert str(caught.value).startswith(message)
    assert not af.parse(db, QueryParams(raw.split("&")[0] if "Only one" not in message else "")).dates


def test_lenient_parsing_takes_the_last_date_value_that_is_not_blank(db, estate):
    flt = af.parse(db, QueryParams("warranty_end_within=30&warranty_end_within=60&warranty_end_within="))
    assert flt.dates == (("warranty_end", filter_ops.DateRange(within=60)),)
    flt = af.parse(db, QueryParams("warranty_end_within=30&warranty_end_within=nope"))
    assert flt.dates == ()      # the last one counts, and it is not valid


def test_filter_ops_day_parsing():
    assert filter_ops.parse_day("2026-12-02").isoformat() == "2026-12-02"
    for bad in ("2026-2-02", "2026-12-02 ", "20261202", "", "2026-13-01", "\uff12026-12-02"):
        assert filter_ops.parse_day(bad) is None
    assert [filter_ops.parse_days(x) for x in ("1", "3650", "0", "3651", "01", "-1", "")] == [1, 3650, None, None, 1,
                                                                                            None, None]


# ---------------------------------------------------------------- canonical order and strict order
def test_query_pairs_put_the_new_parameters_after_the_old_in_a_fixed_order(db, estate):
    raw = ("warranty_end_within=7&name_contains=b&name_contains=a&not_cf_tier=Gold&not_stage=retired&seen_by_any=snow"
           "&not_seen_by=tenable&seen_by=intune&cf_tier=Silver&filter=stale&department=IT&q=x&category=hardware"
           f"&not_owner={estate['ann']}&not_owner=none&warranty_end_before=2030-01-01&purchase_date_after=2020-01-01"
           "&not_category=software&seen_by_any=defender")
    pairs = af.parse(db, QueryParams(raw), strict=True).query_pairs()
    assert [k for k, _v in pairs] == [
        "q", "category", "department", "filter", "cf_tier", "seen_by", "not_seen_by", "seen_by_any", "seen_by_any",
        "not_category", "not_stage", "not_owner", "not_owner", "not_cf_tier", "name_contains", "name_contains",
        "warranty_end_before", "warranty_end_within", "purchase_date_after"]
    assert pairs[7:9] == [("seen_by_any", "defender"), ("seen_by_any", "snow")]
    assert pairs[11:13] == [("not_owner", "none"), ("not_owner", estate["ann"])]
    assert pairs[14:16] == [("name_contains", "a"), ("name_contains", "b")]
    again = af.parse(db, QueryParams(urlencode(pairs)), strict=True).query_pairs()
    assert again == pairs


def test_strict_parsing_names_a_bad_old_parameter_before_any_new_one(db, estate):
    with pytest.raises(af.FilterError, match="^Unknown category: nope$"):
        af.parse(db, QueryParams("not_stage=nope&warranty_end_within=0&category=nope"), strict=True)
    with pytest.raises(af.FilterError, match="^Unknown seen_by: nope$"):
        af.parse(db, QueryParams("seen_by_any=nope&seen_by=nope"), strict=True)
    with pytest.raises(af.FilterError, match="^Unknown not_stage: nope$"):
        af.parse(db, QueryParams("warranty_end_within=0&not_stage=nope"), strict=True)
    with pytest.raises(af.FilterError, match="^Unknown custom field: not_cf_gone$"):
        af.parse(db, QueryParams("not_cf_gone=x"), strict=True)
    with pytest.raises(af.FilterError, match="^Unknown seen_by_any: nope$"):
        af.parse(db, QueryParams("seen_by_any=nope"), strict=True)
    too_many = urlencode([("not_subtype", f"s{i}") for i in range(51)])
    with pytest.raises(af.FilterError, match="^Too many values for not_subtype \\(at most 50\\)$"):
        af.parse(db, QueryParams(too_many), strict=True)
    assert len(af.parse(db, QueryParams(too_many)).not_subtype) == 50


def test_lenient_parsing_drops_bad_new_values_and_keeps_the_rest(db, estate):
    flt = af.parse(db, QueryParams("not_stage=nope&not_stage=retired&not_owner=abc&not_cf_gone=x&seen_by_any=nope"))
    assert flt.not_stage == ("retired",) and flt.not_owner == () and flt.not_custom == ()
    assert flt.tools.seen_any == ()


def test_every_new_parameter_is_a_filter_parameter_and_builder_state_is_not():
    for name in af.NEW_PARAMS + ("not_cf_tier",):
        assert af.is_filter_param(name), name
    for name in ("fb", "fbop", "fbq", "sort", "dir", "page", "not_", "not_q", "seen_by_all", "name_has"):
        assert not af.is_filter_param(name), name


def test_the_list_ignores_builder_state_and_unknown_names(admin_client, db, estate):
    page = admin_client.get("/assets?not_category=software&fb=category&fbop=is&fbq=x&bogus=1")
    assert page.status_code == 200
    assert estate["c"] not in page.text and estate["a"] in page.text


@pytest.mark.parametrize("raw,detail", [
    ("bogus=1", "Unknown parameter: bogus"),
    ("warranty_end_befor=2026-01-01", "Unknown parameter: warranty_end_befor"),
    ("fb=category", "Unknown parameter: fb"),
    ("category=hardware&fbq=x", "Unknown parameter: fbq"),
    ("not_stage=nope", "Unknown not_stage: nope"),
    ("warranty_end_within=0", "Not a number of days for warranty_end_within: 0 (1 to 3650)"),
    ("category=nope&bogus=1", "Unknown category: nope"),       # a value 2.38.0 refused keeps its message
])
def test_the_api_refuses_unknown_parameters_operators_and_values_by_name(admin_client, estate, raw, detail):
    response = admin_client.get(f"/api/v1/assets?{raw}")
    assert response.status_code == 400 and response.json()["detail"] == detail


def test_the_api_takes_the_new_operators(admin_client, estate):
    response = admin_client.get("/api/v1/assets?not_category=software&seen_by_any=intune&page=1&limit=10")
    assert response.status_code == 200
    assert [item["asset_tag"] for item in response.json()["items"]] == [estate["a"]]


# ---------------------------------------------------------------- contracts and software requests
@pytest.fixture()
def contracts(db, make_contract):
    owner = User(email="cora@example.test", display_name="Cora", role="viewer", is_active=True)
    acme, zeta = Supplier(name="Acme"), Supplier(name="Zeta")
    db.add_all([owner, acme, zeta])
    db.commit()
    today = today_utc()
    made = [
        make_contract(name="Overdue", kind="support", status="upcoming", end_date=today - timedelta(days=1),
                      owner_id=owner.id, supplier_id=acme.id, reference="AB-1", start_date=today - timedelta(days=400)),
        make_contract(name="Soon", kind="licence", status="in_review", end_date=today + timedelta(days=20),
                      supplier_id=zeta.id, reference="ZZ-9"),
        make_contract(name="Later", kind="warranty", status="upcoming", end_date=today + timedelta(days=70)),
        make_contract(name="Renewed", kind="support", status="renewed", end_date=today + timedelta(days=5),
                      owner_id=owner.id),
        make_contract(name="Open ended", kind="subscription", status="upcoming"),
    ]
    return {"owner": str(owner.id), "acme": str(acme.id), "zeta": str(zeta.id), "today": today,
            "ids": {c.name: c.id for c in made}}


def _contracts(db, raw: str, today, strict=False) -> list[str]:
    flt = cf.parse(db, QueryParams(raw), strict=strict)
    return sorted(c.name for c in cf.apply(db.query(Contract), flt, today).all())


@pytest.mark.parametrize("name,values", [
    ("kind", ["support"]), ("kind", ["support", "licence"]), ("status", ["upcoming"]), ("owner", ["{owner}"]),
    ("supplier", ["{acme}"]), ("supplier", ["{acme}", "{zeta}"]), ("due", ["overdue"]), ("due", ["30", "90"]),
])
def test_contract_is_not_is_the_exact_complement_of_is(db, contracts, name, values):
    values = [v.format(**contracts) for v in values]
    every = _contracts(db, "", contracts["today"])
    yes = _contracts(db, urlencode([(name, v) for v in values]), contracts["today"])
    no = _contracts(db, urlencode([("not_" + name, v) for v in values]), contracts["today"])
    assert sorted(yes + no) == every and not set(yes) & set(no)


def test_contract_due_keeps_open_renewals_only_and_takes_several_windows(db, contracts):
    today = contracts["today"]
    assert _contracts(db, "due=30", today) == ["Soon"]                 # Renewed ends in 5 days but is not open
    assert _contracts(db, "due=overdue&due=90", today) == ["Later", "Overdue", "Soon"]


def test_contract_contains_dates_and_supplier(db, contracts):
    today = contracts["today"]
    assert _contracts(db, "reference_contains=ab", today) == ["Overdue"]
    assert _contracts(db, f"supplier={contracts['zeta']}", today) == ["Soon"]
    assert _contracts(db, "end_date_within=1", today) == ["Overdue"]
    assert _contracts(db, f"end_date_after={today.isoformat()}", today) == ["Later", "Renewed", "Soon"]
    assert _contracts(db, "start_date_within=3650", today) == ["Overdue"]


@pytest.mark.parametrize("raw,detail", [
    ("kind=" + "x" * 80, "Unknown kind: " + "x" * 80),                 # the 2.38.0 message, value in full
    ("owner=abc", "Unknown owner: abc"), ("due=45", "Unknown due: 45"), ("status=nope", "Unknown status: nope"),
    ("supplier=abc", "Unknown supplier: abc"), ("not_kind=nope", "Unknown not_kind: nope"),
    ("end_date_before=tomorrow", "Not a date for end_date_before: tomorrow (use YYYY-MM-DD)"),
    ("bogus=1", "Unknown parameter: bogus"), ("fb=kind", "Unknown parameter: fb"),
])
def test_the_contracts_api_refuses_by_name(admin_client, contracts, raw, detail):
    response = admin_client.get(f"/api/v1/contracts?{raw}")
    assert response.status_code == 400 and response.json()["detail"] == detail


def test_the_contracts_list_and_api_agree_on_the_new_operators(admin_client, contracts):
    raw = f"not_kind=warranty&supplier={contracts['acme']}&supplier={contracts['zeta']}"
    api = admin_client.get(f"/api/v1/contracts?{raw}")
    assert api.status_code == 200
    assert sorted(item["name"] for item in api.json()["items"]) == ["Overdue", "Soon"]
    page = admin_client.get(f"/contracts?{raw}")
    assert page.status_code == 200 and "Overdue" in page.text and "Later" not in page.text


def test_contract_pager_keeps_every_filter(admin_client, db, contracts, make_contract):
    for i in range(55):
        make_contract(name=f"Bulk {i}", kind="support", status="upcoming", supplier_id=int(contracts["acme"]))
    page = admin_client.get(f"/contracts?supplier={contracts['acme']}&not_status=renewed")
    assert f"/contracts?supplier={contracts['acme']}&amp;not_status=renewed&amp;page=2" in page.text


@pytest.fixture()
def requests_(db):
    today = today_utc()
    for name, decision, kind, days in (("Alpha", "approved", None, 0), ("Beta", "denied", None, 10),
                                       ("Gamma", "approved_conditions", None, None)):
        db.add(SoftwareRequest(application_name=name, fs_ticket=name[:2].upper(), requester_email=f"{name}@x.test",
                               decision=decision, application_type=kind,
                               decision_date=None if days is None else today - timedelta(days=days)))
    db.commit()
    return today


def test_request_operators(db, requests_):
    def names(raw):
        return sorted(r.application_name for r in rf.apply(db.query(SoftwareRequest),
                                                           rf.parse(db, QueryParams(raw)), requests_).all())

    assert names("not_decision=approved") == ["Beta", "Gamma"]
    assert names("decision=approved&decision=denied") == ["Alpha", "Beta"]
    assert names("decision_date_within=5") == ["Alpha"]
    assert names("decision_date_before=" + requests_.isoformat()) == ["Beta"]
    assert names("application_name_contains=MM") == ["Gamma"]
    assert names("requester_email_contains=beta%40") == ["Beta"]
    first = next(iter(constants.APPLICATION_TYPES))
    assert names(f"not_application_type={first}") == ["Alpha", "Beta", "Gamma"]   # no type is not that type
    with pytest.raises(rf.FilterError, match="^Unknown decision: nope$"):
        rf.parse(db, QueryParams("decision=nope"), strict=True)
