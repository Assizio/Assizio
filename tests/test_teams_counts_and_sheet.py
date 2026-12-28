"""Teams list (#692, DDR-005, DDR-013, DDR-018): New team sheet + no-JS fallback and
permission-scoped clickable Members & Assets count links.

Resolves DDR-005's verification hold on the Teams asset link by proving that for every
viewer (full, multi-company, custom role, and tag-limited), the Members and Assets counts
shown on /teams open the exact same distinct authorised records across HTML list pages,
CSV exports and the JSON API — including normalised owner_group variants and zero counts.
"""
from __future__ import annotations

import csv
import io
import re
from urllib.parse import parse_qsl, urlencode

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import Asset, AssetTag, Company, CustomRole, Team, TeamMember, User
from app.platform.services import permissions
from app.register.services import list_filters, tags
from tests.html_query import asset_tags, one, text
from tests import paid_rows

PAGES = re.compile(r"Page (\d+) of (\d+)")


def _client(app, user: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]
    return client


def _user(db, email: str, role: str = "viewer", *, company_id: int | None = None,
          custom_role: CustomRole | None = None, display_name: str | None = None) -> User:
    kwargs = {"email": email, "display_name": display_name or email.split("@")[0].title(),
              "role": "custom" if custom_role is not None else role, "is_active": True}
    if company_id is not None:
        kwargs["company_id"] = company_id
    if custom_role is not None:
        kwargs["custom_role_id"] = custom_role.id
    user = User(**kwargs)
    db.add(user)
    db.flush()
    return user


def _custom_role(db, name: str, areas: dict[str, str]) -> CustomRole:
    grants = permissions.to_json(permissions.clean({"areas": areas, "actions": []}))
    role = CustomRole(name=name, name_key=name.lower(), permissions=grants)
    db.add(role)
    db.flush()
    return role


def _team(db, name: str, members: list[User] = (), source: str = "manual") -> Team:
    team = Team(name=name, name_key=name.strip().lower(), source=source)
    db.add(team)
    db.flush()
    for member in members:
        db.add(TeamMember(team_id=team.id, user_id=member.id, source="manual"))
    db.flush()
    return team


def _team_row(doc, team_name: str):
    link = one(doc.xpath("//table[contains(@class,'list')]//td[@data-card='title']/a[normalize-space()=$n]",
                         n=team_name), f"team row {team_name}")
    return link.getparent().getparent()


def _column_cells(doc, team_name: str) -> dict[str, object]:
    table = one(doc.xpath("//table[contains(@class,'list')]"), "teams table")
    headers = [text(th) for th in table.xpath("./thead/tr/th")]
    row = _team_row(doc, team_name)
    cells = row.xpath("./td[not(contains(@class,'card-chip')) and not(contains(@class,'card-summary'))]")
    assert len(cells) == len(headers)
    return dict(zip(headers, cells, strict=True))


def _with_query(href: str, **extra) -> str:
    path, _, query = href.partition("?")
    pairs = parse_qsl(query, keep_blank_values=True) + [(k, str(v)) for k, v in extra.items()]
    return f"{path}?{urlencode(pairs)}"


def _walk_people_ids(client: TestClient, href: str) -> list[int]:
    found: list[int] = []
    page, pages = 1, 1
    while page <= pages:
        response = client.get(_with_query(href, page=page))
        assert response.status_code == 200, (href, page)
        doc = document_fromstring(response.text)
        for link in doc.xpath("//table[contains(@class,'list')]//td[@data-card='title']/a/@href"):
            match = re.fullmatch(r"/people/(\d+)", link)
            if match:
                found.append(int(match.group(1)))
        match = PAGES.search(response.text)
        pages = int(match.group(2)) if match else 1
        page += 1
    return found


def _walk_asset_surfaces(client: TestClient, db, href: str) -> tuple[list[int], list[int], list[int], int]:
    """Return (html_ids, csv_ids, api_ids, api_total) for a filtered /assets?expr=... link."""
    tag_ids = dict(db.query(Asset.asset_tag, Asset.id).all())
    path, _, query = href.partition("?")
    assert path == "/assets"

    html_tags: list[str] = []
    page, pages = 1, 1
    while page <= pages:
        response = client.get(_with_query(href, page=page))
        assert response.status_code == 200, (href, page)
        assert "View paused" not in response.text, f"Filter paused unexpectedly for {href}"
        html_tags += asset_tags(response.text)
        match = PAGES.search(response.text)
        pages = int(match.group(2)) if match else 1
        page += 1
    html_ids = [tag_ids[tag] for tag in html_tags]

    export = client.get(f"/export/assets.csv?{query}")
    assert export.status_code == 200
    csv_ids = [tag_ids[row["asset_tag"]] for row in csv.DictReader(io.StringIO(export.text.lstrip("\ufeff")))]

    api_ids: list[int] = []
    api_page, api_total = 1, None
    while api_total is None or len(api_ids) < api_total:
        api_resp = client.get(f"/api/v1/assets?{urlencode(parse_qsl(query) + [('limit', '2'), ('page', str(api_page))])}")
        assert api_resp.status_code == 200
        body = api_resp.json()
        api_total = body["total"] if api_total is None else api_total
        if not body["items"]:
            break
        api_ids += [item["id"] for item in body["items"]]
        api_page += 1
    return html_ids, csv_ids, api_ids, api_total


# ------------------------------------------------------------------ DDR-013: header button, sheet & no-JS fallback
def test_teams_header_uses_single_primary_button_and_modal_sheet(app, db):
    editor = _user(db, "editor.sheet@example.test", role="editor")
    viewer = _user(db, "viewer.sheet@example.test", role="viewer")
    _team(db, "Platform")
    db.commit()

    ed_client = _client(app, editor)
    ed_page = ed_client.get("/teams")
    assert ed_page.status_code == 200
    ed_doc = document_fromstring(ed_page.text)

    # Header has no inline <form> and exactly one primary "New team" action button (DDR-013).
    head_actions = one(ed_doc.xpath("//div[contains(@class,'page-head')]/div[contains(@class,'actions')]"), "head actions")
    assert not head_actions.xpath(".//form")
    primary = one(head_actions.xpath("./a[contains(@class,'btn')]"), "primary button")
    assert text(primary) == "New team"
    assert primary.get("href") == "/teams/new"
    assert primary.get("data-team-new") is not None

    # Clean modal sheet for creating a team.
    sheet = one(ed_doc.xpath("//dialog[@id='new-team-sheet' and contains(@class,'sheet')]"), "new team sheet")
    form = one(sheet.xpath("./form[@method='post' and @action='/teams/new']"), "sheet form")
    assert form.xpath(".//input[@name='csrf_token']")
    assert form.xpath(".//input[@id='new-team-name' and @name='name']")
    assert text(one(form.xpath(".//button[@type='submit']"), "submit")) == "Add team"
    assert len(form.xpath(".//button[@data-team-sheet-close]")) == 2
    assert ed_doc.xpath("//script[contains(@src,'/static/js/team-sheet.js?v=')]")

    # Viewer sees neither the New team button nor the sheet nor its script.
    vw_doc = document_fromstring(_client(app, viewer).get("/teams").text)
    assert not vw_doc.xpath("//a[@href='/teams/new']")
    assert not vw_doc.xpath("//dialog[@id='new-team-sheet']")
    assert not vw_doc.xpath("//script[contains(@src,'team-sheet.js')]")


def test_new_team_no_js_route_permissions_and_submission(app, db):
    office = tags.create_tag(db, "Office", "test")
    editor = _user(db, "editor.nojs@example.test", role="editor")
    viewer = _user(db, "viewer.nojs@example.test", role="viewer")
    limited_editor = _user(db, "limited.editor.nojs@example.test", role="editor")
    custom_edit = _user(db, "custom.edit.nojs@example.test",
                        custom_role=_custom_role(db, "People Editor", {"people": "edit"}))
    custom_view = _user(db, "custom.view.nojs@example.test",
                        custom_role=_custom_role(db, "People Viewer", {"people": "view"}))
    paid_rows.set_limits(db, [office.id], "test", user=limited_editor)
    db.commit()

    # Allowed: unlimited editor and custom role with people:edit.
    for allowed_user in (editor, custom_edit):
        c = _client(app, allowed_user)
        resp = c.get("/teams/new")
        assert resp.status_code == 200
        doc = document_fromstring(resp.text)
        form = one(doc.xpath("//main//form[@method='post' and @action='/teams/new']"), "standalone form")
        assert form.xpath(".//input[@name='csrf_token']")
        assert form.xpath(".//input[@name='name']")
        assert form.xpath(".//a[@href='/teams' and normalize-space()='Cancel']")

    # Denied: viewer, people:view custom role, and tag-limited editor.
    for denied_user in (viewer, custom_view, limited_editor):
        assert _client(app, denied_user).get("/teams/new").status_code == 403

    # End-to-end no-JS form POST creates the team and redirects to its detail page.
    ed = _client(app, editor)
    created = ed.post("/teams/new", data={"csrf_token": ed.csrf_token, "name": "Security Operations"})
    assert created.status_code == 303
    team = db.query(Team).filter_by(name_key="security operations").one()
    assert created.headers["location"] == f"/teams/{team.id}"


# ------------------------------------------------------------------ DDR-005: normalised variants & zero counts
def test_teams_counts_match_normalised_owner_group_variants_and_zero_counts(app, db, make_asset, monkeypatch):
    monkeypatch.setattr("app.register.routes.assets.PER_PAGE", 2)
    monkeypatch.setattr("app.register.routes.lookups.PER_PAGE", 2)

    viewer = _user(db, "norm.viewer@example.test", role="viewer")
    m1 = _user(db, "norm.m1@example.test", role="staff")
    m2 = _user(db, "norm.m2@example.test", role="staff")
    m3 = _user(db, "norm.m3@example.test", role="staff")
    it_ops = _team(db, "IT Ops", [m1, m2, m3])
    empty_team = _team(db, "Empty Team", [])

    # Three case/whitespace variants of "IT Ops" plus one unrelated asset.
    a1 = make_asset(name="Exact case", owner_group="IT Ops")
    a2 = make_asset(name="Lower case", owner_group="it ops")
    a3 = make_asset(name="Padded spaces", owner_group="  IT Ops  ")
    make_asset(name="Other team asset", owner_group="Finance")
    db.commit()

    client = _client(app, viewer)
    doc = document_fromstring(client.get("/teams").text)

    # IT Ops: 3 members and 3 assets across variants & multiple pages.
    cells = _column_cells(doc, "IT Ops")
    m_link = one(cells["Members"].xpath(".//span[contains(@class,'data-total')]/a"), "IT Ops members link")
    a_link = one(cells["Assets"].xpath(".//span[contains(@class,'data-total')]/a"), "IT Ops assets link")
    assert text(m_link) == "3" and m_link.get("aria-label") == "3 members in IT Ops"
    assert text(a_link) == "3" and a_link.get("aria-label") == "3 assets owned by IT Ops"

    people_ids = _walk_people_ids(client, m_link.get("href"))
    assert len(people_ids) == len(set(people_ids)) == 3
    assert set(people_ids) == {m1.id, m2.id, m3.id}

    html_ids, csv_ids, api_ids, api_total = _walk_asset_surfaces(client, db, a_link.get("href"))
    want_assets = {a1.id, a2.id, a3.id}
    assert api_total == 3
    for surface in (html_ids, csv_ids, api_ids):
        assert len(surface) == len(set(surface)) == 3
        assert set(surface) == want_assets

    # Empty Team: 0 members and 0 assets are still clickable links opening exact 0-row filtered lists (DDR-005).
    empty_cells = _column_cells(doc, "Empty Team")
    em_link = one(empty_cells["Members"].xpath(".//span[contains(@class,'data-total')]/a"), "Empty members link")
    ea_link = one(empty_cells["Assets"].xpath(".//span[contains(@class,'data-total')]/a"), "Empty assets link")
    assert text(em_link) == "0" and em_link.get("aria-label") == "0 members in Empty Team"
    assert text(ea_link) == "0" and ea_link.get("aria-label") == "0 assets owned by Empty Team"
    assert _walk_people_ids(client, em_link.get("href")) == []
    eh, ec, ea, et = _walk_asset_surfaces(client, db, ea_link.get("href"))
    assert eh == [] and ec == [] and ea == [] and et == 0


# ------------------------------------------------------------------ Permission tests: company, tag limits, roles
def test_teams_counts_and_links_enforce_company_isolation(app, db, make_asset):
    co_a = db.query(Company).order_by(Company.id).first()
    co_b = Company(name="North Harbour Ltd", name_key="north harbour ltd")
    db.add(co_b)
    db.flush()

    viewer_a = _user(db, "co.a.viewer@example.test", role="viewer", company_id=co_a.id)
    viewer_b = _user(db, "co.b.viewer@example.test", role="viewer", company_id=co_b.id)
    a_m1 = _user(db, "a.m1@example.test", role="staff", company_id=co_a.id)
    a_m2 = _user(db, "a.m2@example.test", role="staff", company_id=co_a.id)
    b_m1 = _user(db, "b.m1@example.test", role="staff", company_id=co_b.id)
    b_m2 = _user(db, "b.m2@example.test", role="staff", company_id=co_b.id)
    b_m3 = _user(db, "b.m3@example.test", role="staff", company_id=co_b.id)
    _team(db, "Operations", [a_m1, a_m2, b_m1, b_m2, b_m3])

    a_asset1 = make_asset(name="CoA 1", owner_group="Operations", company_id=co_a.id)
    a_asset2 = make_asset(name="CoA 2", owner_group=" operations ", company_id=co_a.id)
    b_asset1 = make_asset(name="CoB 1", owner_group="Operations", company_id=co_b.id)
    b_asset2 = make_asset(name="CoB 2", owner_group="OPERATIONS", company_id=co_b.id)
    b_asset3 = make_asset(name="CoB 3", owner_group="Operations", company_id=co_b.id)
    db.commit()

    for viewer, want_people, want_assets in (
        (viewer_a, {a_m1.id, a_m2.id}, {a_asset1.id, a_asset2.id}),
        (viewer_b, {b_m1.id, b_m2.id, b_m3.id}, {b_asset1.id, b_asset2.id, b_asset3.id}),
    ):
        client = _client(app, viewer)
        doc = document_fromstring(client.get("/teams").text)
        cells = _column_cells(doc, "Operations")
        m_link = one(cells["Members"].xpath(".//a"), "members link")
        a_link = one(cells["Assets"].xpath(".//a"), "assets link")
        assert int(text(m_link)) == len(want_people)
        assert int(text(a_link)) == len(want_assets)

        got_people = _walk_people_ids(client, m_link.get("href"))
        assert len(got_people) == len(set(got_people)) and set(got_people) == want_people

        html_ids, csv_ids, api_ids, api_total = _walk_asset_surfaces(client, db, a_link.get("href"))
        assert api_total == len(want_assets)
        for surface in (html_ids, csv_ids, api_ids):
            assert len(surface) == len(set(surface)) and set(surface) == want_assets


def test_teams_counts_and_links_enforce_tag_limits(app, db, make_asset):
    office = tags.create_tag(db, "Office", "test")
    servers = tags.create_tag(db, "Servers", "test")
    db.commit()

    full_viewer = _user(db, "tag.full@example.test", role="viewer")
    limited_viewer = _user(db, "tag.limited@example.test", role="viewer")
    member = _user(db, "tag.member@example.test", role="staff")
    paid_rows.set_limits(db, [office.id], "test", user=limited_viewer)
    _team(db, "Operations", [member])
    _team(db, "Server Room", [])

    off1 = make_asset(name="Office laptop", owner_group="Operations")
    off2 = make_asset(name="Office variant", owner_group=" operations ")
    srv1 = make_asset(name="Hidden server", owner_group="Operations")
    untagged = make_asset(name="Untagged device", owner_group="Operations")
    srv_only = make_asset(name="Server room rack", owner_group="Server Room")
    secret_adhoc = make_asset(name="Secret adhoc", owner_group="Secret Adhoc Group")
    for asset, tag in ((off1, office), (off2, office), (srv1, servers), (srv_only, servers), (secret_adhoc, servers)):
        db.add(AssetTag(asset_id=asset.id, tag_id=tag.id))
    db.commit()
    tags.refresh_copies(db, [off1.id, off2.id, srv1.id, untagged.id, srv_only.id, secret_adhoc.id])

    # Full viewer sees all 4 Operations assets and 1 Server Room asset.
    full_client = _client(app, full_viewer)
    full_doc = document_fromstring(full_client.get("/teams").text)
    full_ops = one(_column_cells(full_doc, "Operations")["Assets"].xpath(".//a"), "full ops assets")
    assert text(full_ops) == "4"
    fh, fc, fa, ft = _walk_asset_surfaces(full_client, db, full_ops.get("href"))
    assert ft == 4 and set(fh) == set(fc) == set(fa) == {off1.id, off2.id, srv1.id, untagged.id}

    # Tag-limited viewer sees only the 2 Office assets for Operations and 0 for Server Room.
    lim_client = _client(app, limited_viewer)
    lim_doc = document_fromstring(lim_client.get("/teams").text)

    ops_cells = _column_cells(lim_doc, "Operations")
    ops_members = one(ops_cells["Members"].xpath(".//a"), "limited ops members")
    ops_assets = one(ops_cells["Assets"].xpath(".//a"), "limited ops assets")
    assert text(ops_members) == "1"
    assert _walk_people_ids(lim_client, ops_members.get("href")) == [member.id]
    assert text(ops_assets) == "2"
    lh, lc, la, lt = _walk_asset_surfaces(lim_client, db, ops_assets.get("href"))
    assert lt == 2 and set(lh) == set(lc) == set(la) == {off1.id, off2.id}

    srv_cells = _column_cells(lim_doc, "Server Room")
    srv_assets = one(srv_cells["Assets"].xpath(".//a"), "limited server room assets")
    assert text(srv_assets) == "0"
    sh, sc, sa, st = _walk_asset_surfaces(lim_client, db, srv_assets.get("href"))
    assert st == 0 and sh == [] and sc == [] and sa == []

    # Tag-limited viewer cannot probe a hidden ad-hoc owner_group that is not a Team.
    probe = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
        {"field": "team", "op": "is", "values": ["Secret Adhoc Group"]},
    ]}})
    probed = lim_client.get(f"/assets?{urlencode([('expr', probe)])}")
    assert probed.status_code == 200 and "View paused" in probed.text


def test_teams_counts_and_links_enforce_custom_roles_and_withhold_restricted_counts(app, db, make_asset):
    office = tags.create_tag(db, "Office", "test")
    servers = tags.create_tag(db, "Servers", "test")
    db.commit()

    people_only = _user(db, "role.people.only@example.test",
                        custom_role=_custom_role(db, "People Only", {"people": "view"}))
    people_and_assets_limited = _user(db, "role.both.limited@example.test",
                                      custom_role=_custom_role(db, "People And Assets",
                                                               {"people": "view", "assets": "view"}))
    assets_only = _user(db, "role.assets.only@example.test",
                        custom_role=_custom_role(db, "Assets Only", {"assets": "view"}))
    paid_rows.set_limits(db, [office.id], "test", user=people_and_assets_limited)

    member = _user(db, "role.member@example.test", role="staff")
    _team(db, "Field Ops", [member])
    vis = make_asset(name="Visible field laptop", owner_group="Field Ops")
    hid = make_asset(name="Hidden field server", owner_group="Field Ops")
    db.add_all([AssetTag(asset_id=vis.id, tag_id=office.id), AssetTag(asset_id=hid.id, tag_id=servers.id)])
    db.commit()
    tags.refresh_copies(db, [vis.id, hid.id])

    # 1. People-only custom role: sees Members link (matching exact people), Assets column & count withheld everywhere.
    po_client = _client(app, people_only)
    po_doc = document_fromstring(po_client.get("/teams").text)
    po_cells = _column_cells(po_doc, "Field Ops")
    assert "Assets" not in po_cells
    assert not po_doc.xpath("//a[starts-with(@href,'/assets')]")
    po_summary = text(one(_team_row(po_doc, "Field Ops").xpath("./td[contains(@class,'card-summary')]"), "card summary"))
    assert "asset" not in po_summary.lower()
    po_m_link = one(po_cells["Members"].xpath(".//a"), "people-only members link")
    assert text(po_m_link) == "1"
    assert _walk_people_ids(po_client, po_m_link.get("href")) == [member.id]

    # 2. Custom role with people:view + assets:view + tag limit: sees both links matching exact permitted records.
    both_client = _client(app, people_and_assets_limited)
    both_doc = document_fromstring(both_client.get("/teams").text)
    both_cells = _column_cells(both_doc, "Field Ops")
    both_m = one(both_cells["Members"].xpath(".//a"), "both members link")
    both_a = one(both_cells["Assets"].xpath(".//a"), "both assets link")
    assert text(both_m) == "1" and _walk_people_ids(both_client, both_m.get("href")) == [member.id]
    assert text(both_a) == "1"
    bh, bc, ba, bt = _walk_asset_surfaces(both_client, db, both_a.get("href"))
    assert bt == 1 and bh == bc == ba == [vis.id]

    # 3. Assets-only custom role cannot access /teams, /people, or /people/filter-values/team.
    ao_client = _client(app, assets_only)
    assert ao_client.get("/teams").status_code == 403
    assert ao_client.get("/people").status_code == 403
    assert ao_client.get("/people/filter-values/team").status_code == 403


def test_people_team_filter_endpoint_and_operators(app, db):
    viewer = _user(db, "filter.viewer@example.test", role="viewer")
    alice = _user(db, "filter.alice@example.test", role="staff", display_name="Alice")
    bob = _user(db, "filter.bob@example.test", role="staff", display_name="Bob")
    t1 = _team(db, "Alpha", [alice])
    t2 = _team(db, "Beta", [bob])
    db.commit()

    client = _client(app, viewer)
    opts = client.get("/people/filter-values/team?q=Alp")
    assert opts.status_code == 200
    assert opts.json() == [{"value": str(t1.id), "label": "Alpha"}]
    assert client.get("/people/filter-values/unknown").status_code == 403

    # Any of Alpha or Beta
    expr_any = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
        {"field": "team", "op": "any_of", "values": [str(t1.id), str(t2.id)]},
    ]}})
    assert set(_walk_people_ids(client, f"/people?{urlencode([('expr', expr_any)])}")) == {alice.id, bob.id}

    # Not in Alpha excludes Alice
    expr_not = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
        {"field": "team", "op": "is_not", "values": [str(t1.id)]},
    ]}})
    not_alpha = set(_walk_people_ids(client, f"/people?{urlencode([('expr', expr_not)])}"))
    assert alice.id not in not_alpha and bob.id in not_alpha

    # Empty (no team) excludes Alice and Bob, includes viewer
    expr_empty = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
        {"field": "team", "op": "empty", "values": []},
    ]}})
    no_team = set(_walk_people_ids(client, f"/people?{urlencode([('expr', expr_empty)])}"))
    assert alice.id not in no_team and bob.id not in no_team and viewer.id in no_team
