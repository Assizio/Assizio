"""Licences from Microsoft 365 (2.38.0, FINAL; trimmed in 3.6.0, issue #418): the Graph listings
(app/connectors/entra.list_licences) and the import (services/licences.import_licences): what it stores, how holders
are matched, and that it changes nothing when Microsoft answers an error or an empty list. Since 3.6.0 it reads no
subscriptions and stores no counts."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from app import cli
from app.connectors import entra
from app.connectors.base import ConnectorError, HttpClient
from app.models import AppSetting, AuditEvent, LicenceHolder, LicenceProduct, User
from app.m365.services import licences
from tests.test_confirmation_foundation import ACTOR, CLIENT, OID, SECRET, TENANT, _configure, _user

E3 = "05e9a617-0261-4cee-bb44-138d3ef5d965"      # Microsoft 365 E3 in Microsoft's table
VISIO = "c5928f49-12ba-48f7-ada3-0d743a3601d5"   # Visio Plan 2
UNKNOWN = "abcdef01-2345-6789-abcd-ef0123456789"  # not in the table
TENANT_WIDE = "ffffffff-0000-0000-0000-000000000001"
GROUP = "99999999-0000-0000-0000-000000000009"
SUB = ["bbbbbbbb-0000-0000-0000-00000000000" + str(i) for i in range(5)]
NOW = datetime(2026, 12, 2, 9, 0)
SUBSCRIPTIONS_PATH = "/v1.0/directory/subscriptions"  # read until 3.6.0 (#418); the fake still answers it


def sku(sku_id, part, enabled=10, consumed=6, applies="User", status="Enabled"):
    return {"skuId": sku_id, "skuPartNumber": part, "appliesTo": applies, "capabilityStatus": status,
            "consumedUnits": consumed, "prepaidUnits": {"enabled": enabled, "suspended": 1, "warning": 0, "lockedOut": 0},
            "subscriptionIds": []}


def subscription(sub_id, sku_id, renews="2027-01-15T00:00:00Z", status="Enabled", trial=False, total=10):
    return {"id": sub_id, "skuId": sku_id, "skuPartNumber": "X", "status": status, "isTrial": trial,
            "totalLicenses": total, "nextLifecycleDateTime": renews, "createdDateTime": "2025-01-15T00:00:00Z"}


def account(oid, mail, *skus, name="Person", enabled=True, kind="Member", groups=()):
    states = [{"skuId": s, "assignedByGroup": None, "state": "Active"} for s in skus]
    states += [{"skuId": s, "assignedByGroup": GROUP, "state": "Active"} for s in groups]
    return {"id": oid, "mail": mail, "userPrincipalName": mail, "displayName": name, "accountEnabled": enabled,
            "userType": kind, "assignedLicenses": [{"skuId": s, "disabledPlans": []} for s in (*skus, *groups)],
            "licenseAssignmentStates": states}


class Graph:
    """The token endpoint and the Graph listings over httpx.MockTransport (subscriptions are answered, but since
    3.6.0 never asked for)."""

    def __init__(self, skus, subs, users, status=None, user_pages=1, next_link=None):
        self.data = {entra.SKUS_PATH: skus, SUBSCRIPTIONS_PATH: subs, entra.USERS_PATH: users}
        self.status = status or {}
        self.user_pages, self.next_link = user_pages, next_link
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            if self.status.get("token"):
                return httpx.Response(self.status["token"], json={"error": "invalid_client",
                                                                  "error_description": f"secret {SECRET} trace"})
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})
        path = request.url.path
        if self.status.get(path):
            return httpx.Response(self.status[path], json={"error": {"code": "Authorization_RequestDenied",
                                                                     "message": f"no {SECRET}"}})
        rows = self.data[path]
        if path == entra.USERS_PATH and self.user_pages > 1:
            page = int(request.url.params.get("page", "0"))
            size = max(1, -(-len(rows) // self.user_pages))
            body = {"value": rows[page * size:(page + 1) * size]}
            if page + 1 < self.user_pages:
                body["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/users?$skiptoken=x&page={page + 1}"
            return httpx.Response(200, json=body)
        body = {"value": rows} if isinstance(rows, list) else rows
        if self.next_link and path == entra.SKUS_PATH:
            body = {**body, "@odata.nextLink": self.next_link}
        return httpx.Response(200, json=body)

    def client(self) -> HttpClient:
        http = HttpClient(max_retries=0)
        http._client = httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)
        return http


def standard_graph(**kw):
    return Graph(
        [sku(E3, "SPE_E3", enabled=10, consumed=3), sku(VISIO, "VISIOCLIENT", enabled=5, consumed=5),
         sku(TENANT_WIDE, "WINDOWS_STORE", enabled=100, consumed=0, applies="Company")],
        [subscription(SUB[0], E3), subscription(SUB[1], VISIO, renews="2026-12-20T10:00:00Z"),
         subscription(SUB[2], E3, trial=True, renews="2026-12-10T00:00:00Z")],
        [account(OID[0], "linked@example.test", E3, name="Linked"),
         account(OID[1], "byemail@example.test", E3, VISIO, name="By Email"),
         account(OID[2], "nobody@example.test", E3, name="Not In Register", enabled=False),
         account(OID[3], "guest@example.test", VISIO, name="Guest", kind="Guest"),
         account(OID[4], "nolicence@example.test", name="No Licence")], **kw)


def run_import(db, settings, graph):
    result = licences.import_licences(db, settings.encryption_key, ACTOR, client_factory=graph.client, now=NOW)
    db.commit()
    return result


def snapshot(db):
    return (sorted((p.sku_id, p.product_name, p.capability_status, p.gone_at) for p in db.query(LicenceProduct)),
            sorted((h.product_id, h.entra_object_id, h.user_id) for h in db.query(LicenceHolder)))


# ------------------------------------------------------------------ the listings
def test_list_licences_requests_products_and_users_with_the_token_and_never_subscriptions():
    graph = standard_graph(user_pages=2)
    with graph.client() as http:
        skus, users = entra.list_licences(http, TENANT, CLIENT, SECRET)
    assert [s["skuId"] for s in skus] == [E3, VISIO, TENANT_WIDE] and len(users) == 5
    token, *rest = graph.requests
    assert token.url.path == f"/{TENANT}/oauth2/v2.0/token"
    assert [r.url.path for r in rest] == [entra.SKUS_PATH, entra.USERS_PATH, entra.USERS_PATH]  # #418: no subscriptions
    assert all(r.headers["authorization"] == "Bearer tok-123" for r in rest)
    assert set(rest[0].url.params["$select"].split(",")) == {"skuId", "skuPartNumber", "appliesTo", "capabilityStatus"}
    users_request = rest[1]
    assert users_request.url.params["$top"] == "999"
    assert set(users_request.url.params["$select"].split(",")) == {
        "id", "displayName", "mail", "userPrincipalName", "userType", "accountEnabled", "assignedLicenses",
        "licenseAssignmentStates"}


@pytest.mark.parametrize("link", [
    "https://evil.example/v1.0/subscribedSkus", "http://graph.microsoft.com/v1.0/subscribedSkus",
    "https://graph.microsoft.com/v1.0/users", "https://graph.microsoft.com:8443/v1.0/subscribedSkus",
    "https://u:p@graph.microsoft.com/v1.0/subscribedSkus",  # pragma: allowlist secret
    "https://graph.microsoft.com/beta/subscribedSkus", "https://graph.microsoft.com/v1.0/subscribedSkus#x"])
def test_next_links_stay_on_their_own_listing(link):
    graph = standard_graph(next_link=link)
    with graph.client() as http, pytest.raises(ConnectorError, match="refusing to follow"):
        entra.list_licences(http, TENANT, CLIENT, SECRET)
    assert len(graph.requests) == 2  # the token and the first page only


@pytest.mark.parametrize("path,step,permission", [
    (entra.SKUS_PATH, "Products", "LicenseAssignment.Read.All"),
    (entra.USERS_PATH, "Users", "User.Read.All")])
def test_a_refused_listing_names_the_step_and_the_permission_never_the_secret(path, step, permission):
    graph = standard_graph(status={path: 403})
    with graph.client() as http, pytest.raises(ConnectorError) as caught:
        entra.list_licences(http, TENANT, CLIENT, SECRET)
    message = str(caught.value)
    assert message.startswith(f"{step}: HTTP 403 Authorization_RequestDenied") and permission in message
    assert SECRET not in message and "tok-123" not in message
    assert "Organization.Read.All" not in message  # #418: no longer needed


def test_an_answer_without_a_list_is_refused():
    graph = standard_graph()
    graph.data[entra.SKUS_PATH] = {"value": "nope"}
    with graph.client() as http, pytest.raises(ConnectorError, match="Products: the answer has no list"):
        entra.list_licences(http, TENANT, CLIENT, SECRET)


# ------------------------------------------------------------------ the import
def test_the_import_stores_products_and_holders_and_no_counts_or_subscriptions(db, settings):
    _configure(db, settings)
    linked = _user(db, "linked@example.test", entra_tenant_id=TENANT, entra_object_id=OID[0])
    by_email = _user(db, "byemail@example.test")
    guest_namesake = _user(db, "guest@example.test")  # a guest's address is never matched
    result = run_import(db, settings, standard_graph())
    assert result.ok, result.message
    assert "Read 3 products and 5 accounts: 5 licences held, 3 by people in the register." in result.message
    assert "subscription" not in result.message
    products = {p.sku_id: p for p in db.query(LicenceProduct)}
    e3 = products[E3]
    assert (e3.tenant_id, e3.sku_part_number) == (TENANT, "SPE_E3")
    for dropped in ("bought", "assigned", "suspended", "warning", "locked_out", "price", "currency"):
        assert not hasattr(e3, dropped)
    assert e3.product_name == "Microsoft 365 E3" and products[VISIO].product_name == "Visio Plan 2"
    assert (e3.applies_to, e3.capability_status, e3.gone_at) == ("User", "Enabled", None)
    holders = {(h.product_id, h.entra_object_id): h for h in db.query(LicenceHolder)}
    assert set(holders) == {(e3.id, OID[0]), (e3.id, OID[1]), (products[VISIO].id, OID[1]), (e3.id, OID[2]),
                            (products[VISIO].id, OID[3])}
    assert holders[(e3.id, OID[0])].user_id == linked.id
    assert holders[(e3.id, OID[1])].user_id == by_email.id
    assert holders[(e3.id, OID[2])].user_id is None and not holders[(e3.id, OID[2])].account_enabled
    guest = holders[(products[VISIO].id, OID[3])]
    assert guest.user_id is None and guest.is_guest and guest_namesake.id != guest.user_id
    assert holders[(e3.id, OID[2])].display_name == "Not In Register"
    assert db.query(AuditEvent).filter_by(entity_type="licences", action="import").count() == 1
    assert licences.last_import(db)["ok"] is True


def test_matching_never_uses_the_email_of_someone_linked_to_another_identity(db, settings):
    _configure(db, settings)
    other = _user(db, "byemail@example.test", entra_tenant_id=TENANT, entra_object_id=OID[9])
    elsewhere = _user(db, "linked@example.test", entra_tenant_id="99999999-2222-3333-4444-555555555555",
                      entra_object_id=OID[0])
    run_import(db, settings, standard_graph())
    assert db.query(LicenceHolder).filter(LicenceHolder.user_id.in_([other.id, elsewhere.id])).count() == 0


def test_a_guest_sharing_a_members_address_is_never_matched_by_it(db, settings):
    _configure(db, settings)
    person = _user(db, "shared@example.test")
    graph = standard_graph()
    graph.data[entra.USERS_PATH] = [account(OID[5], "shared@example.test", E3),
                                    account(OID[6], "shared@example.test", VISIO, kind="Guest")]
    assert run_import(db, settings, graph).ok
    matched = {h.entra_object_id: h.user_id for h in db.query(LicenceHolder)}
    assert matched == {OID[5]: person.id, OID[6]: None}


def test_a_licence_held_through_a_group_is_marked_and_counted(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    graph.data[entra.USERS_PATH] = [account(OID[0], "a@example.test", groups=(E3,)),
                                    account(OID[1], "b@example.test", E3, groups=(E3,))]
    assert run_import(db, settings, graph).ok
    via = {h.entra_object_id: h.via_group for h in db.query(LicenceHolder)}
    assert via == {OID[0]: True, OID[1]: False}  # held directly as well: removing the group alone frees nothing


def test_a_second_import_replaces_the_snapshot_and_keeps_products(db, settings):
    _configure(db, settings)
    run_import(db, settings, standard_graph())
    visio = db.query(LicenceProduct).filter_by(sku_id=VISIO).one()
    visio.description = "Drawing"
    db.commit()
    graph = Graph([sku(E3, "SPE_E3", enabled=12, consumed=1)], [subscription(SUB[3], E3)],
                  [account(OID[1], "byemail@example.test", E3)])
    result = run_import(db, settings, graph)
    assert result.ok and result.gone == 2 and "2 products are no longer listed" in result.message
    db.refresh(visio)
    assert visio.gone_at == NOW and visio.description == "Drawing"
    assert [(h.entra_object_id) for h in db.query(LicenceHolder)] == [OID[1]]
    run_import(db, settings, standard_graph())
    db.refresh(visio)
    assert visio.gone_at is None and visio.description == "Drawing"  # back again


@pytest.mark.parametrize("assignments", [
    {}, {"assignedLicenses": None}, {"assignedLicenses": {}}, {"assignedLicenses": "bad"},
    {"assignedLicenses": [None]}, {"assignedLicenses": [{}]},
    {"assignedLicenses": [{"skuId": "invalid"}]},
    {"assignedLicenses": [{"skuId": E3}, {"skuId": None}]},
    {"assignedLicenses": [{"skuId": VISIO}], "assignedLicenses@odata.nextLink": "more"},
    {"assignedLicenses": [], "assignedLicenses@odata.count": 2},
])
def test_incomplete_assignments_preserve_the_tenant_snapshot(db, settings, assignments):
    _configure(db, settings)
    assert run_import(db, settings, standard_graph()).ok
    before = snapshot(db)
    graph = standard_graph(user_pages=2)
    graph.data[entra.SKUS_PATH][0]["capabilityStatus"] = "Suspended"
    users = graph.data[entra.USERS_PATH]
    users[0]["assignedLicenses"] = []
    users[3].pop("assignedLicenses")
    users[3].update(assignments)
    result = run_import(db, settings, graph)
    assert not result.ok and "incomplete licence assignments" in result.message
    assert licences.last_import(db)["ok"] is False
    assert snapshot(db) == before


@pytest.mark.parametrize("fault", [
    "non-object", "partial", "count", "no-link", "duplicate", "contradiction", "truncated-assignment",
])
def test_untrustworthy_licence_pages_never_confirm_removal(db, settings, fault):
    _configure(db, settings)
    graph = standard_graph()
    assert run_import(db, settings, graph).ok
    before = snapshot(db)
    users = graph.data[entra.USERS_PATH]
    if fault == "non-object":
        users[0] = None
    elif fault == "duplicate":
        users[0] = users[1]
    elif fault == "contradiction":
        graph.data[entra.SKUS_PATH].pop(0)
    elif fault == "truncated-assignment":
        users[0]["assignedLicenses"][0]["truncated"] = True
    else:
        marker = {"partial": {"partial": True}, "count": {"@odata.count": len(users)},
                  "no-link": {"@odata.nextLink": ""}}[fault]
        graph.data[entra.USERS_PATH] = {"value": users[1:], **marker}
    assert not run_import(db, settings, graph).ok
    assert licences.last_import(db)["ok"] is False
    assert snapshot(db) == before


def test_complete_assignments_can_clear_and_replace_holdings(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    assert run_import(db, settings, graph).ok
    users = graph.data[entra.USERS_PATH]
    users[0] = account(OID[0], "linked@example.test")
    users[1] = account(OID[1], "byemail@example.test", groups=(VISIO,))
    assert run_import(db, settings, graph).ok
    visio = db.query(LicenceProduct).filter_by(sku_id=VISIO).one()
    holders = db.query(LicenceHolder).filter(LicenceHolder.entra_object_id.in_(OID[:2])).all()
    assert [(h.entra_object_id, h.product_id, h.via_group) for h in holders] == [(OID[1], visio.id, True)]


def test_import_never_calls_the_retired_subscriptions_endpoint(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    assert run_import(db, settings, graph).ok
    assert all(r.url.path != SUBSCRIPTIONS_PATH for r in graph.requests)


@pytest.mark.parametrize("change", ["token", entra.SKUS_PATH, entra.USERS_PATH])
def test_an_error_from_microsoft_changes_nothing(db, settings, change):
    _configure(db, settings)
    run_import(db, settings, standard_graph())
    before = snapshot(db)
    result = run_import(db, settings, Graph([sku(E3, "SPE_E3", 1, 1)], [], [], status={change: 401 if change == "token" else 403}))
    assert not result.ok and "Nothing was changed." in result.message and SECRET not in result.message
    assert snapshot(db) == before
    assert licences.last_import(db)["ok"] is False


def test_an_empty_list_of_subscriptions_no_longer_matters(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    graph.data[SUBSCRIPTIONS_PATH] = []
    assert run_import(db, settings, graph).ok


@pytest.mark.parametrize("empty", ["skus", "users"])
def test_an_empty_list_changes_nothing(db, settings, empty):
    _configure(db, settings)
    run_import(db, settings, standard_graph())
    before = snapshot(db)
    graph = standard_graph()
    key = {"skus": entra.SKUS_PATH, "users": entra.USERS_PATH}[empty]
    graph.data[key] = []
    result = run_import(db, settings, graph)
    assert not result.ok and "so nothing was changed" in result.message
    assert snapshot(db) == before


def test_rows_without_usable_ids_are_skipped_and_all_unusable_changes_nothing(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    graph.data[entra.SKUS_PATH].append(sku("not-a-guid", "BROKEN"))
    graph.data[entra.USERS_PATH].append(account("bad-id", "bad@example.test", E3))
    result = run_import(db, settings, graph)
    assert result.ok and "Skipped 1 products and 1 accounts without a usable id." in result.message
    before = snapshot(db)
    junk = Graph([sku("x", "X")], [subscription(SUB[0], E3)], [account("y", "y@example.test", E3)])
    result = run_import(db, settings, junk)
    assert not result.ok and "no usable" in result.message and snapshot(db) == before


@pytest.mark.parametrize("listing,field", [(entra.USERS_PATH, "id"), (entra.SKUS_PATH, "skuId")])
def test_unidentified_rows_cannot_remove_confirmed_holdings(db, settings, listing, field):
    _configure(db, settings)
    graph = standard_graph()
    assert run_import(db, settings, graph).ok
    before = snapshot(db)
    graph.data[listing][0][field] = "invalid"
    result = run_import(db, settings, graph)
    assert not result.ok and snapshot(db) == before


def test_odd_values_from_graph_are_stored_safely(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    graph.data[entra.SKUS_PATH][0] = {**sku(E3, "SPE_E3"), "consumedUnits": -4,
                                      "prepaidUnits": {"enabled": True, "suspended": "9"}}
    graph.data[entra.USERS_PATH][0] = {**account(OID[0], "x@example.test", E3), "displayName": "Line\nbreak  name"}
    assert run_import(db, settings, graph).ok
    assert db.query(LicenceProduct).filter_by(sku_id=E3).one().sku_part_number == "SPE_E3"
    assert db.query(LicenceHolder).filter_by(entra_object_id=OID[0]).one().display_name == "Line break name"


def test_an_unknown_product_shows_its_part_number(db, settings):
    _configure(db, settings)
    graph = standard_graph()
    graph.data[entra.SKUS_PATH].append(sku(UNKNOWN, "CONTOSO_THING"))
    run_import(db, settings, graph)
    item = db.query(LicenceProduct).filter_by(sku_id=UNKNOWN).one()
    assert item.product_name == "" and licences.label(item) == "CONTOSO_THING"
    assert licences.product_name("", "SPE_E3") == "Microsoft 365 E3"  # by part number when the GUID is unknown


def test_without_the_people_import_connection_nothing_runs(db, settings):
    graph = standard_graph()
    result = run_import(db, settings, graph)
    assert not result.ok and "Set up the People import's Entra connection first" in result.message
    assert graph.requests == [] and db.query(LicenceProduct).count() == 0


def test_another_import_running_means_nothing_is_done(app, db, settings):
    _configure(db, settings)
    with app.state.engine.connect() as other:
        other.execute(licences.text("SELECT pg_advisory_lock(:id)"), {"id": licences.ADVISORY_LOCK_ID})
        try:
            graph = standard_graph()
            result = run_import(db, settings, graph)
        finally:
            other.execute(licences.text("SELECT pg_advisory_unlock(:id)"), {"id": licences.ADVISORY_LOCK_ID})
    assert result.ok and "Another licence import is running" in result.message and graph.requests == []


def test_the_cli_runs_the_import(app, db, settings, capsys):
    _configure(db, settings)
    app.state.entra_client_factory = standard_graph().client
    assert cli.main(["licence-import"], app=app) == 0
    assert "licence-import: ok - Read 3 products" in capsys.readouterr().out
    app.state.entra_client_factory = Graph([], [], []).client
    assert cli.main(["licence-import"], app=app) == 1
    assert "licence-import: error - Microsoft 365 listed no products" in capsys.readouterr().out


def test_one_tenant_failing_makes_the_whole_licence_import_fail(db, settings, monkeypatch):
    """#452: one tenant failing outright must make import_licences return ok=False."""
    _configure(db, settings)
    monkeypatch.setattr(licences.teams, "import_tenants", lambda db: [TENANT, "t-bad"])
    monkeypatch.setattr(
        licences, "_import_tenant",
        lambda db, key, actor, factory, config, tenant_id, now, owner: licences.ImportResult(
            tenant_id == TENANT, "ok" if tenant_id == TENANT else "refused", products=2 if tenant_id == TENANT else 0
        ),
    )
    result = licences.import_licences(db, settings.encryption_key, ACTOR, now=NOW)
    assert result.ok is False and result.products == 2
    monkeypatch.setattr(licences.teams, "import_tenants", lambda db: [TENANT])
    assert licences.import_licences(db, settings.encryption_key, ACTOR, now=NOW).ok is True
    assert licences.last_import(db)["tenant_companies"] == {TENANT: licences.teams.directory_company(db, TENANT)}
    monkeypatch.setattr(licences.teams, "import_tenants", lambda db: [])
    assert licences.import_licences(db, settings.encryption_key, ACTOR, now=NOW).ok is False


def test_teams_clean_and_licence_import_strip_nul_bytes(db, settings):
    """#471: teams.clean strips NUL bytes so licence holders and SKUs never fail PostgreSQL insertion."""
    from app.register.services import teams

    assert teams.clean("Alice\x00 Smith", 100) == "Alice Smith"
    _configure(db, settings)
    graph = standard_graph()
    graph.data[entra.SKUS_PATH][0]["skuPartNumber"] = "SPE\x00_E3"
    graph.data[entra.USERS_PATH][0]["displayName"] = "Linked\x00 Name"
    result = run_import(db, settings, graph)
    assert result.ok
    assert db.query(LicenceProduct).filter_by(sku_id=E3).one().sku_part_number == "SPE_E3"
    assert db.query(LicenceHolder).filter_by(entra_object_id=OID[0]).one().display_name == "Linked Name"
