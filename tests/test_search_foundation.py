"""Search that finds everything (2.37.0, FINAL): matching, order, limits and cost (docs/SEARCH-SPEC.md, calls 13 to 17)."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.models import Location, SoftwareRequest, Supplier, Team, User
from app.register.services import search
from app.register.services.search_scope import SearchScope, scope_for

VIEWER = SearchScope("register", 1, "viewer", every_company=True)


def _viewer(db):
    user = User(email="finder@x.test", display_name="Finder", role="viewer", is_active=True)
    db.add(user)
    db.commit()
    return user


def _names(results, kind="asset"):
    return [h.label for g in results.groups if g.kind == kind for h in g.hits]


# ------------------------------------------------------------------ the query
@pytest.mark.parametrize("raw,expected", [
    ("  Dell   laptop ", ("Dell laptop", ["dell", "laptop"])),
    ("a", ("a", [])),
    ("", ("", [])),
    ('"quoted" back\\slash', ("quoted back slash", ["quoted", "back", "slash"])),
    ("nul\x00here", ("nul here", ["nul", "here"])),
    ("one two three four five six seven eight nine ten", (None, ["one", "two", "three", "four", "five", "six",
                                                                 "seven", "eight"])),
])
def test_words(raw, expected):
    text_, wds = search.words(raw)
    if expected[0] is not None:
        assert text_ == expected[0]
    assert wds == expected[1]


def test_queries_are_cut_at_the_limit():
    text_, _ = search.words("x" * 500)
    assert len(text_) == search.MAX_QUERY == 100


def test_too_short_finds_nothing_and_costs_nothing(db, make_asset, monkeypatch):
    make_asset(name="A")
    monkeypatch.setattr(db, "execute", lambda *a, **k: (_ for _ in ()).throw(AssertionError("queried")))
    assert search.run(db, VIEWER, " a ").groups == []


# ------------------------------------------------------------------ matching
def test_every_word_must_match_and_partial_words_count(db, make_asset):
    make_asset(name="Dell Latitude 5440", manufacturer="Dell")
    make_asset(name="Dell OptiPlex 7010", manufacturer="Dell")
    make_asset(name="Lenovo ThinkPad", manufacturer="Lenovo")
    assert sorted(_names(search.run(db, VIEWER, "dell"))) == ["Dell Latitude 5440", "Dell OptiPlex 7010"]
    assert _names(search.run(db, VIEWER, "dell lati")) == ["Dell Latitude 5440"]
    assert _names(search.run(db, VIEWER, "dell thinkpad")) == []
    assert _names(search.run(db, VIEWER, "PLEX")) == ["Dell OptiPlex 7010"]


@pytest.mark.parametrize("typo,name", [("lenvo", "Lenovo ThinkPad"), ("thinkpda", "Lenovo ThinkPad"),
                                       ("laptpo", "Dell laptop"), ("microsft", "Microsoft Surface")])
def test_spelling_mistakes_in_longer_words_are_found(db, make_asset, typo, name):
    for n in ("Lenovo ThinkPad", "Dell laptop", "Microsoft Surface", "Cisco switch"):
        make_asset(name=n)
    assert _names(search.run(db, VIEWER, typo)) == [name]


def test_short_words_match_only_as_typed(db, make_asset):
    make_asset(name="Cat printer")
    assert _names(search.run(db, VIEWER, "cat")) == ["Cat printer"]
    assert _names(search.run(db, VIEWER, "cta")) == []  # three letters: no guessing


def test_unrelated_words_are_not_found(db, make_asset):
    make_asset(name="Dell laptop")
    assert search.run(db, VIEWER, "cisco").groups == []


def test_percent_and_underscore_are_literal(db, make_asset):
    make_asset(name="Disk 50% full")
    make_asset(name="Disk 500 full")
    make_asset(name="q_z host")
    make_asset(name="qaz host")
    assert _names(search.run(db, VIEWER, "50%")) == ["Disk 50% full"]
    assert _names(search.run(db, VIEWER, "q_z")) == ["q_z host"]  # three letters: matched as typed only


def test_every_field_is_searched_custom_and_detail_fields_included(db, make_asset):
    from app.models import CustomField
    db.add(CustomField(key="room", label="Room", type="text", is_active=True, rank=1, required=False, categories=[]))
    db.commit()
    cases = {"serial_number": "SNQX4471", "hostname": "pc-quill", "notes": "behind the radiator",
             "tags": ["finance-floor"], "ip_addresses": ["10.9.8.77"], "description": "spare for reception",
             "attributes": {"details": {"cpu": "xeonite"}, "custom": {"room": "atrium7"}}}
    for column, value in cases.items():
        make_asset(name=f"Asset with {column}", **{column: value})
    for needle, column in (("snqx", "serial_number"), ("quill", "hostname"), ("radiator", "notes"),
                           ("finance-floor", "tags"), ("10.9.8.77", "ip_addresses"), ("reception", "description"),
                           ("xeonite", "attributes"), ("atrium7", "attributes")):
        assert f"Asset with {column}" in _names(search.run(db, VIEWER, needle)), needle


def test_each_kind_is_found_by_its_fields(db, make_contract):
    db.add_all([Team(name="Service desk", name_key="service desk", source="manual"),
                Supplier(name="Northwind", country="Norway"),
                Location(name="Leeds", kind="Office", address="12 Wellington Street"),
                SoftwareRequest(application_name="Figma", fs_ticket="SR-4410", decision="approved"),
                User(email="maria.lopez@x.test", display_name="Maria Lopez", role="viewer", department="Finance")])
    db.commit()
    make_contract(name="Adobe agreement", reference="PO-7781", notes="three year term")
    for needle, kind, label in (("service", "team", "Service desk"), ("norway", "supplier", "Northwind"),
                                ("wellington", "location", "Leeds"), ("sr-4410", "request", "Figma"),
                                ("finance", "person", "Maria Lopez"), ("po-7781", "contract", "Adobe agreement"),
                                ("lopez", "person", "Maria Lopez")):
        assert _names(search.run(db, VIEWER, needle), kind) == [label], needle


def test_results_carry_label_detail_and_link(db, make_asset, make_contract):
    asset = make_asset(name="Dell laptop", hostname="LT-0042")
    db.add(User(email="maria@x.test", display_name="Maria", role="viewer"))
    db.add(Supplier(name="Acme & Co", country="Spain"))
    db.commit()
    hit = search.run(db, VIEWER, "dell").groups[0].hits[0]
    assert (hit.label, hit.detail, hit.href) == ("Dell laptop", f"{asset.asset_tag}, LT-0042", f"/assets/{asset.id}")
    person = search.run(db, VIEWER, "maria").groups[0].hits[0]
    maria = db.query(User).filter(User.email == "maria@x.test").one()
    assert person.href == f"/people/{maria.id}" and person.detail == "maria@x.test"  # 2.41.0, #251
    supplier = search.run(db, VIEWER, "acme").groups[0].hits[0]
    acme = db.query(Supplier).filter(Supplier.name == "Acme & Co").one()
    assert supplier.href == f"/suppliers/{acme.id}" and supplier.detail == "Spain"


# ------------------------------------------------------------------ order and limits
def test_exact_words_rank_above_close_spellings_then_label(db, make_asset):
    make_asset(name="Lenova dock")  # found only as a close spelling of "lenovo"
    make_asset(name="Lenovo dock")
    make_asset(name="Another Lenovo dock")
    assert _names(search.run(db, VIEWER, "lenovo dock")) == ["Another Lenovo dock", "Lenovo dock", "Lenova dock"]


def test_words_found_as_typed_rank_above_a_closer_looking_spelling(db, make_asset):
    """Both words as typed, far apart (similarity 0.64), comes before a close spelling of one (0.79)."""
    make_asset(name="Dell Optiplx")
    make_asset(name="Dell compact desktop tower", notes="optiplex chassis")
    assert _names(search.run(db, VIEWER, "dell optiplex")) == ["Dell compact desktop tower", "Dell Optiplx"]


def test_groups_come_in_kind_order_and_only_when_found(db, make_asset, make_contract):
    make_asset(name="Orion server")
    make_contract(name="Orion support")
    db.add(Location(name="Orion house"))
    db.commit()
    assert [g.kind for g in search.run(db, VIEWER, "orion").groups] == ["asset", "contract", "location"]


def test_limit_more_and_paging(db, make_asset):
    for i in range(12):
        make_asset(name=f"Monitor {i:02d}")
    first = search.run(db, VIEWER, "monitor", limit=5)
    assert len(first.groups[0].hits) == 5 and first.groups[0].more
    last = search.run(db, VIEWER, "monitor", kinds=("asset",), limit=5, offset=10)
    assert [h.label for h in last.groups[0].hits] == ["Monitor 10", "Monitor 11"] and not last.groups[0].more


def _statements(db, q):
    statements = []

    def listener(conn, cursor, statement, *rest):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        search.run(db, VIEWER, q)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return statements


def test_one_statement_per_kind_whatever_the_number_of_matches(app, db, make_asset):
    make_asset(name="Matching thing")
    search.run(db, VIEWER, "matching thing")  # the switched-on custom fields are cached on the session after this
    one = _statements(db, "matching thing")
    for _ in range(24):
        make_asset(name="Matching thing")
    many = _statements(db, "matching thing")
    assert len(one) == len(many) <= len(VIEWER.kinds()) + 2
    kind_queries = [s for s in many if "FROM" in s]
    assert len(kind_queries) == len(VIEWER.kinds())  # a Viewer's kinds: every kind but licences (2.38.0)
    assert all(re.search(r"\bLIMIT %\(\w+\)s", s) for s in kind_queries), kind_queries  # never LIMIT ALL


def test_the_queries_use_the_trigram_indexes(db, make_asset):
    make_asset(name="Indexed laptop")
    from sqlalchemy.dialects import postgresql
    db.execute(text("SET LOCAL enable_seqscan = off"))
    for kind, table in search.TABLES.items():
        clause = text(f"SELECT id FROM {table} WHERE {search.INDEXED_TEXT[kind]} ILIKE '%lapt%' "
                      f"OR 'laptpo' <% {search.INDEXED_TEXT[kind]}")
        plan = "\n".join(r[0] for r in db.execute(text("EXPLAIN " + str(clause))).all())
        assert f"ix_search_{table}" in plan, (kind, plan)


# ------------------------------------------------------------------ routes
def test_palette_json_shape(app, db, make_asset):
    make_asset(name="Quasar laptop")
    viewer = _viewer(db)
    client = TestClient(app, follow_redirects=False)
    client.post(f"/test/sign-in/{viewer.id}")
    response = client.get("/search/all?q=quasar")
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["query"] == "quasar" and data["page"] == "/search?q=quasar"
    assert data["groups"][0]["kind"] == "asset" and data["groups"][0]["all"] == "/search?q=quasar&type=asset"
    assert set(data["groups"][0]["results"][0]) == {"label", "detail", "href"}
    assert client.get("/search/all?q=").json() == {"query": "", "groups": [], "page": ""}
    assert client.post("/search/all?q=x").status_code == 405


def test_results_page_lists_one_kind_with_pages(app, db, make_asset):
    for i in range(search.PAGE_SIZE + 3):
        make_asset(name=f"Pulsar {i:03d}")
    viewer = _viewer(db)
    client = TestClient(app, follow_redirects=False)
    client.post(f"/test/sign-in/{viewer.id}")
    page = client.get("/search?q=pulsar")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert page.text.count("Pulsar ") == search.PAGE_GROUP_LIMIT
    second = client.get("/search?q=pulsar&type=asset&page=2")
    assert second.text.count("Pulsar ") == 3
    assert client.get("/search?q=pulsar&type=nonsense&page=x").status_code == 400
