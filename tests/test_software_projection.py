"""The aggregated software projections used by lists, counts, search and the supplier directory must answer
exactly as reading every installation does. The fixture is varied on purpose: several publishers, an alias and a
merged product, decisions, merged assets, inactive stages, tag limits, two companies, closed and vanished
observations, cloud rows and a partial import."""

from dataclasses import asdict, replace

from starlette.datastructures import QueryParams

from app.connectors.services import software_catalogue as cat
from app.models import (
    AccessLimit, Asset, AssetTag, Company, SoftwareDecision, SoftwareObservation, SourceRecord, Tag, User,
)
from app.platform.services import access
from app.register.services import (
    asset_merge, saas_catalogue, software_query, software_views, supplier_policy as policy,
)
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.test_saas_database import decide, seed_saas  # noqa: F401
from tests.test_side_panels_pages import _client, _user  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401


STAMP = "2026-01-01T00:00:00Z"


def item(source, title, publisher="Microsoft", version="1", device="pc", **fields):
    return replace(product(source, device, publisher, version, **fields), name=title)


def build(db, make_asset):
    """Two companies of installed software beside one company's cloud services."""
    saas = seed_saas(db, make_asset)
    decide(db, saas, "internal", "approved")
    defender = _connection(db, "defender", name="Defender")
    snow = _connection(db, "snow", name="Snow")
    second = _company(db, "Second")
    other = _connection(db, "defender", company=second, name="Second defender")
    scope = grant(defender)

    def send(connection, device, serial, rows, complete=True):
        feed(db, connection, [item(connection.kind, *r[:3], device=device) for r in rows],
             device=device, serial=serial, complete=complete)

    send(defender, "pc1", "A1", [("Word", "Microsoft", "1"), ("Writer", "Acme", "1"), ("Loose tool", "", "1"),
                                 ("Update for Word", "Microsoft", "3"), ("Editor", "ACME Corp", "1"),
                                 ("Old Tool", "Acme", "1")])
    send(defender, "pc2", "A2", [("Word", "Microsoft", "2"), ("Writer", "Acme", None), ("Editor", "Acme", "2")])
    send(defender, "pc3", "A3", [("Word", "Microsoft", "1"), ("Gone", "Acme", "1"), ("Office", "Contoso", "9")])
    send(snow, "s1", "A1", [("Word", "Microsoft", "1"), ("Writer Pro", "Acme", "2")])
    send(snow, "s4", "A4", [("Word", "Microsoft", "4"), (".NET Runtime", "Microsoft", "8")])
    send(other, "o1", "B1", [("Word", "Microsoft", "1"), ("Secret", "Hidden Co", "1")])
    keys = {p.title: p.key for p in software_query.products(db, scope)}
    cat.decide(db, scope, keys["Word"], "approved", actor="Reviewer")
    cat.decide(db, scope, keys["Writer"], "denied", actor="Reviewer")
    cat.decide(db, scope, keys["Gone"], "approved", actor="Reviewer")
    cat.change(db, scope, "publisher", "acme corp", "acme", actor="Reviewer", apply=True)
    # One title under two publishers, merged to one product.
    cat.change(db, scope, "product", keys["Office"], keys["Word"], actor="Reviewer", apply=True)
    for title, outcome in (("Old Tool", "denied"), ("Gone", "approved")):  # Gone is uninstalled below.
        acme = next(p for p in policy.directory(db, scope).values() if p.name.casefold() == "acme")
        policy.decide(db, scope, acme.key, "internal", "installed", actor="Reviewer", reason="Checked",
                      version=acme.version, mode="product", outcome=outcome,
                      products=[next(p.key for p in acme.products if p.title == title)], apply=True)
    # A device's later complete list closes what is no longer there, a partial one closes nothing.
    send(defender, "pc3", "A3", [("Word", "Microsoft", "1"), ("Office", "Contoso", "9")])
    send(snow, "s4", "A4", [("Word", "Microsoft", "5")], complete=False)
    assert db.query(SoftwareObservation).filter(SoftwareObservation.closed_at.is_not(None)).count()

    assets = {external: db.get(Asset, ident) for external, ident in db.query(
        SourceRecord.external_id, SourceRecord.asset_id).filter(SourceRecord.integration_id.in_(
            [defender.id, snow.id, other.id]))}
    admin = _user(db, "admin")
    if assets["s1"].id != assets["pc1"].id:
        asset_merge.merge(db, assets["s1"], assets["pc1"], admin)
    person, owner = _user(db, "viewer"), _user(db, "viewer")
    assets["pc1"].assigned_user_id = person.id
    assets["pc3"].owner_id = owner.id
    assets["pc2"].assigned_user_id = owner.id
    assets["pc2"].lifecycle_stage = "retired"
    tag = Tag(name="Desk", name_key="desk")
    limited = _user(db, "viewer")
    db.add(tag)
    db.flush()
    db.add_all([AccessLimit(user_id=limited.id, tag_id=tag.id), AssetTag(asset_id=assets["pc1"].id, tag_id=tag.id),
                AssetTag(asset_id=assets["pc3"].id, tag_id=tag.id)])
    db.query(SoftwareDecision).filter_by(company_id=scope.company, product=keys["Writer"]).update(
        {"needs_review": False})
    db.commit()
    return dict(scope=scope, second=db.get(Company, second.id), saas=saas, limited=limited,
                tagged={assets["pc1"].id, assets["pc3"].id}, tag=tag, keys=keys)


FILTERS = ({}, {"tab": "approved"}, {"tab": "discovered"}, {"delivery": "installed"}, {"decision": "exceptions"},
           {"decision": "approved"}, {"freshness": "stale"}, {"freshness": "current"}, {"freshness": "partial"}, {"freshness": "failed"},
           {"kind": "application"}, {"unknown_version": "1"}, {"version": "1"}, {"version": "9"},
           {"source": "snow"}, {"new": "1"}, {"q": "word"}, {"publisher": "multiple"}, {"delivery": "saas"},
           {"evidence_kind": "installation"}, {"tab": "approved", "version": "2"}, {"from_report": "1"},
           {"context": "customer"})


def described(items, omitted):
    result = []
    for p in items:
        row = software_views.summary(p, {"company_id": "1", "context": "internal", "comparison_at": STAMP})
        result.append((row, p.profile, p.supplier_id, p.explanation, p.requests, sorted(p.devices),
                       p.observations, p.people, sorted({r.state for r in p.rows})))
    return result, omitted


def scopes(db, f):
    limited = replace(f["scope"], unrestricted=False, tags=frozenset({f["tag"].id}), review=False, reconcile=False)
    return f["scope"], limited, replace(f["scope"], company=f["second"].id)


def test_lists_and_counts_match_reading_every_installation(db, make_asset):
    f = build(db, make_asset)
    memo = {}
    seen = []
    for scope in scopes(db, f):
        memo.clear()
        for params in FILTERS:
            full = saas_catalogue.products(db, scope, params)
            quick = saas_catalogue.products(db, scope, params, compact=True, memo=memo)
            assert [p.key for p in quick] == [p.key for p in full], params
            expected = described(*software_query.filtered(full, params, report=params.get("from_report") == "1"))
            actual = described(*software_query.filtered(quick, params, report=params.get("from_report") == "1"))
            assert actual == expected, params
            seen.extend(row for row, *_ in actual[0])
    # The fixture really holds the cases this test is named for.
    by_title = {row["title"]: row for row in seen}
    assert any(row["publisher"] == "Multiple publishers" for row in seen) and "Secret" in by_title
    assert "Gone" in by_title and by_title["Gone"]["observations"] == 0
    assert {state for row in seen for state in row["freshness"]} >= {"current", "failed"}  # the partial import


def test_installed_limit_applies_to_the_aggregated_read(db, make_asset):
    f = build(db, make_asset)
    user = db.query(User).filter_by(id=f["limited"].id).one()
    access.install(db, user)
    scope = software_query.reader(db, user, {})
    items = software_query.products(db, scope, compact=True)
    assert items and all(p.devices <= f["tagged"] for p in items)
    assert described(items, 0) == described(software_query.products(db, scope), 0)
    assert "Secret" not in {p.title for p in items}
    names = software_query.names(db, scope)
    assert [(p.key, p.title, p.publisher) for p in names] == [(p.key, p.title, p.publisher) for p in items]


def test_names_match_the_full_products(db, make_asset):
    f = build(db, make_asset)
    for scope in scopes(db, f):
        assert ([(p.key, p.title, p.publisher) for p in software_query.names(db, scope)]
                == [(p.key, p.title, p.publisher) for p in software_query.products(db, scope)])


def test_supplier_directory_matches_reading_every_installation(db, make_asset):
    f = build(db, make_asset)
    for scope in scopes(db, f):
        for context in ("internal", "customer"):
            for unseen in (False, True):
                one_by_one = policy.directory(db, scope, context, include_unseen=unseen, collect=[])
                together = policy.directory(db, scope, context, include_unseen=unseen)
                assert {k: asdict(replace(p, standing=None)) for k, p in together.items()} == \
                    {k: asdict(replace(p, standing=None)) for k, p in one_by_one.items()}


def test_filtered_views_still_show_each_installation(app, db, make_asset):
    f = build(db, make_asset)
    client = _client(app, _user(db, "admin"))
    ident = min(f["tagged"])
    one = client.get(f"/api/v1/software?asset_id={ident}&limit=100").json()["items"]
    assert one and all(row["devices"] <= 1 for row in one)
    page = client.get(f"/software?asset_id={ident}")
    assert page.status_code == 200 and "Word" in page.text
    palette = client.get("/search/all?q=word").json()
    software = next(g for g in palette["groups"] if g["kind"] == "software")
    assert [r["label"] for r in software["results"]] == ["Update for Word", "Word"]
    assert QueryParams(software["results"][1]["href"].split("?")[1])["company_id"] == str(f["scope"].company)


def test_software_pages_read_the_evidence_once(app, db, make_asset):
    build(db, make_asset)
    client = _client(app, _user(db, "admin"))
    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    from sqlalchemy import event
    event.listen(app.state.engine, "before_cursor_execute", record)
    try:
        for url, reads in (("/software", 1), ("/search/all?q=word", 1), ("/suppliers", 1)):
            statements.clear()
            assert client.get(url).status_code == 200
            found = [s for s in statements if s.lstrip().startswith("SELECT software_observations.")]
            assert len(found) == reads and all("GROUP BY" in s for s in found), url
    finally:
        event.remove(app.state.engine, "before_cursor_execute", record)


def test_one_product_reads_as_the_whole_catalogue_does(db, make_asset):
    f = build(db, make_asset)
    hidden_somewhere = False
    for scope in scopes(db, f):
        for params in FILTERS:
            everything = saas_catalogue.products(db, scope, params, people=True)
            for key in {*(p.key for p in everything), *f["keys"].values(), "0" * 64}:
                expected = [p for p in everything if p.key == key]
                one = saas_catalogue.products(db, scope, params, people=True, only=key)
                # Activity for other products is never read, so SaaS delivery alone returns the whole list.
                if params.get("delivery") == "saas":
                    one = [p for p in one if p.key == key]
                assert one == expected, (params, key)
                hidden_somewhere |= not expected
    assert hidden_somewhere


def test_a_product_page_reads_installations_for_that_product_alone(app, db, make_asset):
    f = build(db, make_asset)
    client = _client(app, _user(db, "admin"))
    key = f["keys"][".NET Runtime"]
    loaded = []

    def record(conn, cursor, statement, parameters, context, many):
        if statement.startswith("SELECT software_observations.") and "GROUP BY" not in statement:
            loaded.append(statement)

    from sqlalchemy import event
    event.listen(app.state.engine, "before_cursor_execute", record)
    try:
        assert client.get(f"/software/{key}").status_code == 200
    finally:
        event.remove(app.state.engine, "before_cursor_execute", record)
    assert loaded and all("software_observations.title IN" in statement for statement in loaded), [s.partition("WHERE")[2] for s in loaded]
    assert client.get("/software/" + "0" * 64).status_code == 404
