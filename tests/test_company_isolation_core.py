"""Two companies in one Core register (#1008, S-H1 to S-H4 and S-M1 to S-M4).

Company A is the register's first company, company B a second one. Everything of B's is named "Zzb...". Each test acts
through the real routes as a person of company A and asserts that nothing of B's is shown, changed or confirmed to
exist, and that B's own people (or A's own records) still work, so a guard that refuses everyone fails too.
"""
from __future__ import annotations

import html
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app.collaboration.services import comments, confirmations, notifications, records, service_desk
from app.collaboration.services.comments import CommentError
from app.models import (
    AssetConfirmation, AuditEvent, Comment, Contract, LicenceProduct, Location, Notification, RecordFollow,
    ServiceAccount, ServiceRequest, StockTake, StockTakeItem, Team, TeamMember, User, issue_token,
)
from app.platform.services import audit, companies, site
from app.register.services import filter_values, labels, search, stocktake
from app.register.services.search_scope import LEVEL_OWN, LEVEL_REGISTER, SearchScope, scope_for
from tests import paid_rows

pytestmark = pytest.mark.usefixtures("modules_on")

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
FORGED = "evil.example.test"
ADDRESS = "https://register.example.test"
ROLES = ("viewer", "editor", "admin")


def _person(db, name, role, company, **kw):
    user = User(email=f"{name.lower().replace(' ', '.')}@example.test", display_name=name, role=role,
                company_id=company.id, is_active=True, **kw)
    db.add(user)
    db.commit()
    return user


def _add(db, row):
    db.add(row)
    db.commit()
    return row


class World:
    pass


@pytest.fixture()
def world(app, db, make_asset):
    w = World()
    w.a = companies.first_company(db)
    w.b = paid_rows.create_company(db, "Bravo", "tests")
    db.commit()
    paid_rows.add_tenant(db, w.a, TENANT_A, "tests")
    paid_rows.add_tenant(db, w.b, TENANT_B, "tests")
    db.commit()
    w.people = {role: _person(db, f"Alpha {role}", role, w.a) for role in ("staff", *ROLES)}
    w.theirs = {role: _person(db, f"Zzb{role}", role, w.b) for role in ("staff", *ROLES)}
    w.office = _add(db, Location(name="Shared office"))
    w.own = make_asset(name="Alpha laptop", company_id=w.a.id, location_id=w.office.id)
    w.asset = make_asset(name="Zzbasset", company_id=w.b.id, location_id=w.office.id, owner_group="Zzbteam")
    w.licence = _add(db, LicenceProduct(tenant_id=TENANT_B, sku_id="s1", product_name="Zzblicence", notes="Zzbnotes"))
    w.own_licence = _add(db, LicenceProduct(tenant_id=TENANT_A, sku_id="s2", product_name="Alpha licence"))
    w.team = _team(db, "Zzbteam", w.theirs["staff"], w.theirs["editor"])
    w.team.notes, w.team.description, w.team.notes_company_id = "Zzbteamnotes", "Zzbteamwords", w.b.id
    w.own_team = _team(db, "Alpha team", w.people["editor"], w.people["staff"])
    w.shared = _team(db, "Shared team", w.people["editor"], w.people["staff"], w.theirs["editor"], w.theirs["staff"])
    db.commit()

    def client(user, base_url="http://testserver"):
        c = TestClient(app, base_url=base_url, follow_redirects=False)
        c.csrf = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
        return c

    w.client = client
    return w


def _team(db, name, *members):
    team = _add(db, Team(name=name, name_key=name.lower()))
    for person in members:
        _add(db, TeamMember(team_id=team.id, user_id=person.id))
    return team


def _post(client, path, **data):
    return client.post(path, data={"csrf_token": client.csrf, **data})


def _flash(client, path="/assets"):
    """The message waiting for the person, as the next page shows it."""
    return html.unescape(client.get(path).text)


@pytest.fixture()
def printed(monkeypatch):
    """What each PDF would hold, without drawing it."""
    seen = []
    monkeypatch.setattr(labels, "pdf", lambda items, preset, start=1: seen.append(
        (items, labels.sheet_html(items, preset, start))) or b"%PDF-1.4")
    return seen


# ------------------------------------------------------------------ 3.1 S-H1: labels for a location

@pytest.mark.parametrize("role", ROLES)
def test_location_labels_print_only_the_viewers_company(world, printed, role):
    client = world.client(world.people[role])
    for choice in (f"location={world.office.id}", "query=" + "location%3D" + str(world.office.id), "query=q%3Da"):
        page = client.get(f"/labels?{choice}").text
        assert "1 label<" in page, choice
        assert client.get(f"/labels/preview.pdf?{choice}").status_code == 200
        assert [i.tag for i in printed[-1][0]] == [world.own.asset_tag], choice
    assert _post(client, "/labels.pdf", location=str(world.office.id)).status_code == 200
    assert [i.tag for i in printed[-1][0]] == [world.own.asset_tag]


def test_the_other_company_prints_its_own_location_labels(world, printed):
    client = world.client(world.theirs["viewer"])
    assert client.get(f"/labels/preview.pdf?location={world.office.id}").status_code == 200
    assert [i.tag for i in printed[-1][0]] == [world.asset.asset_tag]


def test_a_location_offers_labels_only_for_the_viewers_own_assets(db, world):
    """The link itself said that another company holds something there."""
    theirs = _add(db, Location(name="Zzbplace"))
    world.asset.location_id = theirs.id
    db.commit()
    ours = world.client(world.people["viewer"]).get("/locations").text
    assert f"/labels?location={world.office.id}" in ours and f"/labels?location={theirs.id}" not in ours
    assert f"/labels?location={theirs.id}" in world.client(world.theirs["viewer"]).get("/locations").text


# ------------------------------------------------------------------ 3.2 S-H2: no company, no records

def _token(db, account_company, name="feed"):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    account = _add(db, ServiceAccount(name=name, role="viewer", company_id=account_company, created_by=admin.id))
    _row, raw = issue_token(db, name, admin, ("read",), 90, service_account=account)
    db.commit()
    return {"Authorization": f"Bearer {raw}"}


def test_an_unallocated_service_account_reads_nothing(client, db, world, make_contract):
    make_contract(name="Zzbcontract", company_id=world.b.id)
    make_contract(name="Alpha contract", company_id=world.a.id)
    nobody = _token(db, None)
    listed = client.get("/api/v1/assets", headers=nobody).json()
    assert listed["total"] == 0 and listed["items"] == []
    summary = client.get("/api/v1/summary", headers=nobody).json()
    counts = [v for v in summary.values() if isinstance(v, (int, float))]
    assert counts and not any(counts), summary
    assert not any(row[-1] for key in ("by_category", "by_stage", "by_classification") for row in summary[key])
    assert client.get(f"/api/v1/assets/{world.own.id}", headers=nobody).status_code == 404
    contracts = client.get("/api/v1/contracts", headers=nobody)
    assert "Zzb" not in contracts.text and "Alpha contract" not in contracts.text

    ours = client.get("/api/v1/assets", headers=_token(db, world.a.id, "allocated")).json()
    assert [row["asset_tag"] for row in ours["items"]] == [world.own.asset_tag]


def test_an_unallocated_service_account_reads_nothing_with_one_company_either(client, db, make_asset):
    make_asset(name="Only laptop")
    assert client.get("/api/v1/assets", headers=_token(db, None)).json()["total"] == 0


def test_a_scope_with_no_company_finds_nothing_unless_it_says_every_company(db, world):
    from app.models import Asset

    staff = world.people["staff"]
    world.own.assigned_user_id = staff.id
    db.commit()
    for scope in (SearchScope(LEVEL_REGISTER, 1, "admin"), SearchScope(LEVEL_OWN, staff.id, "staff")):
        assert db.query(Asset).filter(scope.asset_clause()).all() == []
        held = ("asset", "person", "contract")  # teams, suppliers and locations are shared
        assert not search.run(db, scope, "zzb", held).groups and not search.run(db, scope, "alpha", held).groups
    own = SearchScope(LEVEL_OWN, staff.id, "staff", company_id=world.a.id)
    assert db.query(Asset).filter(own.asset_clause()).all() == [world.own]
    everything = SearchScope(LEVEL_REGISTER, role="admin", every_company=True)
    assert db.query(Asset).filter(everything.asset_clause()).count() == 2
    assert not any(scope_for(person).every_company for person in db.query(User))


# ------------------------------------------------------------------ 3.3 S-H3: licences and teams

@pytest.mark.parametrize("role", ROLES)
def test_another_companys_licence_and_team_are_out_of_reach(db, world, role):
    client = world.client(world.people[role])
    theirs = world.theirs["editor"]
    ids = {"licence_product": world.licence.id, "team": world.team.id}
    made = {kind: comments.add(db, theirs, kind, rid, "Zzbcomment").id for kind, rid in ids.items()}
    db.commit()
    for kind, rid in ids.items():
        base = f"/records/{kind}/{rid}"
        assert client.get(f"{base}/mentions?q=zzb").status_code == 404
        for action in ("follow", "unfollow"):
            assert _post(client, f"{base}/{action}").status_code == 404
        refused = _post(client, f"{base}/notes", notes="Taken", description="Taken")
        assert refused.status_code == (403 if role == "viewer" else 404)
        _post(client, f"{base}/comments", body="Planted")
        for action in ("edit", "delete", "resolve", "reopen", "pin", "unpin"):
            assert _post(client, f"/comments/{made[kind]}/{action}", body="Taken").status_code == 404, action
    db.expire_all()
    assert (world.licence.notes, world.team.notes, world.team.description) == ("Zzbnotes", "Zzbteamnotes", "Zzbteamwords")
    assert {c.body for c in db.query(Comment)} == {"Zzbcomment"}
    assert not db.query(RecordFollow).filter(RecordFollow.user_id == world.people[role].id).count()
    page = client.get(f"/teams/{world.team.id}").text
    assert not re.search("Zzbteamnotes|Zzbteamwords|Zzbcomment|Zzbeditor", page)


def test_own_licence_and_team_still_work(db, world):
    client, editor = world.client(world.people["editor"]), world.people["editor"]
    for kind, record in (("licence_product", world.own_licence), ("team", world.own_team)):
        base = f"/records/{kind}/{record.id}"
        assert [p["email"] for p in client.get(f"{base}/mentions?q=alpha admin").json()] == ["alpha.admin@example.test"]
        assert client.get(f"{base}/mentions?q=zzb").json() == []
        assert _post(client, f"{base}/notes", notes="Our words").status_code == 303
        assert _post(client, f"{base}/comments", body="Ours @alpha.admin@example.test").status_code == 303
    db.expire_all()
    assert world.own_licence.notes == world.own_team.notes == "Our words"
    assert db.query(Comment).filter(Comment.author_id == editor.id).count() == 2
    assert "Our words" in client.get(f"/teams/{world.own_team.id}").text
    assert world.client(world.theirs["editor"]).get(f"/records/licence_product/{world.licence.id}/mentions?q=zzbadmin").json()


def test_a_licence_of_an_unlisted_tenant_is_the_first_companys(db, world):
    """The licence page's own rule (listing_guard.tenant)."""
    loose = _add(db, LicenceProduct(tenant_id="33333333-3333-3333-3333-333333333333", sku_id="s3", product_name="Loose"))
    assert records.can_write(db, world.people["editor"], "licence_product", loose.id)
    assert not records.can_see(db, world.theirs["admin"], "licence_product", loose.id)


def test_a_shared_team_keeps_each_companys_discussion_apart(db, world):
    team, ours, theirs = world.shared, world.people["editor"], world.theirs["editor"]
    team.notes, team.description, team.notes_company_id = "Sharednotes", "Sharedwords", world.b.id
    foreign = comments.add(db, theirs, "team", team.id, "Zzbcomment").id
    comments.pin(db, theirs, foreign)
    db.commit()
    client = world.client(ours)
    base = f"/records/team/{team.id}"

    assert client.get(f"{base}/mentions?q=zzb").json() == []
    assert client.get(f"{base}/mentions?q=alpha").json()
    page = client.get(f"/teams/{team.id}").text
    assert "Zzbcomment" not in page and "Zzbeditor" not in page
    assert "Sharednotes" not in page and "Sharedwords" not in page
    assert _post(client, f"{base}/notes", notes="Taken").status_code == 404
    for action in ("edit", "delete", "resolve", "reopen", "pin", "unpin"):
        assert _post(world.client(world.people["admin"]), f"/comments/{foreign}/{action}", body="Taken").status_code == 404
    with pytest.raises(CommentError):
        comments.add(db, ours, "team", team.id, "Hello @zzbeditor@example.test")

    db.query(Notification).delete()
    mine = comments.add(db, ours, "team", team.id, "Alphacomment")
    comments.pin(db, ours, mine.id)
    db.commit()
    assert not db.query(Notification).filter(Notification.user_id == theirs.id).count()  # an author and a follower
    db.expire_all()
    assert db.get(Comment, foreign).pinned and db.get(Comment, foreign).body == "Zzbcomment"
    assert team.notes == "Sharednotes"
    assert "Alphacomment" in client.get(f"/teams/{team.id}").text
    other = world.client(theirs).get(f"/teams/{team.id}").text
    assert "Zzbcomment" in other and "Alphacomment" not in other and "Sharednotes" in other


def test_nobody_reads_words_whose_company_is_not_known(db, world):
    """The upgrade leaves them so when several companies had a part in the team."""
    old = _team(db, "Old team", world.people["editor"], world.theirs["editor"])
    old.notes = "Zzbold"
    gone = _add(db, Comment(team_id=old.id, author_id=None, body="Zzbgone"))
    for person in (world.people["editor"], world.theirs["editor"]):
        client = world.client(person)
        page = client.get(f"/teams/{old.id}").text
        assert "Zzbold" not in page and "Zzbgone" not in page
        assert _post(client, f"/records/team/{old.id}/notes", notes="Taken").status_code == 404
        assert _post(client, f"/comments/{gone.id}/delete").status_code == 404


def test_joining_a_team_takes_nothing_from_the_company_that_wrote_there(db, world):
    """Anyone may put their own person or asset in any team, so that alone opens and closes nothing."""
    team, ours, theirs = world.team, world.people["editor"], world.theirs["editor"]
    said = comments.add(db, theirs, "team", team.id, "Zzbcomment")
    db.query(TeamMember).filter(TeamMember.team_id == team.id).delete()
    world.asset.owner_group = None
    db.commit()
    client = world.client(ours)
    assert _post(client, f"/teams/{team.id}/members", user_id=ours.id).status_code == 303
    world.own.owner_group = "Zzbteam"
    db.commit()
    page = client.get(f"/teams/{team.id}").text
    assert not re.search("Zzbteamnotes|Zzbteamwords|Zzbcomment", page)
    assert _post(client, f"/records/team/{team.id}/notes", notes="Taken").status_code == 404

    b = world.client(theirs)
    page = b.get(f"/teams/{team.id}").text
    assert "Zzbteamnotes" in page and "Zzbcomment" in page
    assert _post(b, f"/records/team/{team.id}/notes", notes="", description="").status_code == 303  # free again
    assert _post(client, f"/records/team/{team.id}/notes", notes="Alphawords").status_code == 303
    assert "Alphawords" not in b.get(f"/teams/{team.id}").text and "Zzbcomment" not in client.get(f"/teams/{team.id}").text
    assert said.company_id == world.b.id


def test_a_comment_stays_with_the_company_it_was_written_for(db, world):
    author, ours, theirs = world.people["editor"], world.people["admin"], world.theirs["editor"]
    comments.add(db, author, "team", world.shared.id, "Alphacomment")
    author.company_id = world.b.id
    db.commit()
    page = f"/teams/{world.shared.id}"
    assert "Alphacomment" in world.client(ours).get(page).text
    assert "Alphacomment" not in world.client(theirs).get(page).text
    assert "Alphacomment" not in world.client(author).get(page).text


@pytest.mark.parametrize("held", ["member", "asset", "notes", "comment"])
def test_another_companys_team_is_not_renamed_or_deleted(db, world, held):
    """A rename rewrites the owner on its assets; a delete takes its notes and discussion with it."""
    team = _team(db, "Zzbheld")
    if held == "member":
        _add(db, TeamMember(team_id=team.id, user_id=world.theirs["staff"].id))
    elif held == "asset":
        world.asset.owner_group = " zzbHELD "
    elif held == "notes":
        team.notes, team.notes_company_id = "Zzbnotes", world.b.id
    else:
        _add(db, Comment(team_id=team.id, company_id=world.b.id, author_id=world.theirs["editor"].id, body="Zzbcomment"))
    db.commit()
    owner_group = world.asset.owner_group
    client = world.client(world.people["admin"])
    for action in ("rename", "delete"):
        assert _post(client, f"/teams/{team.id}/{action}", name="Taken").status_code == 303
        said = _flash(client, f"/teams/{team.id}")
        assert "cannot be renamed or deleted here" in said and "Zzbheld still owns" not in said
    db.expire_all()
    assert db.get(Team, team.id).name == "Zzbheld" and world.asset.owner_group == owner_group


def test_a_team_of_ones_own_or_nobodys_is_renamed_and_deleted(db, world):
    client = world.client(world.people["editor"])
    empty = _team(db, "Empty team").id
    comments.add(db, world.people["editor"], "team", world.own_team.id, "Ours")
    db.commit()
    for ident in (world.own_team.id, empty):
        assert _post(client, f"/teams/{ident}/rename", name=f"Renamed {ident}").status_code == 303
        db.expire_all()
        assert db.get(Team, ident).name == f"Renamed {ident}"
        assert _post(client, f"/teams/{ident}/delete").status_code == 303
        db.expire_all()
        assert db.get(Team, ident) is None


def test_licence_mentions_never_walk_the_other_companys_people(db, world):
    for n in range(30):
        _person(db, f"Zzbmany {n}", "editor", world.b)  # a Viewer opens no licence
    seen = []

    def note(conn, cursor, statement, *rest):
        seen.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", note)
    try:
        found = records.visible_people(db, "licence_product", world.own_licence.id, "example.test", limit=50)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", note)
    assert {p.company_id for p in found} == {world.a.id} and len(seen) < 25


@pytest.mark.parametrize("path", ["/audit?entity_type=team", "/audit?entity_type=licence"])
def test_the_activity_log_names_nobody_of_another_companys_teams_and_licences(db, world, path):
    loose = _add(db, LicenceProduct(tenant_id="33333333-3333-3333-3333-333333333333", sku_id="s3", product_name="Loose"))
    for person, team, licence in ((world.theirs["editor"], world.shared, world.licence),
                                  (world.people["editor"], world.shared, loose)):
        comments.add(db, person, "team", team.id, "Said")
        comments.add(db, person, "licence_product", licence.id, "Said")
    audit.record(db, "connector:entra", "update", "team", world.shared.id, "Teamsync ran")
    audit.record(db, "connector:entra", "update", "team", world.shared.id, "Added zzbsync@example.test to team")
    db.commit()
    ours, theirs = (html.unescape(world.client(who["editor"]).get(path).text) for who in (world.people, world.theirs))
    assert "alpha.editor@example.test" in ours and "zzbeditor@" not in ours and "zzbsync@" not in ours
    assert "zzbeditor@example.test" in theirs and "alpha.editor@" not in theirs
    if "team" in path:
        assert "Teamsync ran" in ours and "Teamsync ran" in theirs


def test_one_company_keeps_every_team_and_licence(db, admin_client):
    team = _team(db, "Empty team")
    loose = _add(db, LicenceProduct(tenant_id=TENANT_B, sku_id="s1", product_name="Loose"))
    for kind, record in (("team", team), ("licence_product", loose)):
        for path, data in ((f"/records/{kind}/{record.id}/notes", {"notes": "Kept"}),
                           (f"/records/{kind}/{record.id}/comments", {"body": "Kept"})):
            admin_client.post(path, data={"csrf_token": admin_client.csrf_token, **data})
    db.expire_all()
    assert team.notes == loose.notes == "Kept" and db.query(Comment).count() == 2
    assert "Kept" in admin_client.get(f"/teams/{team.id}").text


def test_a_team_description_cannot_be_searched_for(world):
    from app.register.services import list_filters

    def names(user, words):
        expr = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
            {"field": "description", "op": "contains", "values": [words]}]}})
        return client_page(world.client(user), expr)

    def client_page(client, expr):
        return client.get("/teams", params={"expr": expr}).text

    link = f'/teams/{world.team.id}"'
    assert link not in names(world.people["editor"], "Zzbteamwords")
    assert link in names(world.theirs["editor"], "Zzbteamwords")


def test_notifications_about_another_companys_comment_are_not_shown(db, world):
    """One written before the rule, on a shared team, a licence or a team of the other company."""
    ours, theirs = world.people["editor"], world.theirs["editor"]
    foreign = comments.add(db, theirs, "team", world.shared.id, "Zzbcomment")
    for refs in ({"team_id": world.shared.id, "comment_id": foreign.id}, {"team_id": world.team.id},
                 {"licence_product_id": world.licence.id}):
        db.add(Notification(user_id=ours.id, kind="followed", event="commented", actor_id=theirs.id, digest=True, **refs))
    db.commit()
    assert notifications.visible(db, ours) == [] and notifications.unread_count(db, ours) == 0
    assert notifications.digest_due(db, ours) == []
    kept = Notification(user_id=ours.id, kind="followed", event="commented", licence_product_id=world.own_licence.id)
    also = Notification(user_id=ours.id, kind="followed", event="commented", team_id=world.shared.id)
    db.add_all([kept, also])
    db.commit()
    assert set(notifications.visible(db, ours)) == {kept, also}


# ------------------------------------------------------------------ 3.4 S-H4: a shared team's assets

def test_staff_in_a_shared_team_never_reach_the_other_companys_asset(db, world):
    world.asset.owner_group = world.own.owner_group = "Shared team"
    db.commit()
    client = world.client(world.people["staff"])
    missing = client.get("/a/HW-999999")
    for tag in (world.asset.asset_tag, world.asset.asset_tag.lower()):
        found = client.get(f"/a/{tag}")
        assert (found.status_code, "Zzb" in found.text) == (missing.status_code, False) == (404, False)
        assert _post(client, f"/a/{tag}/confirm").status_code == 404
    assert not db.query(AssetConfirmation).count()
    with pytest.raises(confirmations.ConfirmationError):
        confirmations.confirm(db, world.asset, world.people["staff"])

    assert client.get(f"/a/{world.own.asset_tag}").status_code == 200
    assert _post(client, f"/a/{world.own.asset_tag}/confirm").status_code == 303
    assert [row.asset_id for row in db.query(AssetConfirmation)] == [world.own.id]
    assert world.client(world.theirs["staff"]).get(f"/a/{world.asset.asset_tag}").status_code == 200


@pytest.mark.parametrize("role", ROLES)
def test_a_short_link_never_opens_the_other_companys_asset(world, role):
    client = world.client(world.people[role])
    assert client.get(f"/a/{world.asset.asset_tag}").status_code == 404
    assert client.get(f"/a/{world.own.asset_tag}").headers["location"] == f"/assets/{world.own.id}"


# ------------------------------------------------------------------ 3.5 S-M1: people in the legacy filters

@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("listing", ["assets", "contracts"])
def test_people_filters_name_only_the_viewers_company(db, world, role, listing):
    scope, foreign, own = scope_for(world.people[role]), str(world.theirs["editor"].id), str(world.people["editor"].id)
    values = filter_values.options(db, listing, "owner", scope, (foreign, own), "")
    words = {o.value: o.label for g in values.groups for o in g.options}
    assert words[foreign] == "Unknown person" and words[own] == "Alpha editor"
    assert not [label for label in words.values() if label.startswith("Zzb")]
    searched = filter_values.options(db, listing, "owner", scope, (), "zzb")
    assert searched.count == 0
    named = filter_values.labels(db, listing, "owner", (foreign, own, "999999"), scope=scope)
    assert named == {foreign: "Unknown person", own: "Alpha editor", "999999": "Unknown person"}
    assert filter_values.person_names(db, (foreign, own), scope) == {own: "Alpha editor"}


# ------------------------------------------------------------------ 3.6 S-M2: the disposal batch oracle

@pytest.mark.parametrize("role", ["editor", "admin"])
def test_a_disposal_batch_never_says_a_tag_is_another_companys(db, world, role):
    client = world.client(world.people[role])
    batch = _post(client, "/disposals/new", reference="Alpha batch").headers["location"]
    answers = []
    for tag in ("HW-999999", world.asset.asset_tag):
        response = _post(client, f"{batch}/assets/add", asset_tag=tag)
        page = re.sub(r'name="csrf_token" value="[^"]*"', "", _flash(client, batch))
        answers.append((response.status_code, response.headers["location"], page))
    assert answers[0] == answers[1]
    assert "Enter the tag of an asset in the register" in answers[1][2]
    db.expire_all()
    assert world.asset.disposal_batch_id is None and world.asset.lifecycle_stage != "pending_disposal"
    _post(client, f"{batch}/assets/add", asset_tag=world.own.asset_tag)
    assert f"{world.own.asset_tag} is in the batch" in _flash(client, batch)


# ------------------------------------------------------------------ 3.7 S-M3: stock-takes

def _start(client, location) -> int:
    response = _post(client, "/stock-takes/new", location_id=str(location.id))
    return int(response.headers["location"].rsplit("/", 1)[1])


@pytest.mark.parametrize("scanned", [False, True])
@pytest.mark.parametrize("role", ROLES)
def test_stock_takes_of_another_company_do_not_exist(db, world, role, scanned):
    theirs, client = world.client(world.theirs["editor"]), world.client(world.people[role])
    foreign = _start(theirs, world.office)
    if scanned:
        _post(theirs, f"/stock-takes/{foreign}/seen", code=world.asset.asset_tag)
    page = client.get("/stock-takes").text
    assert "zzbeditor" not in page and f"/stock-takes/{foreign}" not in page
    assert ">0 matches<" in client.get("/stock-takes?q=zzbeditor").text
    for path in ("", "/results", "/results.csv"):
        assert client.get(f"/stock-takes/{foreign}{path}").status_code == 404, path
    for action in ("seen", "pause", "resume", "finish", "move", "missing"):
        response = _post(client, f"/stock-takes/{foreign}/{action}", code=world.own.asset_tag, confirm="1",
                         ids=str(world.own.id))
        assert response.status_code == (403 if role == "viewer" else 404), action
    if role != "viewer":
        said = [client.post(f"/stock-takes/{n}/seen", headers={"accept": "application/json"},
                            data={"csrf_token": client.csrf, "code": world.own.asset_tag}) for n in (foreign, 999_999)]
        assert (said[0].status_code, said[0].json()) == (said[1].status_code, said[1].json())
    db.expire_all()
    assert db.get(StockTake, foreign).status == "open"
    assert db.query(StockTakeItem).count() == int(scanned)
    assert f"/stock-takes/{foreign}" in theirs.get("/stock-takes").text
    assert _post(theirs, f"/stock-takes/{foreign}/finish", confirm="1").status_code == 303
    assert client.get(f"/stock-takes/{foreign}/results").status_code == 404
    assert theirs.get(f"/stock-takes/{foreign}/results").status_code == 200


def test_the_database_keeps_a_company_that_has_stock_takes(db, world):
    """Emptied into the last company, they would have shown there with who ran them. The page's own refusal is paid
    (ee/tests/test_companies_foundation.py)."""
    third = paid_rows.create_company(db, "Charlie", "tests")
    db.add(StockTake(company_id=third.id, started_by="zzb@example.test"))
    db.commit()
    db.delete(third)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_the_activity_log_keeps_stock_takes_to_their_company(db, world):
    from app.platform.services import audit_scope

    foreign, own = (_start(world.client(p["editor"]), world.office) for p in (world.theirs, world.people))
    clause = audit_scope.clause(db, world.people["admin"])
    seen = {e.entity_id for e in db.query(AuditEvent).filter(clause, AuditEvent.entity_type == "stock_take")}
    assert seen == {own} and foreign != own


def test_a_stock_take_with_no_company_shows_only_in_a_single_company_register(db, world):
    take = _add(db, StockTake(location_name="Old place", started_by="gone@example.test"))
    for people in (world.people, world.theirs):
        for role in ROLES:
            client = world.client(people[role])
            assert "Old place" not in client.get("/stock-takes").text
            assert client.get(f"/stock-takes/{take.id}").status_code == 404
        assert not stocktake.in_reach(db, people["admin"], take)


def test_a_stock_take_with_no_company_stays_in_a_single_company_register(db, admin_client):
    take = _add(db, StockTake(location_name="Old place", started_by="gone@example.test"))
    assert "Old place" in admin_client.get("/stock-takes").text
    assert admin_client.get(f"/stock-takes/{take.id}").status_code == 200


# ------------------------------------------------------------------ 3.8 S-M4: the Host header

@pytest.fixture()
def forged(world):
    return world.client(world.people["editor"], base_url=f"http://{FORGED}")


def test_labels_never_take_the_address_from_the_request(db, world, forged, printed):
    choice = f"asset={world.own.id}"
    assert "without a QR code" in forged.get(f"/labels?{choice}").text
    assert forged.get(f"/labels/preview.pdf?{choice}").status_code == 200
    items, sheet = printed[-1]
    assert [i.url for i in items] == [""] and "<svg" not in sheet and FORGED not in sheet
    assert world.own.asset_tag in sheet

    assert site.save_register_address(db, ADDRESS, True, "tests") == []
    db.commit()
    assert "without a QR code" not in forged.get(f"/labels?{choice}").text
    forged.get(f"/labels/preview.pdf?{choice}")
    items, sheet = printed[-1]
    assert [i.url for i in items] == [f"{ADDRESS}/a/{world.own.asset_tag}"] and "<svg" in sheet


def _send(client, db, asset):
    desk = service_desk.addresses(db)[0]
    form = {"kind": "asset", "ids": str(asset.id), "subject": "Broken", "text": "Please look", "mode": "one",
            "recipient": str(desk.id), "recipients_posted": "1", "template": ""}
    preview = _post(client, "/send/preview", **form)
    nonce = re.search(r'name="nonce" value="([^"]+)"', preview.text)
    assert nonce, preview.text[:400]
    return preview.text, _post(client, "/send/confirm", **form, nonce=nonce.group(1))


def test_service_desk_emails_never_take_the_address_from_the_request(db, world, forged):
    from app.models import ServiceDeskAddress

    _add(db, ServiceDeskAddress(address="desk@example.test"))
    link = f"/assets/{world.own.id}"
    page, sent = _send(forged, db, world.own)
    assert sent.status_code == 200 and FORGED not in page
    assert db.query(ServiceRequest).one().base_url == ""

    assert site.save_register_address(db, ADDRESS, True, "tests") == []
    db.commit()
    page, _sent = _send(forged, db, world.own)
    assert ADDRESS + link in page and FORGED not in page
    assert {r.base_url for r in db.query(ServiceRequest)} == {"", ADDRESS}


def test_an_address_stored_from_an_old_request_is_not_mailed(db, world, monkeypatch):
    """A send queued before the rule holds the address its request came in on."""
    from app.models import ServiceDeskAddress
    from app.platform.services import branding, mail

    desk = _add(db, ServiceDeskAddress(address="desk@example.test"))
    picked = service_desk.reload(db, world.people["editor"], "asset", [world.own.id])
    queued = service_desk.send(db, world.people["editor"], picked, [desk.id], "Broken", "Look", "", False,
                               f"http://{FORGED}")
    db.commit()
    out = []
    monkeypatch.setattr(mail, "send_message", lambda db, key, kind, message, actor: out.append(message)
                        or mail.SendResult(True, None, None))
    service_desk.deliver(db, queued.id, "", branding.Branding())
    assert len(out) == 1 and FORGED not in out[0].text + (out[0].html or "")
    assert world.own.asset_tag in out[0].text


def test_a_scanned_link_is_read_only_against_the_saved_address(db, world, forged):
    take = _start(forged, world.office)

    def scan(address):
        return forged.post(f"/stock-takes/{take}/seen", headers={"accept": "application/json"},
                           data={"csrf_token": forged.csrf, "code": f"{address}/a/{world.own.asset_tag}"})

    refused = scan(f"http://{FORGED}")
    assert refused.status_code == 422 and "address is not set" in refused.json()["message"]
    assert not db.query(StockTakeItem).count()
    assert site.save_register_address(db, ADDRESS, True, "tests") == []
    db.commit()
    assert scan(f"http://{FORGED}").status_code == 422
    assert scan(ADDRESS).json()["tag"] == world.own.asset_tag


def test_a_typed_tag_needs_no_address(db, world, forged):
    take = _start(forged, world.office)
    _post(forged, f"/stock-takes/{take}/seen", code=world.own.asset_tag)
    assert db.query(StockTakeItem).one().how == "typed"


# ------------------------------------------------------------------ one journey through both companies

def test_a_working_day_in_each_company(db, world, printed):
    """Print, count, dispose and discuss in one company, then look for any of it from the other."""
    ours, theirs = world.client(world.people["editor"]), world.client(world.theirs["admin"])
    ours.get(f"/labels/preview.pdf?location={world.office.id}")
    assert [i.tag for i in printed[-1][0]] == [world.own.asset_tag]
    take = _start(ours, world.office)
    _post(ours, f"/stock-takes/{take}/seen", code=world.own.asset_tag)
    _post(ours, f"/stock-takes/{take}/finish", confirm="1")
    assert world.own.asset_tag in ours.get(f"/stock-takes/{take}/results").text
    _post(ours, f"/records/team/{world.shared.id}/comments", body="Alphacomment")
    log = db.query(AuditEvent).filter(AuditEvent.entity_type == "stock_take", AuditEvent.entity_id == take)
    assert [e.action for e in log.order_by(AuditEvent.id)] == ["create", "update"]
    for path in ("/stock-takes", f"/stock-takes/{take}/results", f"/teams/{world.shared.id}", "/disposals", "/assets",
                 "/notifications", f"/labels?location={world.office.id}"):
        assert not re.search("alpha", theirs.get(path).text.replace("Alpha team", ""), re.I), path


def test_contracts_model_is_company_held():
    """The fail-closed search relies on these never being null."""
    assert not Contract.__table__.c.company_id.nullable and not User.__table__.c.company_id.nullable


def test_a_newly_created_empty_team_opens_notes_for_its_creators_company_only(db, world):
    """#1008: creating a manual team in a multi-company register lets that company add notes right away, not Company B."""
    ours = world.client(world.people["editor"])
    theirs = world.client(world.theirs["editor"])
    created = _post(ours, "/teams/new", name="Fresh Core Team")
    assert created.status_code == 303
    team_id = int(created.headers["location"].rsplit("/", 1)[-1])
    assert _post(ours, f"/records/team/{team_id}/notes", description="Ours", notes="Private").status_code == 303
    assert "Ours" in ours.get(f"/teams/{team_id}").text
    assert "Ours" not in theirs.get(f"/teams/{team_id}").text
    assert _post(theirs, f"/records/team/{team_id}/notes", description="Stolen", notes="").status_code == 404
