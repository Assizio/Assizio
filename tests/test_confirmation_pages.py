"""Owner confirmation pages (2.9.0, task W3): My assets, the teams pages and the report.

The rules are tested in tests/test_confirmation_foundation.py (FINAL). These tests drive the pages
that show them: app/register/routes/teams.py with the templates my_assets.html, teams_list.html, team_detail.html
and report_confirmations.html.
"""
from __future__ import annotations

import csv
import io
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from lxml.html import HtmlElement, document_fromstring
from sqlalchemy import event

from app.models import Asset, AssetConfirmation, Team, TeamMember, User, common, today_utc
from app.collaboration.services import confirmations as cf
from app.register.services import teams
from app.templating import fmt_date
from tests.html_query import one, text

TODAY = date(2026, 11, 28)
NOW = datetime(2026, 11, 28, 9, 0, 0)
ACTOR = "admin@example.test"
EVIL = "<script>alert(1)</script>"


# ------------------------------------------------------------------ helpers
def _user(db, email: str, role: str = "viewer", **kw) -> User:
    """A person with no password; tests sign in through the test-only route."""
    kw.setdefault("is_active", True)
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, **kw)
    db.add(user)
    db.commit()
    return user


def _team(db, name: str, *members: User, source: str = "manual") -> Team:
    team, errors = teams.create(db, name, ACTOR, source=source)
    assert errors == []
    for user in members:
        assert teams.add_member(db, team, user, ACTOR) is True
    db.commit()
    return team


def _sign_in(app, user: User) -> TestClient:
    """A signed-in test client for ``user``, carrying its CSRF token."""
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _post(client: TestClient, url: str, **data):
    return client.post(url, data={"csrf_token": client.csrf_token, **data})


def _days(days: int) -> date:
    """A date ``days`` from the app's own today, which is a day in UTC whatever the machine's time zone (#756)."""
    return today_utc() + timedelta(days=days)


def _due(asset: Asset) -> Asset:
    """``asset`` due today, with no confirmation recorded."""
    asset.last_reviewed, asset.next_review, asset.confirm_every_months = _days(-400), _days(-1), 12
    return asset


def _confirmed(db, asset: Asset, kind: str, actor: str, at: datetime = NOW, tool: str | None = None) -> None:
    """Record a confirmation directly; the rules for making one are tested elsewhere."""
    db.add(AssetConfirmation(asset_id=asset.id, confirmed_at=at, kind=kind, actor=actor, tool=tool))
    db.commit()


class StatementCounter:
    """Counts the SQL statements the app runs while the block is open (tests/test_review_g4.py)."""

    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, params, context, executemany):
        # The branding and the category registry are read by every page; neither grows with rows.
        if "FROM app_settings" in statement or "FROM categories" in statement or "AS renewals_overdue" in statement:
            return
        self.statements.append(statement)


def _statements(app, client: TestClient, url: str, db) -> int:
    db.expire_all()
    with StatementCounter(app.state.engine) as counter:
        assert client.get(url).status_code == 200
    return len(counter.statements)


def _table_rows(root: HtmlElement, column: str) -> list[dict[str, HtmlElement]]:
    """Keep cell elements for links, badges and forms, including tables with no row links."""
    table = one([t for t in root.iter("table")
                 if column in [text(th) for th in t.xpath("./thead/tr/th[@scope='col']")]], f"table with {column}")
    headers = [text(th) for th in table.xpath("./thead/tr/th[@scope='col']")]
    assert len(headers) == len(set(headers)), headers
    # DDR-018: skip the phone-only card cells, which have no heading.
    return [dict(zip(headers, [c for c in row.findall("td") if not {"card-chip", "card-summary"} & set(c.classes)], strict=True))
            for row in table.xpath("./tbody/tr")]


def _asset_row(rows, asset):
    url = f"/assets/{asset.id}"
    matches = [row for row in rows if row["Asset"].xpath(".//a[@href=$url]", url=url)]
    assert len(matches) == 1, url
    link = one(matches[0]["Asset"].xpath(".//a[@href=$url]", url=url), url)
    assert text(link) == asset.asset_tag
    return matches[0]


def _assert_status(row, label, tone):
    cell = row["Status"]
    badge = one([node for node in cell.xpath(".//*") if "badge" in node.classes], "status badge")
    assert text(cell) == text(badge) == label
    assert set(badge.classes) == {"badge", tone}


def _post_form(root, action, button):
    form = one(root.xpath(".//form[@method='post' and @action=$url]", url=action), action)
    submit = one(form.xpath(".//button[@type='submit']"), f"submit button for {action}")
    assert text(submit) == button
    return form


def _assert_team_viewer_forms(page, path):
    forms = [form for form in document_fromstring(page).iter("form") if form.get("action", "").startswith("/teams")]
    assert any(form.get("method") == "get" and form.get("action") == path for form in forms)
    assert not any(form.get("method", "").lower() == "post" for form in forms)


def _assert_label(form, control, label):
    assert control.get("id")
    assert text(one(form.xpath(".//label[@for=$id]", id=control.get("id")), label)) == label


# ------------------------------------------------------------------ My assets
def test_my_assets_lists_personal_and_team_assets_due_first(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    team = _team(db, "IT Ops", kim)
    team_asset = make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use")
    _due(team_asset)
    personal = make_asset(name="Kim laptop", owner_id=kim.id, lifecycle_stage="in_use")
    personal.next_review = _days(10)
    monitor = make_asset(name="Kim monitor", owner_id=kim.id, lifecycle_stage="in_use", next_review=_days(200))
    make_asset(name="Scrapped laptop", owner_id=kim.id, lifecycle_stage="retired")
    db.commit()

    body = _sign_in(app, kim).get("/my-assets").text
    doc = document_fromstring(body)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "My items"  # 2.20.0: renamed
    assert "Assets you own, yourself or through a team. Confirm each one you still hold when it falls due." in body
    assert "Your teams: IT Ops." in body
    order = [body.index(tag) for tag in (team_asset.asset_tag, personal.asset_tag)]
    assert order == sorted(order), "due assets come before the ones confirmed well ahead"
    assert "Firewall" in body and "Kim laptop" in body
    assert "Scrapped laptop" not in body
    assert "Yourself" in body and "IT Ops" in body
    rows = _table_rows(doc, "Last confirmed")
    _assert_status(_asset_row(rows, team_asset), "Due", "warn")
    _assert_status(_asset_row(rows, personal), "Due soon", "warn")
    _assert_status(_asset_row(rows, monitor), "Confirmed", "ok")
    assert "Due soon means within 30 days. Your organisation sets how often each asset is confirmed." in body


def test_my_assets_hides_assets_of_people_and_teams_you_are_not_in(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    _user(db, "sam@example.test")
    _team(db, "Facilities")
    mine = _due(make_asset(name="Firewall", owner_group="Facilities", lifecycle_stage="in_use"))
    _due(make_asset(name="Sam laptop", owner_id=db.query(User).filter_by(email="sam@example.test").one().id,
                    lifecycle_stage="in_use"))
    db.commit()
    body = _sign_in(app, kim).get("/my-assets").text
    assert "You do not own any active assets." in body
    assert "When an asset names you, or a team you are in, as its owner, it appears here." in body
    assert mine.asset_tag not in body
    assert "Sam laptop" not in body


def test_my_assets_empty_state_for_someone_with_nothing(app, db):
    kim = _user(db, "none@example.test")
    body = _sign_in(app, kim).get("/my-assets").text
    assert "You do not own any active assets." in body
    assert "Your teams:" not in body
    assert "Confirm all due" not in body


def test_my_assets_shows_now_never_and_the_confirm_forms(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    team = _team(db, "IT Ops", kim)
    no_dates = make_asset(name="No dates yet", owner_id=kim.id, lifecycle_stage="in_use")
    _due(make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    body = _sign_in(app, kim).get("/my-assets").text
    assert "Confirm all due (2)" in body
    doc = document_fromstring(body)
    bulk = _post_form(doc, "/my-assets/confirm-all", "Confirm all due (2)")
    assert 'data-confirm="Confirm that you still hold every asset that is due?"' in body
    assert bulk.get("data-confirm") == "Confirm that you still hold every asset that is due?"
    row = _asset_row(_table_rows(doc, "Last confirmed"), no_dates)
    _post_form(row["Actions"], f"/assets/{no_dates.id}/review?next=/my-assets", "Confirm")
    assert text(row["Last confirmed"]) == "Never"
    assert text(row["Next due"]) == "Now"


def test_my_assets_no_confirm_control_when_everything_is_confirmed(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    make_asset(name="Signed for", owner_id=kim.id, lifecycle_stage="in_use",
               last_reviewed=_days(-10), next_review=_days(100))
    body = _sign_in(app, kim).get("/my-assets").text
    assert "Confirm all due" not in body
    assert all(text(button) != "Confirm" for button in document_fromstring(body).iter("button"))
    assert "/review" not in body


def test_confirm_all_from_my_assets_marks_every_due_asset(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    team = _team(db, "IT Ops", kim)
    personal = _due(make_asset(name="One", owner_id=kim.id, lifecycle_stage="in_use"))
    team_asset = _due(make_asset(name="Two", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, kim)
    response = _post(client, "/my-assets/confirm-all")
    assert response.status_code == 303
    assert response.headers["location"] == "/my-assets"
    db.expire_all()
    expected = cf.add_months(today_utc(), 12)
    assert db.get(Asset, personal.id).next_review == expected
    assert db.get(Asset, team_asset.id).next_review == expected
    assert db.query(AssetConfirmation).filter(AssetConfirmation.kind == "owner").count() == 2
    assert "2 assets confirmed." in client.get("/my-assets").text


# ------------------------------------------------------------------ the teams list
def test_teams_list_shows_source_members_and_assets(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    hand = _team(db, "Front Desk", kim)
    _team(db, "IT Ops", source="entra")
    _team(db, "Empty", source="csv")
    _team(db, "Finance", source="existing")
    _due(make_asset(name="Switch", owner_group="IT Ops", lifecycle_stage="in_use"))
    _due(make_asset(name="Desk phone", owner_group="Front Desk", lifecycle_stage="in_use"))
    db.commit()
    body = _sign_in(app, kim).get("/teams").text
    doc = document_fromstring(body)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "Teams"
    rows = _table_rows(doc, "Team")
    links = [link for row in rows for link in row["Team"].xpath(".//a[@href=$url]", url=f"/teams/{hand.id}")]
    assert text(one(links, "team link")) == "Front Desk"
    assert "Added by hand" in body
    assert "Entra department" in body
    assert "CSV import" in body
    assert "From an owner group already in use" in body
    assert "An asset belongs to a team when its Owner team field names it." in body
    assert "Members of a team can confirm the team's assets on My items." in body
    assert ("To import teams, open Settings. Under People and access, choose People and sign-in, then People import."
            in body)


def test_teams_list_has_no_change_forms_for_a_viewer(app, db):
    kim = _user(db, "kim@example.test")
    _team(db, "IT Ops", kim)
    page = _sign_in(app, kim).get("/teams")
    assert page.status_code == 200
    _assert_team_viewer_forms(page.text, "/teams")


def test_teams_list_has_the_new_team_form_for_an_editor(app, db):
    dana = _user(db, "dana@example.test", role="editor")
    page = _sign_in(app, dana).get("/teams")
    form = _post_form(document_fromstring(page.text), "/teams/new", "Add team")
    field = one(form.xpath(".//input[@name='name']"), "team name")
    _assert_label(form, field, "Team name")


def test_teams_list_when_there_are_no_teams(app, db):
    kim = _user(db, "kim@example.test")
    assert "No teams yet." in _sign_in(app, kim).get("/teams").text


# ------------------------------------------------------------------ one team
def test_team_page_shows_members_and_the_asset_count(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops", kim)
    assert teams.add_member(db, team, dana, ACTOR, source="csv") is True
    db.commit()
    _due(make_asset(name="Firewall", owner_group="  it ops  ", lifecycle_stage="in_use"))
    db.commit()
    page = _sign_in(app, dana).get(f"/teams/{team.id}")
    assert page.status_code == 200
    doc = document_fromstring(page.text)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "IT Ops"
    assert "Added by hand" in page.text
    assert "kim@example.test" in page.text and "dana@example.test" in page.text
    members = _table_rows(doc, "How they joined")
    assert [text(row["How they joined"]) for row in members if text(row["Email"]) == kim.email] == ["By hand"]
    dana_rows = [row for row in members if text(row["Email"]) == dana.email]
    assert [text(row["How they joined"]) for row in dana_rows] == ["CSV import"]
    details = one([h for h in doc.iter("h2") if text(h) == "Details"], "team details").getparent()
    assets = one([dt for dt in details.iter("dt") if text(dt) == "Assets"], "asset count")
    assert text(one(assets.xpath("following-sibling::*[1][self::dd]"), "asset value")) == (
        "1 asset names this team as its owner.")
    _post_form(dana_rows[0]["Actions"], f"/teams/{team.id}/members/{dana.id}/delete", "Remove")
    heading = one([h for h in doc.iter("h3") if text(h) == "Add a member"], "member heading")
    form = _post_form(heading.getparent(), f"/teams/{team.id}/members", "Add member")
    people = one(form.xpath(".//select[@name='user_id']"), "member picker")
    _assert_label(form, people, "Person")
    assert any(text(o) == "Kim Example" for o in people.iter("option")) or "kim@example.test" in page.text
    _post_form(doc, f"/teams/{team.id}/rename", "Rename")
    _post_form(doc, f"/teams/{team.id}/delete", "Delete team")


def test_team_page_notes_that_an_entra_member_comes_back(app, db):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    team, errors = teams.create(db, "IT Ops", ACTOR, source="entra")
    assert errors == []
    teams.add_member(db, team, kim, ACTOR, source="entra")
    teams.add_member(db, team, dana, ACTOR, source="manual")
    db.commit()
    body = _sign_in(app, dana).get(f"/teams/{team.id}").text
    members = _table_rows(document_fromstring(body), "How they joined")
    source = one([row["How they joined"] for row in members if text(row["Email"]) == kim.email], "Kim's source")
    note = "The next Entra import adds them back while their department says so."
    assert text(source).endswith(note)
    assert text(source).removesuffix(note).strip() == "Entra import"
    assert body.count("The next Entra import adds them back while their department says so.") == 1
    assert "Renaming moves the team's assets with it." in body


def test_viewer_sees_a_team_but_no_change_forms(app, db):
    kim = _user(db, "kim@example.test")
    team = _team(db, "IT Ops", kim)
    page = _sign_in(app, kim).get(f"/teams/{team.id}")
    assert page.status_code == 200
    assert "kim@example.test" in page.text
    _assert_team_viewer_forms(page.text, f"/teams/{team.id}")


def test_editor_adds_and_removes_a_member(app, db):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops")
    client = _sign_in(app, dana)
    added = _post(client, f"/teams/{team.id}/members", user_id=str(kim.id))
    assert added.status_code == 303
    assert added.headers["location"] == f"/teams/{team.id}"
    assert db.query(TeamMember).filter_by(team_id=team.id, user_id=kim.id).count() == 1
    assert f"{kim.email} added to {team.name}." in client.get(f"/teams/{team.id}").text

    again = _post(client, f"/teams/{team.id}/members", user_id=str(kim.id))
    assert again.status_code == 303
    assert f"{kim.email} is already a member." in client.get(f"/teams/{team.id}").text

    removed = _post(client, f"/teams/{team.id}/members/{kim.id}/delete")
    assert removed.status_code == 303
    assert db.query(TeamMember).filter_by(team_id=team.id, user_id=kim.id).count() == 0
    assert f"{kim.email} removed from {team.name}." in client.get(f"/teams/{team.id}").text


def test_add_member_refuses_an_inactive_or_unknown_person(app, db):
    dana = _user(db, "dana@example.test", role="editor")
    gone = _user(db, "gone@example.test", is_active=False)
    team = _team(db, "IT Ops")
    client = _sign_in(app, dana)
    for user_id in (str(gone.id), "999999", "not a number"):
        assert _post(client, f"/teams/{team.id}/members", user_id=user_id).status_code == 303
        assert "Choose a person from the list." in client.get(f"/teams/{team.id}").text
    assert db.query(TeamMember).filter_by(team_id=team.id).count() == 0


def test_viewer_cannot_change_anything_about_a_team(app, db):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops", dana)
    viewer = _sign_in(app, kim)
    for url, data in (
        ("/teams/new", {"name": "Sneaky"}),
        (f"/teams/{team.id}/members", {"user_id": str(kim.id)}),
        (f"/teams/{team.id}/members/{dana.id}/delete", {}),
        (f"/teams/{team.id}/rename", {"name": "Renamed"}),
        (f"/teams/{team.id}/delete", {}),
    ):
        assert _post(viewer, url, **data).status_code == 403, url
    db.expire_all()
    assert teams.find(db, "Sneaky") is None
    assert db.get(Team, team.id).name == "IT Ops"
    assert db.query(TeamMember).filter_by(team_id=team.id).count() == 1


def test_editor_adds_a_team_and_duplicate_or_blank_names_are_refused(app, db):
    dana = _user(db, "dana@example.test", role="editor")
    _team(db, "IT Ops")
    client = _sign_in(app, dana)

    added = _post(client, "/teams/new", name="Service Desk")
    assert added.status_code == 303
    team = teams.find(db, "Service Desk")
    assert team is not None and team.source == "manual"
    assert added.headers["location"] == f"/teams/{team.id}"
    assert "Team Service Desk added." in client.get(f"/teams/{team.id}").text

    clash = _post(client, "/teams/new", name=" it ops ")
    assert clash.status_code == 303 and clash.headers["location"] == "/teams"
    assert "There is already a team called IT Ops." in client.get("/teams").text

    blank = _post(client, "/teams/new", name="   ")
    assert blank.status_code == 303
    assert "Team name is required." in client.get("/teams").text


def test_rename_moves_the_team_assets(app, db, make_asset):
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops")
    asset = _due(make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, dana)
    response = _post(client, f"/teams/{team.id}/rename", name="Networks")
    assert response.status_code == 303
    assert response.headers["location"] == f"/teams/{team.id}"
    db.expire_all()
    assert db.get(Team, team.id).name == "Networks"
    assert db.get(Asset, asset.id).owner_group == "Networks"
    assert "Team Networks renamed." in client.get(f"/teams/{team.id}").text


def test_rename_to_another_team_name_is_refused(app, db):
    dana = _user(db, "dana@example.test", role="editor")
    _team(db, "Networks")
    team = _team(db, "IT Ops")
    client = _sign_in(app, dana)
    assert _post(client, f"/teams/{team.id}/rename", name="Networks").status_code == 303
    assert "There is already a team called Networks." in client.get(f"/teams/{team.id}").text
    assert db.get(Team, team.id).name == "IT Ops"


def test_delete_is_refused_while_the_team_owns_assets_then_allowed(app, db, make_asset):
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops", dana)
    team_id = team.id
    asset = _due(make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, dana)

    refused = _post(client, f"/teams/{team_id}/delete")
    assert refused.status_code == 303
    assert refused.headers["location"] == f"/teams/{team_id}"
    assert "still owns 1 assets. Give them another owner first." in client.get(f"/teams/{team_id}").text
    db.expire_all()
    assert db.get(Team, team_id) is not None

    asset.owner_group = "Front Desk"
    db.commit()
    deleted = _post(client, f"/teams/{team_id}/delete")
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/teams"
    assert db.query(Team).filter(Team.id == team_id).count() == 0
    assert db.query(TeamMember).filter(TeamMember.team_id == team_id).count() == 0
    assert "Team IT Ops deleted." in client.get("/teams").text


def test_unknown_team_and_member_ids_are_404(app, db):
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops")
    client = _sign_in(app, dana)
    assert client.get("/teams/999999").status_code == 404
    for url in ("/teams/999999/members", "/teams/999999/rename", "/teams/999999/delete",
                "/teams/999999/members/1/delete"):
        assert _post(client, url, name="x", user_id="1").status_code == 404, url
    # a person who is not a member is a flash, not a 404 (the team exists)
    assert _post(client, f"/teams/{team.id}/members/999999/delete").status_code == 303
    assert "not a member of this team" in client.get(f"/teams/{team.id}").text


def test_the_pages_need_a_signed_in_person(app, db, client):
    for url in ("/teams", "/teams/1", "/my-assets", "/reports/confirmations", "/reports/confirmations.csv"):
        response = client.get(url)
        assert response.status_code in (302, 303, 307), url
        assert "/login" in response.headers["location"], url


# ------------------------------------------------------------------ the report
def _report_data(app, db, make_asset):
    """Five assets owned by one person and one team, covering every status and last confirmation."""
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    team = _team(db, "IT Ops")
    never = _due(make_asset(name="Kim laptop", owner_id=kim.id, lifecycle_stage="in_use"))
    mine = _due(make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use"))
    soon = make_asset(name="Router", owner_id=kim.id, lifecycle_stage="in_use", next_review=_days(10))
    auto = _due(make_asset(name="Server", owner_group="IT Ops", lifecycle_stage="in_use"))
    done = make_asset(name="Signed for", owner_id=kim.id, lifecycle_stage="in_use", next_review=_days(200))
    db.commit()
    _confirmed(db, mine, "owner", kim.email)
    _confirmed(db, soon, "editor", dana.email)
    _confirmed(db, auto, "automatic", "owner-confirmations", tool="intune")
    _confirmed(db, done, "owner", kim.email)
    return {"kim": kim, "dana": dana, "team": team, "never": never, "mine": mine,
            "soon": soon, "auto": auto, "done": done}


def test_report_shows_status_owner_and_each_last_confirmation(app, db, make_asset, admin_client):
    rows = _report_data(app, db, make_asset)
    page = admin_client.get("/reports/confirmations")
    assert page.status_code == 200
    body = page.text
    doc = document_fromstring(body)
    assert text(one(doc.xpath("//main//h1"), "page heading")) == "Owner confirmations"
    assert ("Every active asset with an owner, whether its owner has confirmed they still hold it, "
            "and how. Automatic confirmations, where a connector saw the asset, are shown apart from people's.") in body
    for tag in (rows["never"].asset_tag, rows["mine"].asset_tag, rows["soon"].asset_tag,
                rows["auto"].asset_tag, rows["done"].asset_tag):
        assert tag in body
    assert f"{fmt_date(NOW)} by kim@example.test" in body
    assert f"{fmt_date(NOW)} by dana@example.test (editor, not the owner)" in body
    assert f"{fmt_date(NOW)}, automatically: seen by Intune" in body
    never = _asset_row(_table_rows(doc, "Last confirmation"), rows["never"])
    assert text(never["Last confirmation"]) == "Never"
    assert "Team: IT Ops" in body
    assert "(team, no members)" in body


def test_report_tabs_counts_and_status_filter(app, db, make_asset, admin_client):
    _report_data(app, db, make_asset)
    page = admin_client.get("/reports/confirmations")
    doc = document_fromstring(page.text)
    tabs = one([node for node in doc.xpath("//main//*") if "tabs" in node.classes
                and node.xpath(".//a[@href='/reports/confirmations?status=due']")], "status tabs")
    assert [(text(link), link.get("href")) for link in tabs.iter("a")] == [
        ("All (5)", "/reports/confirmations?all=1"),
        ("Due (3)", "/reports/confirmations?status=due"),
        ("Due soon (1)", "/reports/confirmations?status=due_soon"),
        ("Confirmed (1)", "/reports/confirmations?status=confirmed"),
    ]

    due = admin_client.get("/reports/confirmations?status=due")
    assert due.status_code == 200
    assert "Kim laptop" in due.text and "Router" not in due.text

    soon = admin_client.get("/reports/confirmations?status=due_soon")
    assert "Router" in soon.text and "Kim laptop" not in soon.text

    confirmed = admin_client.get("/reports/confirmations?status=confirmed")
    assert "Signed for" in confirmed.text and "Router" not in confirmed.text


def test_report_pauses_on_an_unknown_status(admin_client, app, db, make_asset):
    _report_data(app, db, make_asset)
    for suffix in ("", ".csv"):
        page = admin_client.get(f"/reports/confirmations{suffix}?status=bogus")
        assert page.status_code == 400
        assert "Kim laptop" not in page.text


def test_report_summary_is_per_owner(app, db, make_asset, admin_client):
    _report_data(app, db, make_asset)
    body = admin_client.get("/reports/confirmations").text
    doc = document_fromstring(body)
    heading = one([h for h in doc.xpath("//main//h2") if text(h) == "By owner"], "owner summary")
    rows = _table_rows(heading.getparent(), "Confirmed by people")
    assert [text(row["Owner"]) for row in rows] == ["Team: IT Ops", "Kim"]
    team = {name: text(cell) for name, cell in rows[0].items()}
    assert team["Assets"] == team["Due"] == "2"
    for column in ("Confirmed by people", "Confirmed automatically"):
        assert team.get(column) == "0", column
    assert list(team.values()).count("0") == 2


def test_report_csv_download(admin_client, app, db, make_asset):
    rows = _report_data(app, db, make_asset)
    response = admin_client.get("/reports/confirmations.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert f'filename="confirmations-{today_utc().isoformat()}.csv"' in response.headers["content-disposition"]
    lines = list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))
    assert lines[0] == ["asset_tag", "name", "owner", "owner_type", "status", "next_due",
                        "last_confirmed", "confirmed_by", "how"]
    assert len(lines) == 6
    by_tag = {row[0]: row for row in lines[1:]}
    assert by_tag[rows["never"].asset_tag][2:5] == ["Kim", "person", "due"]
    assert by_tag[rows["never"].asset_tag][6:] == ["", "", ""]
    assert by_tag[rows["mine"].asset_tag][2:5] == ["IT Ops", "team", "due"]
    assert by_tag[rows["mine"].asset_tag][8] == "Owner"
    assert by_tag[rows["soon"].asset_tag][8] == "Editor, not the owner"
    assert by_tag[rows["auto"].asset_tag][8] == "Automatic (seen by a tool)"
    assert by_tag[rows["auto"].asset_tag][7] == "owner-confirmations"

    due_soon_csv = admin_client.get("/reports/confirmations.csv?status=due_soon").text
    assert len(list(csv.reader(io.StringIO(due_soon_csv)))) == 2
    assert "Router" in due_soon_csv and "Kim laptop" not in due_soon_csv

    page = admin_client.get("/reports/confirmations").text
    due_page = admin_client.get("/reports/confirmations?status=due").text
    for body, url in ((page, "/reports/confirmations.csv"), (due_page, "/reports/confirmations.csv?status=due")):
        links = document_fromstring(body).xpath("//main//a[@href=$url]", url=url)
        assert any(text(link) == "Download CSV" for link in links), url


@pytest.mark.parametrize("zone", ["UTC0", "GMT0BST,M3.5.0/1,M10.5.0"], ids=["UTC", "London"])
@pytest.mark.parametrize("instant, day", [
    ("2026-06-30T22:59:59", "2026-06-30"),
    ("2026-06-30T23:00:01", "2026-06-30"),  # just after midnight in London, still the day before in UTC
    ("2026-06-30T23:59:59", "2026-06-30"),
    ("2026-07-01T00:00:01", "2026-07-01"),
])
def test_report_csv_uses_the_utc_day_whatever_the_machines_time_zone(
        app, db, make_asset, admin_client, monkeypatch, request, zone, instant, day):
    """#756: the file name, the fixture and the due dates agree on either side of midnight."""
    now = datetime.fromisoformat(instant).replace(tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.astimezone().replace(tzinfo=None)

    request.addfinalizer(time.tzset)  # runs after monkeypatch has put TZ back
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    monkeypatch.setattr(common, "datetime", Clock)
    assert Clock.now().hour == (now.hour + (zone != "UTC0")) % 24, "the machine's zone is not in use"

    due = make_asset(name="Due today", owner_group="IT Ops", lifecycle_stage="in_use", next_review=date.fromisoformat(day))
    soon = make_asset(name="Due tomorrow", owner_group="IT Ops", lifecycle_stage="in_use", next_review=_days(1))
    response = admin_client.get("/reports/confirmations.csv")
    assert f'filename="confirmations-{day}.csv"' in response.headers["content-disposition"]
    rows = {row["asset_tag"]: row for row in csv.DictReader(io.StringIO(response.text.lstrip("\ufeff")))}
    assert (rows[due.asset_tag]["status"], rows[due.asset_tag]["next_due"]) == ("due", day)
    assert rows[soon.asset_tag]["status"] == "due_soon"


def test_pages_escape_a_script_in_a_team_or_asset_name(app, db, make_asset, admin_client):
    evil_team = _team(db, EVIL)
    _due(make_asset(name=EVIL, owner_group=EVIL, lifecycle_stage="in_use"))
    db.commit()
    for url in ("/reports/confirmations", "/teams", f"/teams/{evil_team.id}"):
        body = admin_client.get(url).text
        assert "alert(1)" in body, url
        assert "<script>alert(1)</script>" not in body, url
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body, url
    csv_body = admin_client.get("/reports/confirmations.csv").text
    assert EVIL in csv_body and csv_body.count(EVIL) >= 2


# ------------------------------------------------------------------ the asset page card
def test_asset_page_card_shows_the_confirm_button_to_those_who_may(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    sam = _user(db, "sam@example.test")
    _team(db, "IT Ops", kim)
    personal = _due(make_asset(name="Kim laptop", owner_id=kim.id, lifecycle_stage="in_use"))
    team_asset = _due(make_asset(name="Firewall", owner_group="IT Ops", lifecycle_stage="in_use"))
    other = _due(make_asset(name="Sam laptop", owner_id=sam.id, lifecycle_stage="in_use"))
    db.commit()

    owner = _sign_in(app, kim).get(f"/assets/{personal.id}").text
    assert "Owner confirmation" in owner
    assert "Confirm still held" in owner
    assert "You are not the owner" not in owner

    member = _sign_in(app, kim).get(f"/assets/{team_asset.id}").text
    assert "Confirm still held" in member

    editor = _sign_in(app, dana).get(f"/assets/{team_asset.id}").text
    assert "Confirm still held" in editor
    assert "You are not the owner, so this is recorded as an editor's confirmation." in editor

    outsider = _sign_in(app, sam).get(f"/assets/{personal.id}").text
    assert "Confirm still held" not in outsider
    assert "Only the owner, a member of the owning team or an editor can confirm this asset." in outsider


def test_asset_page_lists_recent_confirmations(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    dana = _user(db, "dana@example.test", role="editor")
    asset = _due(make_asset(name="Kim laptop", owner_id=kim.id, lifecycle_stage="in_use"))
    db.commit()
    _confirmed(db, asset, "owner", kim.email)
    _confirmed(db, asset, "automatic", "owner-confirmations", at=NOW + timedelta(hours=2), tool="intune")
    body = _sign_in(app, kim).get(f"/assets/{asset.id}").text
    assert "Recent confirmations" in body
    assert f"{fmt_date(NOW + timedelta(hours=2))}: automatically, seen by intune" in body
    assert f"{fmt_date(NOW)}: kim@example.test" in body


def test_confirm_from_my_assets_returns_there(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    asset = _due(make_asset(name="Kim laptop", owner_id=kim.id, lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, kim)
    response = _post(client, f"/assets/{asset.id}/review?next=/my-assets")
    assert response.status_code == 303
    assert response.headers["location"] == "/my-assets"
    db.expire_all()
    assert db.get(Asset, asset.id).next_review == cf.add_months(today_utc(), 12)
    body = client.get("/my-assets").text
    assert f"{asset.asset_tag} confirmed. Next confirmation due" in body
    rows = _table_rows(document_fromstring(body), "Last confirmed")
    _assert_status(_asset_row(rows, asset), "Confirmed", "ok")


# ------------------------------------------------------------------ fixed number of statements
def test_my_assets_statement_count_does_not_grow_with_assets(app, db, make_asset):
    kim = _user(db, "kim@example.test")
    _team(db, "IT Ops", kim)
    _due(make_asset(name="First", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, kim)
    before = _statements(app, client, "/my-assets", db)
    for number in range(20):
        _due(make_asset(name=f"More {number}", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    after = _statements(app, client, "/my-assets", db)
    assert after == before, (before, after)


def test_report_statement_count_does_not_grow_with_assets(app, db, make_asset):
    _user(db, "kim@example.test")
    _team(db, "IT Ops", db.query(User).filter_by(email="kim@example.test").one())
    _due(make_asset(name="First", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    client = _sign_in(app, db.query(User).filter_by(email="kim@example.test").one())
    before = _statements(app, client, "/reports/confirmations", db)
    for number in range(20):
        _due(make_asset(name=f"More {number}", owner_group="IT Ops", lifecycle_stage="in_use"))
    db.commit()
    after = _statements(app, client, "/reports/confirmations", db)
    assert after == before, (before, after)


def test_report_csv_neutralises_formulas(client, db, make_asset):
    """Review fix: the first version wrote cells with csv.writer, so "=HYPERLINK(...)" reached Excel as a formula."""
    viewer = User(email="csvviewer@example.test", display_name="Csv Viewer", role="viewer", is_active=True)
    db.add(viewer)
    db.commit()
    make_asset(name="=HYPERLINK(\"https://evil.example\")", owner_group="Team")
    client.post(f"/test/sign-in/{viewer.id}")
    body = client.get("/reports/confirmations.csv").text
    assert "=HYPERLINK" not in body.replace("'=HYPERLINK", "")
    assert body.startswith("\ufeffasset_tag,")
