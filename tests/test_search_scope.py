"""The search access scope (2.37.0, FINAL): who finds what (docs/SEARCH-SPEC.md, design calls 6 to 12).

These tests pin the scope so access limited by tag (#82) cannot miss search: every result type goes through
SearchScope.restrict and SearchScope.fields, every asset query through SearchScope.asset_clause, and a kind the scope
does not know is refused. Staff and Viewers never find a record they could not open, and a support session finds
nothing."""
from __future__ import annotations

import inspect
import time
from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring
from sqlalchemy import false

from app.models import (AppSetting, Asset, AssetCheckout, Contract, CustomField, LicenceProduct, Location,
                        SoftwareRequest, Supplier, SupportOperator, Team, TeamMember, User)
from app.collaboration.services import checkouts, confirmations
from app.platform.services import portal, support_access, totp
from app.register.services import search, search_scope, teams
from app.register.services.search_scope import NOTHING, SearchScope, UnknownKind, scope_for
from tests.html_query import one

WORD = "zephyrine"  # in a field of one record of every kind
SUPPORT_PASSWORD = "support password 1234"  # a throwaway test account's  # pragma: allowlist secret
TENANT = "11111111-2222-3333-4444-555555555555"
OTHER_TENANT = "99999999-8888-7777-6666-555555555555"
# Licence products (2.38.0) are for Editors and Admins; a Viewer's search has every other kind.
VIEWER_KINDS = tuple(kind for kind in search_scope.KINDS if kind != "licence")


def _user(db, role, email, active=True):
    user = User(email=email, display_name=f"{role.title()} {WORD} person", role=role, is_active=active)
    db.add(user)
    db.commit()
    return user


def _client(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    assert client.post(f"/test/sign-in/{user.id}").status_code == 200
    return client


def _every_kind(db, make_asset, make_contract):
    """One record of each kind whose visible fields hold WORD."""
    asset = make_asset(name=f"Laptop {WORD}")
    team = Team(name=f"Team {WORD}", name_key=f"team {WORD}", source="manual")
    supplier = Supplier(name=f"Supplier {WORD}", country="United Kingdom")
    location = Location(name=f"Office {WORD}", kind="Office")
    request = SoftwareRequest(application_name=f"App {WORD}", decision="approved")
    db.add_all([team, supplier, location, request])
    db.commit()
    contract = make_contract(name=f"Contract {WORD}")
    db.add(AppSetting(key=teams.DIRECTORY_KEY, value={"tenant_id": TENANT, "client_id": TENANT}))
    licence = LicenceProduct(tenant_id=TENANT, sku_id="05e9a617-0261-4cee-bb44-138d3ef5d965",
                             sku_part_number="SPE_E3", product_name=f"Microsoft 365 {WORD}")
    db.add(licence)
    db.commit()
    return {"asset": asset, "team": team, "supplier": supplier, "location": location, "request": request,
            "contract": contract, "licence": licence}


def _kinds_found(results) -> set[str]:
    return {g.kind for g in results.groups}


# ------------------------------------------------------------------ levels
def test_scope_for_each_kind_of_caller(db):
    staff, viewer = _user(db, "staff", "s@x.test"), _user(db, "viewer", "v@x.test")
    editor, admin = _user(db, "editor", "e@x.test"), _user(db, "admin", "a@x.test")
    gone = _user(db, "admin", "gone@x.test", active=False)
    assert scope_for(None) is NOTHING and scope_for(gone) is NOTHING
    assert scope_for(staff) == SearchScope("own", staff.id, "staff", company_id=staff.company_id)
    for user in (viewer, editor, admin):
        assert scope_for(user).level == "register" and scope_for(user).user_id == user.id
    op = SupportOperator(id=1, email="pat@support.test", display_name="Pat", password_hash="x", mfa_secret="x",
                         mfa_counter=0, failed_logins=0, is_active=True)
    assert scope_for(op) is NOTHING  # a support account is never a register user
    odd = User(id=99, email="odd@x.test", display_name="Odd", role="owner", is_active=True)
    assert scope_for(odd) is NOTHING  # a role the scope does not know finds nothing
    # The same in a session (the detached case above returns NOTHING for another reason): the database refuses an
    # unknown role, so set it in memory only and roll it back.
    with db.no_autoflush:
        viewer.role = "owner"
        assert scope_for(viewer) is NOTHING
    db.rollback()


def test_kinds_per_level_and_unknown_kinds_are_refused():
    register, own = SearchScope("register", 1, "viewer"), SearchScope("own", 2, "staff")
    assert register.kinds() == VIEWER_KINDS and search_scope.KINDS == search.KINDS
    for role in ("editor", "admin"):
        assert SearchScope("register", 1, role).kinds() == search_scope.KINDS
    assert own.kinds() == ("asset",) and NOTHING.kinds() == ()
    for scope in (register, own, NOTHING):
        for call in (scope.allows, scope.fields):
            with pytest.raises(UnknownKind):
                call("licences")
        with pytest.raises(UnknownKind):
            scope.restrict("licences", None)
    assert NOTHING.fields("asset") == () and own.fields("person") == ()
    assert register.fields("licence") == () and own.fields("licence") == ()


def test_the_service_searches_exactly_the_kinds_the_scope_knows():
    assert set(search.MODELS) == set(search_scope.KINDS) == set(search.KIND_LABELS) == set(search.INDEXED_TEXT)


def test_restrict_refuses_rows_of_kinds_a_level_may_not_search(db, make_asset):
    """Belt and braces: even a caller that skips allows() gets no rows of a refused kind."""
    make_asset(name="Anything")
    staff = _user(db, "staff", "s@x.test")
    own = scope_for(staff)
    assert own.restrict("person", db.query(User.id)).all() == []
    assert NOTHING.restrict("asset", db.query(Asset.id)).all() == []
    assert db.query(Asset.id).filter(NOTHING.asset_clause()).all() == []
    assert db.query(Asset.id).filter(SearchScope("own", None, "staff").asset_clause()).all() == []


def test_the_service_reads_tables_only_through_the_scope():
    """One db.query in the service, and it goes straight into scope.restrict."""
    source = inspect.getsource(search)
    assert source.count("db.query(") == 1
    assert "scope.restrict(kind, db.query(model.id, label, *details))" in source
    assert "visible = _visible(kind, scope.fields(kind), custom_keys)" in source


# ------------------------------------------------------------------ pinned for #82
class _Refuse(SearchScope):
    def restrict(self, kind, query):
        super().restrict(kind, query)
        return query.filter(false())


class _NoAssets(SearchScope):
    def asset_clause(self):
        return false()


def test_a_scope_that_refuses_everything_finds_nothing_of_any_kind(db, make_asset, make_contract):
    _every_kind(db, make_asset, make_contract)
    viewer = _user(db, "viewer", "v@x.test")
    editor = _user(db, "editor", "e@x.test")
    assert _kinds_found(search.run(db, scope_for(viewer), WORD)) == set(VIEWER_KINDS)
    assert _kinds_found(search.run(db, scope_for(editor), WORD)) == set(search_scope.KINDS)
    assert search.run(db, _Refuse("register", viewer.id, "viewer", every_company=True), WORD).groups == []
    assert search.run(db, _Refuse("register", editor.id, "editor", every_company=True), WORD).groups == []


def test_every_asset_query_passes_through_asset_clause(db, app, make_asset, make_contract):
    _every_kind(db, make_asset, make_contract)
    viewer = _user(db, "viewer", "v@x.test")
    found = _kinds_found(search.run(db, _NoAssets("register", viewer.id, "viewer", every_company=True), WORD))
    assert found == set(VIEWER_KINDS) - {"asset"}


def test_every_kind_is_restricted_each_search(db, make_asset, make_contract, monkeypatch):
    _every_kind(db, make_asset, make_contract)
    viewer = _user(db, "viewer", "v@x.test")
    called = []
    real = SearchScope.restrict
    monkeypatch.setattr(SearchScope, "restrict", lambda self, kind, q: called.append(kind) or real(self, kind, q))
    search.run(db, scope_for(viewer), WORD)
    assert called == list(VIEWER_KINDS)
    called.clear()
    search.run(db, scope_for(_user(db, "admin", "a@x.test")), WORD)
    assert called == list(search_scope.KINDS)


def test_every_search_route_keeps_to_the_asset_rule(app, db, make_asset, make_contract, monkeypatch):
    """When #82 narrows asset_clause, all three routes follow it."""
    _every_kind(db, make_asset, make_contract)
    client = _client(app, _user(db, "viewer", "v@x.test"))
    assert client.get(f"/search/assets?q={WORD}").json()["results"]
    monkeypatch.setattr(SearchScope, "asset_clause", lambda self: false())
    assert client.get(f"/search/assets?q={WORD}").json()["results"] == []
    assert "asset" not in [g["kind"] for g in client.get(f"/search/all?q={WORD}").json()["groups"]]
    assert f"Laptop {WORD}" not in client.get(f"/search?q={WORD}").text


# ------------------------------------------------------------------ Viewer and above
def test_viewers_find_one_record_of_every_kind_with_links_they_can_open(app, db, make_asset, make_contract):
    made = _every_kind(db, make_asset, make_contract)
    viewer = _user(db, "viewer", "v@x.test")
    client = _client(app, viewer)
    data = client.get(f"/search/all?q={WORD}").json()
    assert [g["kind"] for g in data["groups"]] == list(VIEWER_KINDS)
    for group in data["groups"]:
        for hit in group["results"]:
            assert client.get(hit["href"]).status_code == 200, hit["href"]
    assert data["groups"][0]["results"][0]["href"] == f"/assets/{made['asset'].id}"
    assert client.get(f"/licences/{made['licence'].id}").status_code == 403  # and search never offers it


def test_editors_find_licences_they_can_open_and_viewers_never_do(app, db, make_asset, make_contract):
    made = _every_kind(db, make_asset, make_contract)
    other = LicenceProduct(tenant_id=OTHER_TENANT, sku_id="05e9a617-0261-4cee-bb44-138d3ef5d965",
                           sku_part_number="SPE_E3", product_name=f"Old tenant {WORD}")
    db.add(other)
    db.commit()
    editor, viewer = _user(db, "editor", "e@x.test"), _user(db, "viewer", "v@x.test")
    client = _client(app, editor)
    data = client.get(f"/search/all?q={WORD}").json()
    assert [g["kind"] for g in data["groups"]] == list(search_scope.KINDS)
    hits = [h for g in data["groups"] if g["kind"] == "licence" for h in g["results"]]
    assert [h["href"] for h in hits] == [f"/licences/{made['licence'].id}"]  # not the old tenant's product
    assert client.get(hits[0]["href"]).status_code == 200
    for word in (WORD, "spe_e3", "microsoft 365"):
        assert "licence" not in _kinds_found(search.run(db, scope_for(viewer), word)), word
    viewer_client = _client(app, viewer)
    assert "Microsoft 365 licences" not in viewer_client.get(f"/search?q={WORD}").text
    assert "licence" not in [g["kind"] for g in viewer_client.get(f"/search/all?q={WORD}").json()["groups"]]


def test_a_viewer_never_matches_supplier_fields_only_editors_can_see(db):
    supplier = Supplier(name="Acme Hosting", country="France", notes="escrow quokka clause",
                        contact_email="sales@acme.test")
    db.add(supplier)
    db.commit()
    viewer, editor = _user(db, "viewer", "v@x.test"), _user(db, "editor", "e@x.test")
    for word in ("quokka", "sales@acme"):
        assert search.run(db, scope_for(viewer), word).groups == [], word
        assert [h.id for h in search.run(db, scope_for(editor), word).groups[0].hits] == [supplier.id], word
    assert search.run(db, scope_for(viewer), "france").groups[0].hits[0].id == supplier.id


def test_switched_off_custom_fields_are_not_searched(db, make_asset):
    on = CustomField(key="room", label="Room", type="text", is_active=True, rank=10, required=False, categories=[])
    off = CustomField(key="old", label="Old", type="text", is_active=False, rank=20, required=False, categories=[])
    db.add_all([on, off])
    db.commit()
    asset = make_asset(name="Plain", attributes={"custom": {"room": "marmalade", "old": "liquorice"}})
    viewer = _user(db, "viewer", "v@x.test")
    assert search.run(db, scope_for(viewer), "marmalade").groups[0].hits[0].id == asset.id
    assert search.run(db, scope_for(viewer), "liquorice").groups == []


def test_connector_bookkeeping_in_attributes_is_not_searched(db, make_asset):
    make_asset(name="Plain", attributes={"field_sources": {"hostname": "defender"}, "details": {"cpu": "xeonic"}})
    viewer = _user(db, "viewer", "v@x.test")
    assert search.run(db, scope_for(viewer), "defender").groups == []
    assert search.run(db, scope_for(viewer), "xeonic").groups[0].kind == "asset"


# ------------------------------------------------------------------ Staff
def test_staff_find_exactly_the_items_on_their_my_items_page(app, db, make_asset):
    staff, other = _user(db, "staff", "s@x.test"), _user(db, "viewer", "o@x.test")
    team = Team(name="Field crew", name_key="field crew", source="manual")
    other_team = Team(name="Other team", name_key="other team", source="manual")
    db.add_all([team, other_team])
    db.commit()
    db.add_all([TeamMember(team_id=team.id, user_id=staff.id, source="manual"),
                TeamMember(team_id=other_team.id, user_id=other.id, source="manual")])
    db.commit()
    mine = [make_asset(name=f"{WORD} assigned", assigned_user_id=staff.id),
            make_asset(name=f"{WORD} custodian", custodian_id=staff.id),
            make_asset(name=f"{WORD} owned", owner_id=staff.id),
            make_asset(name=f"{WORD} team", owner_group=" Field Crew ")]
    lent = make_asset(name=f"{WORD} lent")
    returned = make_asset(name=f"{WORD} returned")
    db.add_all([AssetCheckout(asset_id=lent.id, user_id=staff.id, checked_out_at=datetime(2026, 11, 1),
                              checked_out_by="a@x.test", recipient_email=staff.email, recipient_name="S"),
                AssetCheckout(asset_id=returned.id, user_id=staff.id, checked_out_at=datetime(2026, 10, 1),
                              checked_out_by="a@x.test", recipient_email=staff.email, recipient_name="S",
                              returned_at=datetime(2026, 10, 5), returned_by="a@x.test")])
    db.commit()
    make_asset(name=f"{WORD} retired", assigned_user_id=staff.id, lifecycle_stage="retired")
    make_asset(name=f"{WORD} someone else's", assigned_user_id=other.id, owner_group="Other team")
    make_asset(name=f"{WORD} owned by someone else", owner_id=other.id)
    lent_to_other = make_asset(name=f"{WORD} lent to someone else")
    db.add(AssetCheckout(asset_id=lent_to_other.id, user_id=other.id, checked_out_at=datetime(2026, 11, 2),
                         checked_out_by="a@x.test", recipient_email=other.email, recipient_name="O"))
    db.commit()
    found = search.run(db, scope_for(staff), WORD, limit=50)
    assert _kinds_found(found) == {"asset"}
    ids = {h.id for h in found.groups[0].hits}
    assert ids == {a.id for a in mine} | {lent.id}
    # The same set My items lists.
    listed = ({r.asset.id for r in confirmations.my_assets(db, staff)} | {i.asset.id for i in portal.items_in_name(db, staff)}
              | {c.asset_id for c in checkouts.held_by(db, staff)})
    assert ids == listed


def test_staff_never_find_other_kinds_or_fields_outside_their_summary(app, db, make_asset, make_contract):
    _every_kind(db, make_asset, make_contract)
    staff = _user(db, "staff", "s@x.test")
    make_asset(name="Desk phone", assigned_user_id=staff.id, notes="ocelot", hostname="ocelot-host",
               serial_number="SN-PANGOLIN")
    assert search.run(db, scope_for(staff), WORD).groups == []  # every kind matches WORD; none is theirs
    assert search.run(db, scope_for(staff), "ocelot").groups == []  # notes and host name are not in their summary
    hit = search.run(db, scope_for(staff), "pangolin").groups[0].hits[0]
    assert hit.href == "/my-assets" and "ocelot" not in hit.detail


def test_staff_pages_show_only_their_items(app, db, make_asset):
    staff = _user(db, "staff", "s@x.test")
    make_asset(name=f"{WORD} theirs", assigned_user_id=staff.id)
    make_asset(name=f"{WORD} not theirs")
    client = _client(app, staff)
    data = client.get(f"/search/all?q={WORD}").json()
    assert [[r["label"] for r in g["results"]] for g in data["groups"]] == [[f"{WORD} theirs"]]
    page = client.get(f"/search?q={WORD}")
    assert page.status_code == 200 and f"{WORD} theirs" in page.text and "not theirs" not in page.text
    assert client.get(f"/search?q={WORD}&type=person").status_code == 400  # a refused type cannot widen the search
    assert client.get("/search/assets?q=x").status_code == 403


# ------------------------------------------------------------------ nobody else
def test_anonymous_and_support_sessions_find_nothing(app, db, make_asset, make_contract):
    _every_kind(db, make_asset, make_contract)
    app.state.settings = replace(app.state.settings, support_access=True)
    op, uri = support_access.add_operator(db, "pat@support.test", "Pat", SUPPORT_PASSWORD,
                                          app.state.settings.encryption_key, 12)
    db.commit()
    secret = totp.from_base32(parse_qs(urlparse(uri).query)["secret"][0])
    support = TestClient(app, follow_redirects=False)
    login = document_fromstring(support.get("/support/login").text)
    form = one(login.xpath("//form[@method='post' and @action='/support/login']"), "support sign-in form")
    field = one(form.xpath(".//input[@name='csrf_token']"), "support CSRF field")
    assert field.get("type") == "hidden"
    token = field.get("value")
    assert token and '"' not in token
    signed = support.post("/support/login", data={"csrf_token": token, "email": op.email,
                                                  "password": SUPPORT_PASSWORD,
                                                  "code": totp.code_at(secret, totp.step_at(time.time()))})
    assert signed.status_code == 303
    anonymous = TestClient(app, follow_redirects=False)
    for client in (support, anonymous):
        for path in (f"/search?q={WORD}", f"/search/all?q={WORD}", f"/search/assets?q={WORD}"):
            response = client.get(path)
            assert response.status_code in (303, 401), path
            assert WORD not in response.text, path


def test_nothing_scope_costs_no_query(db, monkeypatch):
    monkeypatch.setattr(db, "execute", lambda *a, **k: (_ for _ in ()).throw(AssertionError("queried")))
    monkeypatch.setattr(db, "query", lambda *a, **k: (_ for _ in ()).throw(AssertionError("queried")))
    assert search.run(db, NOTHING, WORD).groups == []


def test_a_detached_built_in_user_finds_nothing(db):
    """#394: a built-in register user whose session cannot be reached fails closed, like a custom role does."""
    viewer = _user(db, "viewer", "detached@x.test")
    assert scope_for(viewer).level == "register"
    db.expunge(viewer)
    assert scope_for(viewer) is NOTHING
