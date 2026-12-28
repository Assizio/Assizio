"""Home as the dashboard (2.48.0, issue 93; docs/REPORTS-DASHBOARDS-SPEC.md, Task Z3): Home's tiles, the customise page
at /dashboard/edit and the organisation's default at /admin/dashboard.

Every edit is a plain POST, as a browser with JavaScript off sends it. The tests check what a person sees on Home and
on the pages, what the change saves, and that a refused change saves nothing.

Core's tests. Those that need ee/ are in ee/tests/test_dashboard_pages.py.
"""

from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import constants, security
from app.models import AssetTag, Contract, Integration, Report, SavedFilter, User, today_utc
from app.platform.services import permissions
from app.register.services import tags
from app.reporting.services import dashboards
from tests import paid_rows
from tests.html_query import one, text  # noqa: F401


HOME = "/"


EDIT = "/dashboard/edit"


DEFAULT = "/admin/dashboard"


ADMIN_EMAIL = "admin@example.test"


DEFAULT_NOTE = "Changing the default never changes anyone's own copy."


UNAVAILABLE = "This tile is not available to you"


SIMPLE = {"columns": ["asset_tag", "name"], "conditions": [], "group_by": [],
          "totals": [{"func": "count", "path": None}], "sort": None, "chart": "none", "saved_filter": None}


# ----------------------------------------------------------------- helpers
def _text(response) -> str:
    """The page as a reader sees it: the apostrophes Jinja escapes in variables are put back."""
    return html.unescape(response.text)


def _user(db, role="viewer", email=None, custom_role_id=None):
    user = User(email=email or f"{role}.{db.query(User).count()}@example.test", display_name=role.title(),
                role=role, custom_role_id=custom_role_id, is_active=True,
                password_hash=security.hash_password("a long enough password 42"))
    db.add(user)
    db.commit()
    return user


def _custom_user(db, name, areas, actions=()):
    role = paid_rows.save_role(db, name, permissions.Grants(dict(areas), frozenset(actions)), "test")
    return _user(db, role="custom", email=f"{name.lower().replace(' ', '.')}@example.test", custom_role_id=role.id)


def _signed_in(app, user) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    response = client.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    client.csrf_token = response.json()["csrf"]  # type: ignore[attr-defined]
    return client


def _admin(db) -> User:
    return db.query(User).filter(User.email == ADMIN_EMAIL).one()


def _post(client: TestClient, url: str, **fields):
    """A form post as a browser sends it: the page's CSRF token and the named fields."""
    return client.post(url, data={"csrf_token": client.csrf_token, **fields})  # type: ignore[attr-defined]


def _make_default(db, tiles):
    dashboards.save_default(db, tiles, ADMIN_EMAIL)
    db.commit()


def _make_own(db, user, tiles):
    dashboards.save_own(db, user, tiles)
    db.commit()


def _report(db, owner, name, *, shared=False, definition=None):
    report = Report(name=name, record_type="assets", definition=definition or SIMPLE, shared=shared,
                    owner_id=owner.id if owner is not None else None)
    db.add(report)
    db.commit()
    return report


def _saved_filter(db, owner, name, query="stage=in_use"):
    row = SavedFilter(user_id=owner.id, name=name, name_key=name.lower(), query=query)
    db.add(row)
    db.commit()
    return row


def _tile_list(db, user) -> list[dict]:
    db.expire_all()
    return dashboards.for_user(db, user).tiles


def _limited_viewer(db, make_asset):
    """A viewer limited to the Office A tag: they see one of two assets."""
    office, servers = tags.create_tag(db, "Office A", "test"), tags.create_tag(db, "Servers", "test")
    db.commit()
    seen = make_asset(name="Office laptop")
    hidden = make_asset(name="Hidden server")
    for asset, tag in ((seen, office), (hidden, servers)):
        db.add(AssetTag(asset_id=asset.id, tag_id=tag.id))
    db.commit()
    tags.refresh_copies(db, [seen.id, hidden.id])
    viewer = _user(db, "viewer")
    paid_rows.set_limits(db, [office.id], "test", user=viewer)
    db.commit()
    return viewer


def _stats(page):
    """Keep each count with its own label and destination, in display order."""
    doc = document_fromstring(page)
    stats = []
    for link in doc.find_class("stat"):
        assert link.tag == "a" and link.get("href") and len(link.classes) > 1
        value = one(link.find_class("n"), "stat value")
        label = one(link.find_class("l"), "stat label")
        assert value.getnext() is label and text(value) and text(label)
        stats.append((text(label), text(value), link))
    assert len(doc.find_class("l")) == len(stats), "stat label outside a tile"
    return stats


def _figure(page: str, label: str) -> str | None:
    return next((value for name, value, _ in _stats(page) if name == label), None)


# ----------------------------------------------------------- Home, no rows (today's Home)
def test_home_with_no_dashboard_rows_still_shows_todays_home(admin_client, db, make_asset):
    make_asset(name="Plain laptop")
    page = admin_client.get(HOME).text
    doc = document_fromstring(page)
    assert doc.find_class("home-grid") and not doc.find_class("home-tiles")
    for heading in ("Needs attention", "Renewals", "Assets by category"):
        assert heading in map(text, doc.iter("h2")), heading
    # #628: one work queue card per queue, the expiring list inside the renewals queue, the breakdowns under All counts.
    assert f"Expiring within {constants.WARNING_DAYS} days" in map(text, doc.iter("h3"))
    assert {"Assets by lifecycle stage", "Assets by classification"} <= set(map(text, doc.iter("h3")))
    assert "All counts" in map(text, doc.xpath("//details/summary"))
    assert "Every count" not in map(text, doc.xpath("//details/summary")) and "Customise" in map(text, doc.xpath("//section[@class='dawn']//a"))
    assert [a.get("data-queue") for a in doc.xpath("//nav[@data-home-queues]/a[@aria-current='true']")] == ["attention"]
    assert "Customise" in map(text, doc.xpath("//a[@href='/dashboard/edit']"))
    assert _figure(page, "Total assets") == "1"


def test_the_ready_made_overview_is_the_source_when_no_rows_exist(admin_client, db):
    assert dashboards.for_user(db, _admin(db)).source == "ready"
    assert document_fromstring(admin_client.get(HOME).text).find_class("home-grid")


# ------------------------------------------------------------- default and own copy
def test_home_shows_the_organisation_default_tiles_in_order(admin_client, db, make_asset):
    make_asset(name="Plain laptop")
    _make_default(db, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner", "size": "wide"}])
    page = admin_client.get(HOME).text
    doc = document_fromstring(page)
    assert doc.find_class("home-tiles") and not doc.find_class("home-grid")
    assert [name for name, _, _ in _stats(page)] == ["Total assets", "No owner"]
    assert any("home-tile--wide" in tile.classes for tile in doc.find_class("home-tile"))
    assert "Assets by category" not in page  # the default holds only its tiles


def test_an_own_copy_wins_over_the_default_for_that_person_only(app, db, make_asset):
    make_asset(name="Plain laptop")
    _make_default(db, [{"kind": "figure", "ref": "total"}])
    owner = _user(db, "viewer")
    _make_own(db, owner, [{"kind": "figure", "ref": "active"}])
    own_page = _signed_in(app, owner).get(HOME).text
    assert _figure(own_page, "Active assets") == "1" and _figure(own_page, "Total assets") is None
    other = _user(db, "viewer")
    assert _figure(_signed_in(app, other).get(HOME).text, "Total assets") == "1"


def test_a_security_figure_is_left_out_while_its_connector_is_off(admin_client, db):
    _make_default(db, [{"kind": "figure", "ref": "missing_defender_now"}, {"kind": "figure", "ref": "total"}])
    page = admin_client.get(HOME).text
    assert "Devices missing Defender" not in page and _figure(page, "Total assets") == "0"


# ----------------------------------------------- tiles the viewer cannot see stay quiet
def test_a_deleted_report_tile_is_not_available_and_can_be_removed(admin_client, db):
    _make_default(db, [{"kind": "report", "ref": 999_999, "show": "figure"}, {"kind": "figure", "ref": "total"}])
    page = admin_client.get(HOME).text
    assert page.count(UNAVAILABLE) == 1
    form = one(document_fromstring(page).xpath("//form[@method='post'][@action='/dashboard/edit']"
                                               "[.//input[@name='action'][@value='remove']]"), "remove tile")
    assert form.xpath(".//input[@name='back'][@value='home']")


def test_another_persons_private_report_is_not_available_and_shows_no_name(app, db, make_asset):
    make_asset(name="Plain laptop")
    owner = _user(db, "editor")
    private = _report(db, owner, "Secret stock list")
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "report", "ref": private.id, "show": "figure"}])
    page = _signed_in(app, viewer).get(HOME).text
    assert UNAVAILABLE in page
    assert "Secret stock list" not in page


def test_another_persons_saved_filter_is_not_available_and_shows_no_name(app, db, make_asset):
    make_asset(name="Plain laptop")
    theirs = _saved_filter(db, _user(db, "editor"), "Their filter")
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "filter", "ref": theirs.id}])
    page = _signed_in(app, viewer).get(HOME).text
    assert UNAVAILABLE in page and "Their filter" not in page


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_a_saved_tile_of_the_removed_licences_graph_is_left_out(app, db, role):
    """#418: the licences to reclaim graph went in 3.6.0; a tile of it is dropped, never an error."""
    person = _user(db, role)
    _make_own(db, person, [{"kind": "figure", "ref": "total"},
                           {"kind": "trend", "ref": "licences_reclaim", "period": 30, "params": {}}])
    response = _signed_in(app, person).get(HOME)
    assert response.status_code == 200 and "Licences to reclaim" not in response.text


def test_a_tag_limited_viewer_counts_on_home_keep_to_their_tag(app, db, make_asset):
    viewer = _limited_viewer(db, make_asset)
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "active"}])
    page = _signed_in(app, viewer).get(HOME).text
    assert _figure(page, "Total assets") == "1" and _figure(page, "Active assets") == "1"


# ------------------------------------------------------------------- the customise page
def test_the_edit_page_lists_each_tile_with_its_controls(admin_client, db):
    """Issue 325: a preview of the tiles at their widths, a menu per tile, and one Save for the page."""
    _make_default(db, [{"kind": "attention", "size": "wide"}, {"kind": "figure", "ref": "total"}])
    page = admin_client.get(EDIT).text
    doc = document_fromstring(page)
    assert "Customise Home" in map(text, doc.iter("h1"))
    form = one(doc.xpath("//form[@method='post'][@action='/dashboard/edit'][@data-dash-layout]"), "layout")
    assert text(one(form.xpath(".//h2[@id='dash-tiles-title']"), "tiles heading")) == "Your tiles"
    save = one([b for b in doc.iter("button") if text(b) == "Save"], "Save button")
    assert save in form.xpath(".//button[@type='submit']")
    for name, value in (("action", "layout"), ("order", "0,1"), ("count", "2")):
        assert form.xpath(".//input[@name=$name][@value=$value]", name=name, value=value)
    tiles = form.find_class("dash-ptile")
    assert len(tiles) == 2
    for size in ("wide", "normal"):
        assert len(doc.find_class(f"dash-ptile--{size}")) == 1
    for index, (tile, size) in enumerate(zip(tiles, ("wide", "normal"), strict=True)):
        assert f"dash-ptile--{size}" in tile.classes
        for op, item in (("up", "Move earlier"), ("down", "Move later"), ("wide", "Wide"),
                         ("normal", "Normal"), ("remove", "Remove")):
            button = one(tile.xpath(".//button[@data-dash-op=$op][@value=$value]", op=op, value=f"{op}:{index}"), item)
            assert text(button) == item
            assert ("disabled" in button.attrib) == ((op, index) in {("up", 0), ("down", 1)})
    labels = list(map(text, doc.iter("button")))
    for item in ("Move earlier", "Move later", "Wide", "Normal", "Remove"):
        assert labels.count(item) == 2, item
    assert "Move up" not in labels and "dash-edit__list" not in page
    assert "Add a tile" in page and "Start from a ready-made dashboard" in page
    assert "js/dashboard-edit.js" in page
    assert "Reset to the organisation's default" not in page  # on the default, not an own copy


def test_the_edit_page_has_one_intro_sentence(app, db, admin_client):
    page = _text(admin_client.get(DEFAULT))
    assert DEFAULT_NOTE in page and "Changes here do not change anyone's own copy" not in page
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}])
    assert "This is your own copy of the dashboard" in _text(_signed_in(app, viewer).get(EDIT))


def _layout(client, url, order, count, **fields):
    return _post(client, url, action="layout", order=order, count=str(count), **fields)


def test_saving_the_layout_keeps_the_order_sizes_and_removals(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"},
                           {"kind": "attention", "size": "wide"}])
    client = _signed_in(app, viewer)
    response = _layout(client, EDIT, "2,0", 3, **{"size-2": "normal", "size-0": "wide"})
    assert response.status_code == 303 and response.headers["location"] == EDIT
    assert _tile_list(db, viewer) == [{"kind": "attention", "size": "normal"},
                                      {"kind": "figure", "size": "wide", "ref": "total"}]
    assert "Saved the dashboard." in _text(client.get(EDIT))


def test_a_menu_item_with_javascript_off_saves_at_once(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    _layout(client, EDIT, "0,1", 2, op="down:0")
    assert [t["ref"] for t in _tile_list(db, viewer)] == ["no_owner", "total"]
    _layout(client, EDIT, "0,1", 2, op="wide:0")  # index 0 is now no_owner
    assert _tile_list(db, viewer)[0] == {"kind": "figure", "size": "wide", "ref": "no_owner"}
    _layout(client, EDIT, "0,1", 2, op="remove:0")
    assert [t["ref"] for t in _tile_list(db, viewer)] == ["total"]


def test_the_default_layout_saves_without_touching_a_copy(app, db):
    admin, viewer = _admin(db), _user(db, "viewer")
    _make_default(db, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    _make_own(db, viewer, [{"kind": "figure", "ref": "active"}])
    _layout(_signed_in(app, admin), DEFAULT, "1,0", 2)
    db.expire_all()
    assert [t["ref"] for t in dashboards.organisation_default(db).tiles] == ["no_owner", "total"]
    assert [t["ref"] for t in _tile_list(db, viewer)] == ["active"]


def test_a_refused_layout_saves_nothing(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    before = _tile_list(db, viewer)
    for fields in (
        {"order": "0,1", "count": "3"},                  # a form from before another change
        {"order": "0,0", "count": "2"},                  # a tile twice
        {"order": "0,5", "count": "2"},                  # no such tile
        {"order": "0,x", "count": "2"},
        {"order": "0,1", "count": "2", "size-0": "huge"},
        {"order": "0,1", "count": "2", "op": "spin:0"},
        {"order": "1", "count": "2", "op": "remove:0"},  # the menu's tile was not kept
        {"count": "2"},                                  # no order at all
        {"order": "0,1", "count": "2"},                  # nothing changed
    ):
        response = _post(client, EDIT, action="layout", **fields)
        assert response.status_code == 303, fields
        assert _tile_list(db, viewer) == before, fields
        assert "Nothing changed." in _text(client.get(EDIT)), fields


def test_moving_a_tile_with_javascript_off_makes_an_own_copy(app, db, make_asset):
    make_asset(name="Plain laptop")
    viewer = _user(db, "viewer")
    client = _signed_in(app, viewer)
    before = dashboards.for_user(db, viewer).tiles
    assert dashboards.for_user(db, viewer).source == "ready"
    response = _post(client, EDIT, action="move_down", index="0")
    assert response.status_code == 303 and response.headers["location"] == EDIT
    assert dashboards.for_user(db, viewer).source == "own"
    assert _tile_list(db, viewer) == dashboards.move(before, 0, 1)
    _post(client, EDIT, action="move_up", index="1")
    assert _tile_list(db, viewer) == before


def test_moved_tiles_show_on_home_in_the_new_order(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    _post(client, EDIT, action="move_down", index="0")
    page = client.get(HOME).text
    assert [name for name, _, _ in _stats(page)] == ["No owner", "Total assets"]


def test_resizing_a_tile_saves_its_width(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}])
    response = _post(_signed_in(app, viewer), EDIT, action="resize", index="0", size="wide")
    assert response.status_code == 303
    assert _tile_list(db, viewer)[0]["size"] == "wide"


def test_removing_a_tile_from_the_edit_page_and_from_home(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    response = _post(client, EDIT, action="remove", index="0")
    assert response.headers["location"] == EDIT
    assert [t["ref"] for t in _tile_list(db, viewer)] == ["no_owner"]
    home = _post(client, EDIT, action="remove", index="0", back="home")
    assert home.status_code == 303 and home.headers["location"] == "/"
    assert _tile_list(db, viewer) == []


def test_starting_from_a_ready_made_dashboard_replaces_the_copy(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}])
    response = _post(_signed_in(app, viewer), EDIT, action="ready", ready="security")
    assert response.status_code == 303
    assert _tile_list(db, viewer) == dashboards.ready_tiles(db, "security")


def test_reset_removes_the_own_copy_and_home_shows_the_default_again(app, db):
    viewer = _user(db, "viewer")
    _make_default(db, [{"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    _post(client, EDIT, action="remove", index="0")
    db.expire_all()
    assert dashboards.own_row(db, viewer) is not None
    assert "Reset to the organisation's default" in client.get(EDIT).text
    _post(client, EDIT, action="reset")
    db.expire_all()
    assert dashboards.own_row(db, viewer) is None
    assert dashboards.for_user(db, viewer).source == "default"
    assert _figure(client.get(HOME).text, "No owner") is not None


def test_reset_with_no_own_copy_changes_nothing(app, db):
    viewer = _user(db, "viewer")
    response = _post(_signed_in(app, viewer), EDIT, action="reset")
    assert response.status_code == 303
    assert dashboards.own_row(db, viewer) is None


def test_a_bad_index_or_kind_changes_nothing(app, db):
    viewer = _user(db, "viewer")
    client = _signed_in(app, viewer)
    before = dashboards.for_user(db, viewer).tiles
    refused = (
        {"action": "move_up", "index": "0"},
        {"action": "move_down", "index": "99"},
        {"action": "move_up", "index": "-1"},
        {"action": "move_up", "index": "x"},
        {"action": "remove", "index": "99"},
        {"action": "resize", "index": "0", "size": "huge"},
        {"action": "add", "kind": "nope", "size": "normal"},
        {"action": "add", "kind": "figure", "figure": "not_a_figure"},
        {"action": "add", "kind": "report", "report": "999999", "show": "figure"},
        {"action": "add", "kind": "trend", "trend": "vulnerabilities", "period": "7"},
        {"action": "ready", "ready": "no_such_dashboard"},
        {"action": "something_else"},
    )
    for fields in refused:
        response = _post(client, EDIT, **fields)
        assert response.status_code == 303, fields
    assert dashboards.own_row(db, viewer) is None
    assert dashboards.for_user(db, viewer).tiles == before


def test_a_bad_move_on_a_saved_copy_leaves_it_as_it_was(app, db):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}])
    before = _tile_list(db, viewer)
    _post(_signed_in(app, viewer), EDIT, action="move_down", index="0")
    assert _tile_list(db, viewer) == before


# ---------------------------------------------------------------- the organisation's default
def test_an_admin_edits_the_default_and_an_own_copy_is_unchanged(app, db):
    admin = _admin(db)
    viewer = _user(db, "viewer")
    _make_default(db, [{"kind": "figure", "ref": "total"}])
    _make_own(db, viewer, [{"kind": "figure", "ref": "active"}])
    own_before = _tile_list(db, viewer)
    _post(_signed_in(app, admin), DEFAULT, action="add", kind="figure", figure="no_owner", size="normal")
    db.expire_all()
    assert [t["ref"] for t in dashboards.organisation_default(db).tiles] == ["total", "no_owner"]
    assert _tile_list(db, viewer) == own_before


def test_the_default_page_says_that_changing_it_never_changes_a_copy(admin_client):
    response = admin_client.get(DEFAULT)
    page = _text(response)
    assert DEFAULT_NOTE in page
    assert "Organisation's default dashboard" in map(text, document_fromstring(response.text).iter("h1"))
    assert "Reset to the organisation's default" not in page


def test_the_default_page_starts_from_a_ready_made_dashboard(admin_client, db):
    response = _post(admin_client, DEFAULT, action="ready", ready="renewals")
    assert response.status_code == 303 and response.headers["location"] == DEFAULT
    db.expire_all()
    assert dashboards.organisation_default(db).tiles == dashboards.ready_tiles(db, "renewals")


def test_viewers_and_editors_get_403_on_the_default_page(app, db):
    for role in ("viewer", "editor"):
        client = _signed_in(app, _user(db, role))
        assert client.get(DEFAULT).status_code == 403, role
        assert _post(client, DEFAULT, action="move_up", index="0").status_code == 403, role


def test_a_custom_role_with_assets_view_reaches_the_edit_page(app, db):
    desk = _custom_user(db, "Desk reader", {"assets": "view"})
    client = _signed_in(app, desk)
    assert client.get(EDIT).status_code == 200
    assert client.get(HOME).status_code == 200
    assert client.get(DEFAULT).status_code == 403


def test_staff_still_go_to_their_portal_not_to_home(app, db):
    response = _signed_in(app, _user(db, "staff")).get(HOME)
    assert response.status_code == 303 and response.headers["location"] == "/my-assets"


def test_the_edit_page_needs_a_signed_in_viewer(client):
    response = client.get(EDIT)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


def test_a_change_without_the_csrf_token_is_refused_and_saves_nothing(app, db):
    viewer = _user(db, "viewer")
    client = _signed_in(app, viewer)
    response = client.post(EDIT, data={"action": "move_up", "index": "0"})
    assert response.status_code == 403
    assert dashboards.own_row(db, viewer) is None


def test_home_shows_freshness_but_reserves_manage_for_unrestricted_admins(app, db, make_asset):
    from app.models import SourceRecord, utcnow

    asset = make_asset()
    integration = Integration(kind="intune", name="Laptop import", enabled=True, settings={})
    db.add(integration)
    db.flush()
    db.add(SourceRecord(asset_id=asset.id, source="intune", external_id="laptop",
                        integration_id=integration.id, synced_at=utcnow()))
    limited = _user(db, "admin")
    tag = tags.create_tag(db, "Laptops", "test")
    db.add(AssetTag(asset_id=asset.id, tag_id=tag.id))
    db.flush()
    tags.refresh_copies(db, [asset.id])
    paid_rows.set_limits(db, [tag.id], "test", user=limited)
    db.commit()
    for user, allowed in [(_user(db), False), (_user(db, "editor"), False),
                          (limited, False), (_user(db, "admin"), True)]:
        client = _signed_in(app, user)
        sources = one(document_fromstring(client.get(HOME).text).find_class("home-sources"), "sources")
        assert "Intune" in text(sources)
        assert bool(sources.xpath(".//a[@href='/integrations'][text()='Manage']")) is allowed
        assert client.get("/integrations").status_code == (200 if allowed else 403)


def test_home_layouts_use_notice_dates_and_label_expiring_assets(admin_client, db, make_contract, make_asset):
    from app.templating import fmt_date_dense

    today = today_utc()
    asset = make_asset(name="Expiring laptop", warranty_end=today)
    cases = [(-1, "bad", "Missed 1 day ago"), (0, "warn", "Due today"), (30, "warn", "30 days left"),
             (31, "info", "31 days left"), (90, "info", "90 days left")]
    contracts = [(make_contract(name=f"Notice {days}", end_date=today + timedelta(days=90),
                                notice_days=90-days), days, tone, label) for days, tone, label in cases]
    for custom in (False, True):
        if custom:
            _make_default(db, [{"kind": "renewals"}, {"kind": "expiring"}])
        doc = document_fromstring(admin_client.get("/?queue=renewals").text)
        cell = one(doc.xpath("//td[a[@href=$url]]", url=f"/assets/{asset.id}"), "asset")
        assert text(cell).startswith(f"{asset.asset_tag} · {asset.name}")
        for contract, days, tone, label in contracts:
            row = one(doc.xpath("//tr[.//a[@href=$url]]", url=f"/contracts/{contract.id}"), contract.name)
            badge = one(row.find_class("badge"), "notice countdown")
            assert text(badge) == label and tone in badge.classes
            assert fmt_date_dense(today + timedelta(days=days)) in text(badge.getparent())


def test_a_contract_renewal_tile_shows_the_contract_for_a_viewer(app, db):
    viewer = _user(db, "viewer")
    kind = next(iter(constants.CONTRACT_KINDS))
    db.add(Contract(name="Licence renewal", kind=kind, status="upcoming", end_date=today_utc() + timedelta(days=5)))
    db.commit()
    _make_own(db, viewer, [{"kind": "renewals"}])
    assert "Licence renewal" in _signed_in(app, viewer).get(HOME).text


def test_a_custom_dashboard_does_not_work_out_the_ready_made_tables(admin_client, db, monkeypatch):
    from app.reporting.routes import dashboard as dashboard_routes
    _make_default(db, [{"kind": "figure", "ref": "total"}])
    called = []
    monkeypatch.setattr(dashboard_routes.reports, "upcoming_renewals", lambda *a, **k: called.append("renewals") or [])
    monkeypatch.setattr(dashboard_routes, "expiring_rows", lambda *a, **k: called.append("expiring") or [])
    assert admin_client.get(HOME).status_code == 200
    assert called == []


def test_unicode_digits_and_double_signs_on_dashboard_edit_change_nothing(app, db, admin_client):
    viewer = _user(db, "viewer")
    _make_own(db, viewer, [{"kind": "figure", "ref": "total"}, {"kind": "figure", "ref": "no_owner"}])
    client = _signed_in(app, viewer)
    before = _tile_list(db, viewer)
    for fields in (
        {"action": "add", "kind": "trend", "trend": "vulnerabilities", "period": "²"},
        {"action": "move_up", "index": "²"},
        {"action": "move_up", "index": "--1"},
        {"action": "move_up", "index": "-"},
        {"action": "move_up", "index": "-²"},
        {"action": "layout", "order": "0,²", "count": "2"},
    ):
        response = _post(client, EDIT, **fields)
        assert response.status_code == 303, fields
        assert _tile_list(db, viewer) == before, fields
        assert "Nothing changed." in _text(client.get(EDIT)), fields
    assert _post(admin_client, DEFAULT, action="move_up", index="--1").status_code == 303
    assert _post(admin_client, DEFAULT, action="layout", order="0,²", count="2").status_code == 303


def test_home_attention_omits_contract_renewals_when_contracts_not_viewable(app, db, make_asset, make_contract):
    """#462: custom roles with assets:view and contracts:none do not see renewals_overdue or renewals_due in attention."""
    owner = _user(db, "viewer", "att.owner@example.test")
    make_asset(name="Overdue warranty", warranty_end=today_utc() - timedelta(days=5),
               owner=owner, classification="Internal")
    make_contract(name="Overdue contract", end_date=today_utc() - timedelta(days=5), notice_days=0)
    make_contract(name="Due contract", end_date=today_utc() + timedelta(days=5), notice_days=0)
    db.commit()

    assets_only = _custom_user(db, "Assets only attention", {"assets": "view"})
    # 1. Ready-limited Home
    page_ready = _signed_in(app, assets_only).get(HOME).text
    assert "Needs attention" in page_ready
    assert "Warranty expired" in page_ready
    assert "Renewals overdue" not in page_ready and "Renewals due" not in page_ready
    assert "1 asset finding affecting 1 asset" in page_ready

    # 2. Custom dashboard with an attention tile
    _make_own(db, assets_only, [{"kind": "attention", "size": "wide"}])
    page_tile = _signed_in(app, assets_only).get(HOME).text
    assert "Warranty expired" in page_tile
    assert "Renewals overdue" not in page_tile and "Renewals due" not in page_tile

    # 3. With contracts:view, renewals appear
    both = _custom_user(db, "Both attention", {"assets": "view", "contracts": "view"})
    _make_own(db, both, [{"kind": "attention", "size": "wide"}])
    page_both = _signed_in(app, both).get(HOME).text
    assert "Renewals overdue" in page_both and "Renewals due" in page_both


def test_home_leaver_without_deadlines(app, db, make_asset, admin_client):
    gone = _user(db)
    gone.is_active = False
    db.commit()
    make_asset(owner_id=gone.id)
    for source in ("ready", "custom"):
        if source == "custom":
            _make_default(db, [{"kind": "attention"}])
        page = admin_client.get(HOME).text
        assert "Nothing needs attention" not in page
        assert "Review suggestions" in page
        assert "/suggestions?check=leaver" in page


def test_home_open_repair_and_scoped_empty_inbox(app, db, make_asset, admin_client):
    from app.collaboration.services import suggestion_inbox
    from app.models import AssetRepair
    from app.platform.services import modules

    modules.save(db, {"repairs": True}, "test")
    asset = make_asset(owner_id=_admin(db).id)
    repair = AssetRepair(asset_id=asset.id, opened_by="test", sent_on=today_utc() - timedelta(days=45))
    db.add(repair)
    db.commit()
    suggestion_inbox.evaluate(db, asset.company_id, rule_keys=["repair_overdue"])
    db.commit()
    page = admin_client.get(HOME).text
    assert "Your inbox has open suggestions." not in page and "Nothing needs attention" not in page
    assert "No open suggestions in your view." not in page
    assert 'id="sugg-title"' not in page
    doc = document_fromstring(page)
    sugg_fig = one(doc.xpath("//nav[@data-home-queues]/a[@data-queue='suggestions']//span[@class='home-fig__n']"), "open suggestions figure")
    assert text(sugg_fig) == "1"
    sugg_card = one(doc.xpath("//section[@id='queue-suggestions']"), "suggestions queue card")
    assert "1 open case waiting in the suggestions inbox." in text(sugg_card)
    assert "/suggestions/inbox" in [a.get("href") for a in sugg_card.iter("a")]
    viewer = _custom_user(db, "Contracts alone", {"contracts": "view"})
    limited = _signed_in(app, viewer).get(HOME).text
    assert "Your inbox has open suggestions." not in limited
    assert "No open suggestions visible" in limited and " active asset" not in limited


def test_home_empty_and_unavailable_checks(admin_client, monkeypatch):
    from app.collaboration.services import home_suggestions, inbox_view

    def failed(*args):
        raise RuntimeError("unavailable")

    page = admin_client.get(HOME).text
    assert "No open suggestions visible. Last inbox check unconfirmed." in page
    assert "No open suggestions in your view." not in page
    monkeypatch.setattr(inbox_view, "fetch", failed)
    monkeypatch.setattr(home_suggestions, "preview", failed)
    page = admin_client.get(HOME).text
    assert "Live checks are unavailable." in page and "The suggestions inbox is unavailable." in page
    assert "Nothing needs attention" not in page and "No open suggestions visible" not in page
    assert "No open suggestions in your view." not in page
    sugg_card = one(document_fromstring(page).xpath("//section[@id='queue-suggestions']"), "suggestions queue card")
    assert "Some checks are unavailable." in text(sugg_card)


def _stat_links(page):
    links = {}
    for label, count, link in _stats(page):
        assert count.isdecimal() and label not in links, label
        links[label] = (int(count), link.get("href"))
    return links


def _asset_ids(doc):
    ids = []
    for cell in doc.find_class("c-name"):
        if cell.tag == "td":
            link = one(cell.xpath(".//a[@href]"), "asset name link")
            assert re.fullmatch(r"/assets/\d+", link.get("href"))
            ids.append(int(link.get("href").split("/")[-1]))
    return ids


def test_active_and_total_open_different_records(admin_client, make_asset):
    active = make_asset(name="Still assigned", lifecycle_stage="in_use")
    retired = make_asset(name="Retired kit", lifecycle_stage="retired")
    links = _stat_links(admin_client.get(HOME).text)
    for label, expected in (("Total assets", {active.id, retired.id}), ("Active assets", {active.id})):
        count, href = links[label]
        page = admin_client.get(href).text
        assert count == len(expected)
        assert set(_asset_ids(document_fromstring(page))) == expected
        if label == "Active assets":
            assert 'name="stage"' in page and "In use" in page


def test_home_bounded_previews_match_full_reports(db, make_asset, make_contract, admin_client):
    from app.reporting.routes import dashboard
    from app.reporting.services import reports

    assert dashboard.expiring_rows(db) == dashboard.renewal_rows(db) == []
    day = today_utc()
    for i in range(15):
        due = day - timedelta(days=i % 3)
        make_asset(warranty_end=due, support_end=due, end_of_life=due)
        make_contract(name="Same name", end_date=due)
    make_asset(lifecycle_stage="retired", warranty_end=day - timedelta(days=90))
    full = []
    for field, label in dashboard._EXPIRING_FIELDS:
        assets = reports.expiring_assets(db, field, constants.WARNING_DAYS)
        assert len(assets) == 15
        full.extend((getattr(a, field), a.asset_tag, label) for a in assets)
    full.sort(key=lambda row: row[:2])
    assert [(r["date"], r["asset"].asset_tag, r["label"]) for r in dashboard.expiring_rows(db)] == full[:10]
    contracts = reports.upcoming_renewals(db, constants.WARNING_DAYS)
    assert len(contracts) == 15
    expected = sorted(contracts, key=lambda c: (c.end_date, c.name, c.id))[:10]
    assert [row["contract"] for row in dashboard.renewal_rows(db)] == expected
    # The asset export also includes the retired record. Each file has a header.
    for kind, count in (("assets", 16), ("contracts", 15)):
        response = admin_client.get(f"/export/{kind}.csv")
        assert response.status_code == 200
        assert len(response.text.splitlines()) == count + 1


def test_home_limits_all_four_queries_before_loading(app, db, admin_client):
    from sqlalchemy import event

    def record(conn, cursor, statement, params, context, many):
        if 'COLLATE "C"' in statement or "ORDER BY contracts.end_date, contracts.name, contracts.id" in statement:
            statements.append((statement, params))

    for custom in (False, True):
        if custom:
            _make_default(db, [{"kind": "expiring"}, {"kind": "renewals"}])
        statements = []
        event.listen(app.state.engine, "before_cursor_execute", record)
        try:
            assert admin_client.get(HOME).status_code == 200
        finally:
            event.remove(app.state.engine, "before_cursor_execute", record)
        assert len(statements) == 4
        assert all("LIMIT" in sql and 10 in params.values() for sql, params in statements)


def test_home_distinguishes_findings_assets_and_contracts(admin_client, make_asset, make_contract):
    asset = make_asset(name="Two gaps", owner_id=None, classification=None)
    make_contract(name="Late renewal", status="upcoming", end_date=today_utc() - timedelta(days=1))
    doc = document_fromstring(admin_client.get(HOME).text)
    heading = one(doc.xpath("//h1[@id='home-title']"), "home greeting")
    assert text(heading).startswith("Hello, ")
    priority = one(doc.xpath("//section[@class='dawn']//a[contains(@class,'dawn__priority')][@href='/contracts?due=overdue']"), "priority link")
    assert text(priority) == "Renewals overdue"
    findings = doc.xpath("//a[@href='/assets?filter=no_owner&filter=unclassified']")
    assert "2 asset findings affecting 1 asset" in map(text, findings)
    result = admin_client.get("/assets?filter=no_owner&filter=unclassified")
    assert result.status_code == 200 and f"/assets/{asset.id}" in result.text


def test_home_queue_switch_marks_the_chosen_queue_and_hides_the_others(admin_client, db, make_asset):
    """#628: the strip's first three figures are the queue switch; the server renders all three, the chosen one visible."""
    make_asset(name="Plain laptop")
    for queue in ("attention", "suggestions", "renewals"):
        doc = document_fromstring(admin_client.get(f"{HOME}?queue={queue}").text)
        current = doc.xpath("//nav[@data-home-queues]/a[@aria-current='true']")
        assert [a.get("data-queue") for a in current] == [queue]
        assert [p.get("id") for p in doc.find_class("home-queue") if p.get("hidden") is None] == [f"queue-{queue}"]
    doc = document_fromstring(admin_client.get(f"{HOME}?queue=nonsense").text)
    assert [a.get("data-queue") for a in doc.xpath("//nav[@data-home-queues]/a[@aria-current='true']")] == ["attention"]


# ---- after 3.19.1: a register with no assets says where the first records come from ----

FIRST_STEPS = ["/integrations", "/admin/people-import", "/import/assets", "/help/setting-up"]


def _attention_links(client) -> tuple[str, list[str]]:
    card = one(document_fromstring(client.get(HOME).text).xpath("//section[@id='queue-attention']"), "attention card")
    return text(card), [a.get("href") for a in card.iter("a")]


def _first_steps_reader(app, db, role: str) -> TestClient:
    person = User(email=f"first-{role}@example.test", display_name=role, role=role, is_active=True)
    db.add(person)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    client.post(f"/test/sign-in/{person.id}")
    return client


def test_an_empty_register_offers_an_admin_the_ways_to_fill_it(admin_client):
    words, links = _attention_links(admin_client)
    assert "The register has no assets yet." in words and links == FIRST_STEPS


def test_an_empty_register_offers_each_role_only_what_it_may_do(app, db):
    words, links = _attention_links(_first_steps_reader(app, db, "editor"))
    assert "The register has no assets yet." in words and links == ["/import/assets"]
    words, links = _attention_links(_first_steps_reader(app, db, "viewer"))
    assert "no assets yet" not in words and links == []


def test_a_register_with_an_asset_offers_no_first_steps(admin_client, make_asset):
    make_asset()
    words, links = _attention_links(admin_client)
    assert "no assets yet" not in words and "/integrations" not in links
