"""Owner confirmation (2.9.0): the foundation rules in app/collaboration/services/confirmations.py, app/register/services/teams.py,
connectors/entra.list_directory_users, app/register/routes/my_assets.py and app/register/routes/people_import.py (FINAL)."""
from __future__ import annotations

from tests.asset_edit import edit_asset
import json
from datetime import date, datetime, timedelta

import httpx
import pytest
from alembic import command
from sqlalchemy import text

from app import cli, migrate
from app.connectors import entra
from app.connectors.base import ConnectorError, HttpClient
from app.models import AppSetting, Asset, AssetConfirmation, AuditEvent, Category, Integration, \
    SignInAccount, SourceRecord, Team, TeamMember, User
from app.collaboration.services import confirmations as cf
from app.register.services import teams

TODAY = date(2026, 11, 28)
NOW = datetime(2026, 11, 28, 9, 0, 0)
ACTOR = "admin@example.test"
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "66666666-7777-8888-9999-000000000000"
SECRET = "s3cret-value-never-shown"


def _user(db, email, role="viewer", **kw):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True, **kw)
    db.add(user)
    db.commit()
    return user


def _team(db, name, *members):
    team, errors = teams.create(db, name, ACTOR)
    assert errors == []
    for user in members:
        teams.add_member(db, team, user, ACTOR)
    db.commit()
    return team


# ------------------------------------------------------------------ frequency and due dates
@pytest.mark.parametrize("day,months,expected", [(date(2026, 1, 31), 1, date(2026, 2, 28)), (date(2024, 1, 31), 1, date(2024, 2, 29)),
                                                  (date(2026, 11, 28), 12, date(2027, 11, 28)), (date(2026, 12, 15), 3, date(2027, 3, 15))])
def test_add_months(day, months, expected):
    assert cf.add_months(day, months) == expected


@pytest.mark.parametrize("raw,result", [("", (None, None)), ("6", (6, None)), ("60", (60, None))])
def test_parse_months_ok(raw, result):
    assert cf.parse_months(raw) == result


@pytest.mark.parametrize("raw", ["0", "61", "1.5", "-3", "abc", "٣"])
def test_parse_months_refused(raw):
    assert cf.parse_months(raw)[1] is not None


def test_settings_default_and_save_recalculates(db, make_asset):
    assert cf.load(db) == cf.Config(12, False)
    asset = make_asset(name="Laptop", owner_group="Finance")
    asset.last_reviewed, asset.next_review = date(2026, 6, 1), date(2027, 6, 1)
    db.commit()
    assert cf.save(db, {"default_months": "0"}, ACTOR) != []
    assert cf.save(db, {"default_months": "6", "sightings_count": "on"}, ACTOR) == []
    db.commit()
    assert cf.load(db) == cf.Config(6, True)
    db.refresh(asset)
    assert asset.next_review == date(2026, 12, 1)
    assert db.query(AuditEvent).filter(AuditEvent.summary == "Changed the owner confirmation settings").count() == 1


def test_frequency_precedence_and_category_change(db, make_asset):
    category = db.get(Category, "hardware")
    by_asset = make_asset(name="a", confirm_every_months=3)
    by_category = make_asset(name="b")
    by_category.last_reviewed = date(2026, 1, 10)
    db.commit()
    assert cf.set_category_months(db, category, "61", ACTOR) != []
    assert cf.set_category_months(db, category, "4", ACTOR) == []
    db.commit()
    months = cf.category_months(db)
    assert cf.months_for(by_asset, months, cf.load(db)) == 3
    assert cf.months_for(by_category, months, cf.load(db)) == 4
    db.refresh(by_category)
    assert by_category.next_review == date(2026, 5, 10)
    assert cf.set_category_months(db, category, "", ACTOR) == []
    assert cf.months_for(by_category, cf.category_months(db), cf.load(db)) == 12


def test_asset_form_frequency_moves_the_due_date_only_when_untouched(admin_client, db, make_asset):
    asset = make_asset(name="Desk PC")
    asset.last_reviewed, asset.next_review = date(2026, 3, 1), date(2027, 3, 1)
    db.commit()
    form = {"csrf_token": admin_client.csrf_token, "name": "Desk PC", "category": "hardware", "lifecycle_stage": "in_use",
            "currency": "GBP", "confirm_every_months": "6", "next_review": "2027-03-01", "last_reviewed": "2026-03-01"}
    assert edit_asset(admin_client, f"/assets/{asset.id}/edit", data=form).status_code == 303
    db.expire_all()
    assert asset.confirm_every_months == 6 and asset.next_review == date(2026, 9, 1)
    form.update(confirm_every_months="3", next_review="2026-12-24")
    edit_asset(admin_client, f"/assets/{asset.id}/edit", data=form)
    db.expire_all()
    assert asset.confirm_every_months == 3 and asset.next_review == date(2026, 12, 24)
    form.update(confirm_every_months="99")
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data=form)
    assert response.status_code == 200 and "from 1 to 60" in response.text


def test_status():
    asset = Asset(next_review=None)
    assert cf.status(asset, TODAY) == cf.STATUS_DUE
    for days, expected in ((0, cf.STATUS_DUE), (-1, cf.STATUS_DUE), (1, cf.STATUS_DUE_SOON), (30, cf.STATUS_DUE_SOON),
                           (31, cf.STATUS_CONFIRMED)):
        asset.next_review = TODAY + timedelta(days=days)
        assert cf.status(asset, TODAY) == expected, days


# ------------------------------------------------------------------ who may confirm
def test_who_may_confirm(db, make_asset):
    owner = _user(db, "owner@example.test")
    member = _user(db, "member@example.test")
    outsider = _user(db, "outsider@example.test")
    editor = _user(db, "editor2@example.test", role="editor")
    gone = _user(db, "gone@example.test")
    team = _team(db, "Finance", member, gone)
    _team(db, "Other", outsider)  # a member of another team is still an outsider here
    gone.is_active = False
    personal = make_asset(name="Personal", owner_id=owner.id)
    team_asset = make_asset(name="Team asset", owner_group="  finance ")
    db.commit()
    assert cf.owner_role(db, personal, owner) == (cf.KIND_OWNER, None)
    assert cf.owner_role(db, team_asset, member) == (cf.KIND_OWNER, team)
    assert cf.owner_role(db, personal, member) is None
    assert cf.owner_role(db, team_asset, outsider) is None
    assert cf.owner_role(db, team_asset, gone) is None
    assert cf.owner_role(db, personal, editor) == (cf.KIND_EDITOR, None)
    with pytest.raises(cf.ConfirmationError):
        cf.confirm(db, personal, outsider, TODAY, NOW)
    row = cf.confirm(db, team_asset, member, TODAY, NOW)
    db.commit()
    assert (row.kind, row.team_id, row.user_id, row.actor) == ("owner", team.id, member.id, "member@example.test")
    assert team_asset.last_reviewed == TODAY and team_asset.next_review == date(2027, 11, 28)
    assert cf.confirm(db, personal, editor, TODAY, NOW).kind == cf.KIND_EDITOR
    retired = make_asset(name="Old", owner_id=owner.id, lifecycle_stage="retired")
    with pytest.raises(cf.ConfirmationError, match="retired"):
        cf.confirm(db, retired, owner, TODAY, NOW)


def test_review_route_rules(client, db, make_asset):
    owner = _user(db, "own@example.test")
    stranger = _user(db, "stranger@example.test")
    member = _user(db, "teammate@example.test")
    _team(db, "Ops", member)
    asset = make_asset(name="Ops server", owner_group="Ops")
    personal = make_asset(name="Owned server", owner_id=owner.id, owner_group="Ops")

    def sign_in(user):
        response = client.post(f"/test/sign-in/{user.id}")
        return response.json()["csrf"]

    token = sign_in(stranger)
    assert client.post(f"/assets/{asset.id}/review", data={"csrf_token": token}).status_code == 403
    token = sign_in(member)
    # #128: named person owner takes precedence over team owner.
    assert client.post(f"/assets/{personal.id}/review", data={"csrf_token": token}).status_code == 403
    response = client.post(f"/assets/{asset.id}/review?next=/my-assets", data={"csrf_token": token})
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"
    response = client.post(f"/assets/{asset.id}/review?next=https://evil.example", data={"csrf_token": token})
    assert response.headers["location"] == f"/assets/{asset.id}"
    assert db.query(AssetConfirmation).filter_by(asset_id=asset.id, kind="owner").count() == 2
    asset.lifecycle_stage = "retired"
    db.commit()
    response = client.post(f"/assets/{asset.id}/review", data={"csrf_token": token})
    assert response.status_code == 303
    assert db.query(AssetConfirmation).filter_by(asset_id=asset.id).count() == 2


# ------------------------------------------------------------------ My assets
def test_my_assets_lists_personal_and_team_assets_due_first(db, make_asset):
    me = _user(db, "me@example.test")
    _team(db, "Sales", me)
    mine = make_asset(name="Mine", owner_id=me.id, next_review=TODAY + timedelta(days=200))
    team_due = make_asset(name="Team due", owner_group="SALES")
    make_asset(name="Other team", owner_group="Finance")
    someone = _user(db, "someone@example.test")
    make_asset(name="Someone else's", owner_id=someone.id)
    make_asset(name="Retired", owner_id=me.id, lifecycle_stage="disposed")
    rows = cf.my_assets(db, me, TODAY)
    assert [(r.asset.name, r.status, r.team.name if r.team else None) for r in rows] == [
        ("Team due", "due", "Sales"), ("Mine", "confirmed", None)]
    assert cf.confirm_all_due(db, me, TODAY, NOW) == 1
    db.commit()
    assert cf.my_assets(db, me, TODAY)[0].status == "confirmed"
    assert cf.confirm_all_due(db, me, TODAY, NOW) == 0


def test_my_assets_routes(client, db, make_asset):
    me = _user(db, "me2@example.test")
    make_asset(name="Due one", owner_id=me.id)
    token = client.post(f"/test/sign-in/{me.id}").json()["csrf"]
    assert client.post("/my-assets/confirm-all", data={}).status_code in (400, 403)
    response = client.post("/my-assets/confirm-all", data={"csrf_token": token})
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"
    assert db.query(AssetConfirmation).filter_by(user_id=me.id).count() == 1


def test_my_assets_query_shape(db, make_asset, app):
    from sqlalchemy import event

    me = _user(db, "shape@example.test")
    _team(db, "T1", me)
    _team(db, "T2", me)
    for i in range(15):
        make_asset(name=f"a{i}", owner_id=me.id if i % 2 else None, owner_group=None if i % 2 else ("T1" if i % 4 else "T2"))
    statements = []
    engine = db.get_bind()
    listener = lambda *a: statements.append(a[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        assert len(cf.my_assets(db, me, TODAY)) == 15
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert len(statements) <= 5, statements


# ------------------------------------------------------------------ automatic confirmations
def _seen(db, asset, kind="vcenter", days=1, activity_days=None):
    act = days if activity_days is None else activity_days
    db.add(SourceRecord(source=kind, external_id=f"{kind}-{asset.id}", asset_id=asset.id,
                        synced_at=NOW - timedelta(days=days),
                        last_seen=(NOW - timedelta(days=act)) if act is not None else None,
                        first_listed_at=NOW - timedelta(days=90)))
    db.commit()


def test_automatic_confirmations(db, make_asset):
    db.add(Integration(kind="vcenter", enabled=True, settings={}))
    owner = _user(db, "auto@example.test")
    seen_due = make_asset(name="Seen and due", owner_id=owner.id, category="virtual")
    _seen(db, seen_due)
    seen_not_due = make_asset(name="Seen, not due", owner_id=owner.id, category="virtual",
                              next_review=TODAY + timedelta(days=40))
    _seen(db, seen_not_due)
    stale = make_asset(name="Seen long ago", owner_id=owner.id, category="virtual")
    _seen(db, stale, days=45)
    unowned = make_asset(name="No owner", category="virtual")
    _seen(db, unowned)
    assert cf.run_automatic(db, today=TODAY, now=NOW).confirmed == 0  # off by default
    cf.save(db, {"default_months": "12", "sightings_count": "on"}, ACTOR)
    result = cf.run_automatic(db, today=TODAY, now=NOW)
    db.commit()
    assert result.confirmed == 1 and "1 assets confirmed automatically (2 were due)" in result.message
    row = db.query(AssetConfirmation).one()
    assert (row.asset_id, row.kind, row.tool, row.user_id, row.actor) == (seen_due.id, "automatic", "vcenter", None,
                                                                         "owner-confirmations")
    assert cf.run_automatic(db, today=TODAY, now=NOW).confirmed == 0  # no longer due
    assert cf.last_run(db)["confirmed"] == 0


def test_automatic_run_takes_the_lock(db, app):
    cf.save(db, {"default_months": "12", "sightings_count": "on"}, ACTOR)
    db.commit()
    with app.state.engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": cf.ADVISORY_LOCK_ID})
        assert "in progress" in cf.run_automatic(db, today=TODAY, now=NOW).message
        other.rollback()


def test_cli_owner_confirmations(app, db, capsys):
    assert cli.main(["owner-confirmations"], app=app) == 0
    assert "owner-confirmations: ok - Connector sightings do not count" in capsys.readouterr().out


# ------------------------------------------------------------------ the report
def test_report(db, make_asset):
    alice = _user(db, "alice@example.test")
    _team(db, "Empty team")
    a1 = make_asset(name="a1", owner_id=alice.id)
    a2 = make_asset(name="a2", owner_id=alice.id)
    make_asset(name="t1", owner_group="Empty team")
    make_asset(name="t2", owner_group="Nobody knows")
    make_asset(name="unowned")
    cf.confirm(db, a1, alice, TODAY, NOW)
    db.add(AssetConfirmation(asset_id=a2.id, confirmed_at=NOW, kind="automatic", actor="x", tool="defender"))
    a2.next_review = TODAY + timedelta(days=300)
    db.commit()
    rows, owners = cf.report(db, TODAY)
    assert [r.asset.name for r in rows] == ["a1", "a2", "t1", "t2"]
    by_name = {r.asset.name: r for r in rows}
    assert by_name["a1"].last.kind == "owner" and by_name["a2"].last.kind == "automatic"
    assert by_name["t1"].team_members == 0 and by_name["t2"].owner_label == "Nobody knows"
    summary = {o.label: o for o in owners}
    assert (summary["Alice"].total, summary["Alice"].due, summary["Alice"].by_people, summary["Alice"].automatic) == (2, 0, 1, 1)
    assert summary["Empty team"].due == 1
    assert [r.asset.name for r in cf.report(db, TODAY, "due")[0]] == ["t1", "t2"]


# ------------------------------------------------------------------ teams by hand
def test_team_names_rename_and_delete(db, make_asset):
    team, errors = teams.create(db, "  Field   Engineers ", ACTOR)
    assert errors == [] and team.name == "Field Engineers" and team.name_key == "field engineers"
    assert teams.create(db, "FIELD ENGINEERS", ACTOR)[1] == ["There is already a team called Field Engineers."]
    assert teams.create(db, "", ACTOR)[1] == ["Team name is required."]
    assert teams.create(db, "x" * 201, ACTOR)[1]
    asset = make_asset(name="Van", owner_group="field engineers")
    assert teams.delete(db, team, ACTOR) == ["Field Engineers still owns 1 assets. Give them another owner first."]
    assert teams.rename(db, team, "Field Service", ACTOR) == []
    db.commit()
    db.refresh(asset)
    assert asset.owner_group == "Field Service"
    asset.owner_group = None
    db.commit()
    assert teams.delete(db, team, ACTOR) == []
    db.commit()
    assert db.query(Team).count() == 0


def test_members(db):
    team = _team(db, "Ops")
    user = _user(db, "m@example.test")
    assert teams.add_member(db, team, user, ACTOR) is True
    assert teams.add_member(db, team, user, ACTOR) is False
    assert [m.user.email for m in teams.members_of(db, team)] == ["m@example.test"]
    assert teams.all_teams(db)[0][1:] == (1, 0)
    assert teams.remove_member(db, team, user.id, ACTOR) is True
    assert teams.remove_member(db, team, user.id, ACTOR) is False


# ------------------------------------------------------------------ CSV
def test_csv_import_all_or_nothing(db):
    _user(db, "Existing@Example.test", department="Old dept")
    bad = b"email,team\nok@example.test,Sales\nnot-an-email,Sales\n"
    result = teams.import_csv(db, bad, ACTOR)
    assert result.errors == ['Row 3: "not-an-email" is not an email address.'] and db.query(Team).count() == 0
    assert teams.import_csv(db, b"name,team\n", ACTOR).errors
    assert "Unknown columns: role" in teams.import_csv(db, b"email,role\na@example.test,admin\n", ACTOR).errors[0]
    data = ("\ufeffemail,display_name,department,team\nnew@example.test,New Person,Sales,Sales\n"
            "existing@example.test,Changed Name,New dept,Sales\nnew@example.test,,,Support\n").encode()
    preview = teams.import_csv(db, data, ACTOR, apply=False)
    assert (preview.rows, preview.people_created, preview.teams_created) == (3, 1, 2) and db.query(Team).count() == 0
    result = teams.import_csv(db, data, ACTOR)
    db.commit()
    assert result.errors == [] and result.members_added == 3
    new = db.query(User).filter_by(email="new@example.test").one()
    assert new.role == "staff" and new.password_hash is None and new.display_name == "New Person"
    existing = db.query(User).filter_by(email="Existing@Example.test").one()
    assert existing.display_name == "Existing" and existing.department == "Old dept"
    assert sorted(t.name for t in db.query(Team)) == ["Sales", "Support"]
    assert teams.import_csv(db, b"\xff\xfe", ACTOR).errors == ["The file is not UTF-8 text."]


# ------------------------------------------------------------------ Entra settings
def test_directory_settings_are_write_only_and_encrypted(db, settings):
    key = settings.encryption_key
    assert teams.save_directory(db, key, {"tenant_id": "contoso.com", "client_id": CLIENT}, ACTOR)
    assert teams.save_directory(db, key, {"tenant_id": TENANT, "client_id": "x"}, ACTOR)
    assert teams.save_directory(db, "", {"tenant_id": TENANT, "client_id": CLIENT, "client_secret": SECRET}, ACTOR)
    assert teams.save_directory(db, key, {"tenant_id": TENANT, "client_id": CLIENT, "client_secret": SECRET,
                                          "clear_client_secret": "on"}, ACTOR)
    assert teams.save_directory(db, key, {"tenant_id": TENANT.upper(), "client_id": CLIENT, "client_secret": SECRET}, ACTOR) == []
    db.commit()
    config = teams.directory_config(db)
    assert config == teams.DirectoryConfig(TENANT, CLIENT, True)
    stored = db.get(AppSetting, teams.DIRECTORY_SECRET_KEY).value
    assert SECRET not in json.dumps(stored) and SECRET not in json.dumps(db.get(AppSetting, teams.DIRECTORY_KEY).value)
    assert teams._directory_secret(db, key) == SECRET
    assert all(SECRET not in json.dumps(e.changes or {}) + e.summary for e in db.query(AuditEvent))
    assert teams.save_directory(db, key, {"tenant_id": TENANT, "client_id": CLIENT}, ACTOR) == []  # blank keeps it
    assert teams._directory_secret(db, key) == SECRET
    assert teams.save_directory(db, key, {"tenant_id": TENANT, "client_id": CLIENT, "clear_client_secret": "on"}, ACTOR) == []
    assert teams.directory_config(db).has_secret is False


def test_import_page_never_shows_the_secret(admin_client, db, settings):
    teams.save_directory(db, settings.encryption_key, {"tenant_id": TENANT, "client_id": CLIENT, "client_secret": SECRET}, ACTOR)
    db.commit()
    for path in ("/admin/people-import",):
        response = admin_client.get(path)
        assert response.status_code in (200, 500)  # the template arrives with task W3
        assert SECRET not in response.text


# ------------------------------------------------------------------ Graph
class Graph:
    """The token endpoint and GET /v1.0/users over httpx.MockTransport."""

    def __init__(self, pages, token_status=200, users_status=200, users_body=None):
        self.pages, self.token_status, self.users_status, self.users_body = pages, token_status, users_status, users_body
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client", "error_codes": [7000215],
                                                               "error_description": f"secret {SECRET} trace"})
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})
        if self.users_status != 200:
            return httpx.Response(self.users_status, json=self.users_body or {})
        page = int(request.url.params.get("page", "0"))
        body = {"value": self.pages[page]}
        if page + 1 < len(self.pages):
            body["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/users?$skiptoken=x&page={page + 1}"
        return httpx.Response(200, json=body)

    def client(self) -> HttpClient:
        http = HttpClient(max_retries=0)
        http._client = httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)
        return http


def _person(oid, mail=None, upn=None, name="Person", dept="Sales", enabled=True, kind="Member"):
    return {"id": oid, "mail": mail, "userPrincipalName": upn or mail, "displayName": name, "department": dept,
            "accountEnabled": enabled, "userType": kind}


OID = ["aaaaaaaa-0000-0000-0000-00000000000" + str(i) for i in range(10)]


def test_list_directory_users_request_and_paging():
    graph = Graph([[_person(OID[0], "a@example.test")], [_person(OID[1], "b@example.test")]])
    with graph.client() as http:
        users = entra.list_directory_users(http, TENANT, CLIENT, SECRET)
    assert [u["id"] for u in users] == OID[:2]
    token_request, first = graph.requests[0], graph.requests[1]
    assert token_request.url.path == f"/{TENANT}/oauth2/v2.0/token"
    assert b"scope=https%3A%2F%2Fgraph.microsoft.com%2F.default" in token_request.content
    assert first.url.path == "/v1.0/users" and first.url.params["$top"] == "999"
    assert set(first.url.params["$select"].split(",")) >= {"id", "department", "accountEnabled", "userType", "mail"}
    assert first.headers["authorization"] == "Bearer tok-123"


@pytest.mark.parametrize("link", [
    "https://evil.example/v1.0/users?x", "http://graph.microsoft.com/v1.0/users", "https://graph.microsoft.com/v1.0/groups",
    "https://graph.microsoft.com:8443/v1.0/users", "https://u:p@graph.microsoft.com/v1.0/users",
    "https://graph.microsoft.com/beta/users"])
def test_next_links_stay_on_the_users_path(link):
    with pytest.raises(ConnectorError, match="refusing to follow"):
        entra._check_users_link(link)
    entra._check_users_link("https://graph.microsoft.com/v1.0/users?$skiptoken=abc")


def test_graph_failures_name_the_step_and_code_never_the_secret():
    graph = Graph([[]], users_status=403, users_body={"error": {"code": "Authorization_RequestDenied",
                                                                 "message": f"Insufficient privileges {SECRET}"}})
    with graph.client() as http, pytest.raises(ConnectorError) as exc:
        entra.list_directory_users(http, TENANT, CLIENT, SECRET)
    assert str(exc.value).startswith("User list: HTTP 403 Authorization_RequestDenied: the app registration lacks")
    assert SECRET not in str(exc.value) and "Insufficient" not in str(exc.value)
    graph = Graph([[]], users_status=500, users_body={"error": {"code": "bad code with spaces<script>"}})
    with graph.client() as http, pytest.raises(ConnectorError) as exc:
        entra.list_directory_users(http, TENANT, CLIENT, SECRET)
    assert str(exc.value) == "User list: HTTP 500: Microsoft Graph refused the request."
    graph = Graph([[]], token_status=401)
    with graph.client() as http, pytest.raises(ConnectorError) as exc:
        entra.list_directory_users(http, TENANT, CLIENT, SECRET)
    assert str(exc.value).startswith("Token request") and "AADSTS7000215" in str(exc.value) and SECRET not in str(exc.value)


def test_listing_is_capped(monkeypatch):
    monkeypatch.setattr(entra, "MAX_DIRECTORY_USERS", 2)
    graph = Graph([[_person(OID[i], f"u{i}@example.test") for i in range(3)]])
    with graph.client() as http, pytest.raises(ConnectorError, match="more than 2 users"):
        entra.list_directory_users(http, TENANT, CLIENT, SECRET)
    monkeypatch.setattr(entra, "MAX_DIRECTORY_PAGES", 2)
    monkeypatch.setattr(entra, "MAX_DIRECTORY_USERS", 100)
    graph = Graph([[], [], [], []])
    with graph.client() as http, pytest.raises(ConnectorError, match="stopped after 2 pages"):
        entra.list_directory_users(http, TENANT, CLIENT, SECRET)


def test_object_id():
    assert entra.object_id(OID[0].upper()) == OID[0]
    for bad in (None, 5, "", "../users", OID[0] + "x"):
        assert entra.object_id(bad) is None


# ------------------------------------------------------------------ Entra import
def _configure(db, settings):
    teams.save_directory(db, settings.encryption_key, {"tenant_id": TENANT, "client_id": CLIENT, "client_secret": SECRET}, ACTOR)
    db.commit()


def test_entra_import_rules(db, settings):
    _configure(db, settings)
    linked = _user(db, "linked@example.test", entra_tenant_id=TENANT, entra_object_id=OID[0], department="Old")
    by_email = _user(db, "byemail@example.test", role="admin")
    other_link = _user(db, "otherlink@example.test", entra_tenant_id=TENANT, entra_object_id=OID[9])
    team = _team(db, "Sales")
    teams.add_member(db, team, linked, ACTOR, source="entra")
    hand = _user(db, "hand@example.test")
    teams.add_member(db, team, hand, ACTOR)  # added by hand: never removed by the import
    teams.add_member(db, team, by_email, ACTOR)  # by hand, for someone the import reads into Finance
    db.commit()
    graph = Graph([[
        _person(OID[0], "linked.renamed@example.test", name="Linked Person", dept="Finance"),
        _person(OID[1], "BYEMAIL@example.test", dept="Finance"),
        _person(OID[2], None, upn="new.person@example.test", name="New Person", dept="Sales"),
        _person(OID[3], "disabled@example.test", enabled=False),
        _person(OID[4], "guest@other.example", kind="Guest"),
        _person("not-a-guid", "bad@example.test"),
        _person(OID[5], None, upn="no-address"),
        _person(OID[6], "otherlink@example.test"),
    ]])
    result = teams.import_from_entra(db, settings.encryption_key, ACTOR, client_factory=graph.client)
    db.commit()
    assert result.ok, result.message
    assert (result.created, result.skipped_disabled, result.skipped_guests, result.skipped_invalid,
            result.skipped_conflict) == (1, 1, 1, 2, 1)
    db.refresh(linked)
    assert linked.email == "linked@example.test" and linked.display_name == "Linked Person" and linked.department == "Finance"
    db.refresh(by_email)
    assert by_email.entra_object_id is None and by_email.department == "Finance" and by_email.role == "admin"
    new = db.query(User).filter_by(email="new.person@example.test").one()
    assert (new.role, new.password_hash, new.entra_tenant_id, new.entra_object_id) == ("staff", None, TENANT, OID[2])
    assert db.query(User).filter_by(email="disabled@example.test").count() == 0
    members = {(m.team.name, m.user.email, m.source) for m in db.query(TeamMember)}
    assert members == {("Sales", "hand@example.test", "manual"), ("Sales", "byemail@example.test", "manual"),
                       ("Sales", "new.person@example.test", "entra"),
                       ("Finance", "linked@example.test", "entra"), ("Finance", "byemail@example.test", "entra")}
    assert db.query(Team).filter_by(name="Finance").one().source == "entra"
    assert teams.last_import(db)["ok"] is True
    db.refresh(other_link)
    assert other_link.entra_object_id == OID[9]


def test_entra_import_failure_writes_nothing_and_is_safe(db, settings, monkeypatch):
    assert not teams.import_from_entra(db, settings.encryption_key, ACTOR).ok  # not configured
    _configure(db, settings)
    graph = Graph([[]], users_status=403, users_body={"error": {"code": "Authorization_RequestDenied"}})
    result = teams.import_from_entra(db, settings.encryption_key, ACTOR, client_factory=graph.client)
    db.commit()
    assert not result.ok and "Authorization_RequestDenied" in result.message and SECRET not in result.message
    assert db.query(SignInAccount).filter(SignInAccount.entra_object_id.isnot(None)).count() == 0 and teams.last_import(db)["ok"] is False

    def boom():
        raise RuntimeError(f"socket {SECRET}")

    result = teams.import_from_entra(db, settings.encryption_key, ACTOR, client_factory=boom)
    assert not result.ok and SECRET not in result.message and "RuntimeError" in result.message

    def leaky(*args):
        raise ConnectorError(f"User list: something echoed {SECRET}")

    monkeypatch.setattr(entra, "list_directory_users", leaky)
    result = teams.import_from_entra(db, settings.encryption_key, ACTOR, client_factory=graph.client)
    assert not result.ok and SECRET not in result.message and "[secret]" in result.message


def test_people_import_routes_are_admin_only(client, db):
    editor = _user(db, "importeditor@example.test", role="editor")
    editor_client = client
    editor_client.csrf_token = client.post(f"/test/sign-in/{editor.id}").json()["csrf"]
    for path in ("/admin/people-import/entra", "/admin/people-import/entra/run", "/admin/people-import/csv"):
        assert editor_client.post(path, data={"csrf_token": editor_client.csrf_token}).status_code == 403
    assert editor_client.get("/admin/people-import").status_code == 403


def test_entra_run_route_uses_the_app_client_factory(app, admin_client, db, settings, run_jobs):
    _configure(db, settings)
    graph = Graph([[_person(OID[2], "route@example.test")]])
    app.state.entra_client_factory = graph.client
    response = admin_client.post("/admin/people-import/entra/run", data={"csrf_token": admin_client.csrf_token})
    assert response.status_code == 303
    assert db.query(User).filter_by(email="route@example.test").count() == 0  # queued for the worker (#411)
    assert run_jobs() == 1
    assert db.query(User).filter_by(email="route@example.test").count() == 1


def test_csv_route_previews_then_imports(admin_client, db):
    data = {"csrf_token": admin_client.csrf_token}
    files = {"file": ("people.csv", b"email,team\ncsvroute@example.test,Ops\n", "text/csv")}
    admin_client.post("/admin/people-import/csv", data=data, files=files)
    assert db.query(User).filter_by(email="csvroute@example.test").count() == 0
    response = admin_client.post("/admin/people-import/csv", data={**data, "confirm": "yes"}, files=files)
    assert response.status_code == 303
    assert db.query(User).filter_by(email="csvroute@example.test").count() == 1


