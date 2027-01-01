"""Wave 11 Slice 11.1: preserved asset short links (/a/{tag}), read-only historical stock-take counts
(/reports/historical-counts), clearing historical missing marks, and 404s for retired stock-take,
stockroom, label-printing, and Lenovo warranty routes."""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.models import Asset, CustomRole, Location, StockTake, StockTakeItem, StockTakeResult, User, utcnow
from app.platform.services import companies
from app.register.services import asset_merge, tags
from tests import paid_rows


def _client(app, user: User) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    c.csrf_token = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return c


def _make_user(db, email: str, role: str, *, company_id: int | None = None, custom_role_id: int | None = None) -> User:
    u = User(
        email=email,
        display_name=email.split("@")[0].title(),
        role=role,
        company_id=company_id if company_id is not None else companies.first_company(db).id,
        custom_role_id=custom_role_id,
        is_active=True,
    )
    db.add(u)
    db.commit()
    return u


def _make_role(db, name: str, *, areas: dict[str, str] | None = None, actions: list[str] | None = None) -> CustomRole:
    role = CustomRole(
        name=name,
        name_key=name.lower(),
        permissions={"areas": areas or {}, "actions": actions or []},
    )
    db.add(role)
    db.commit()
    return role


@pytest.mark.parametrize("method,path", [
    ("GET", "/stock-takes"),
    ("POST", "/stock-takes/new"),
    ("GET", "/stock"),
    ("POST", "/stock/levels"),
    ("GET", "/labels"),
    ("GET", "/labels/preview.pdf"),
    ("POST", "/labels.pdf"),
    ("GET", "/admin/warranty"),
    ("POST", "/admin/warranty"),
    ("POST", "/admin/warranty/run"),
])
def test_retired_routes_return_404(admin_client, method, path):
    if method == "GET":
        resp = admin_client.get(path)
    else:
        resp = admin_client.post(path, data={"csrf_token": admin_client.csrf_token})
    assert resp.status_code == 404, (method, path, resp.status_code)


def test_short_link_redirects_viewers_and_follows_merged_survivor(app, db, make_asset):
    viewer = _make_user(db, "viewer@shortlink.test", "viewer")
    editor = _make_user(db, "editor@shortlink.test", "editor")
    asset = make_asset(name="Primary laptop")
    dup = make_asset(name="Duplicate laptop")
    old_tag = dup.asset_tag
    asset_merge.merge(db, dup, asset, editor)
    db.commit()

    client = _client(app, viewer)
    direct = client.get(f"/a/{asset.asset_tag.lower()}")
    assert direct.status_code == 303 and direct.headers["location"] == f"/assets/{asset.id}"

    merged = client.get(f"/a/{old_tag}")
    assert merged.status_code == 303 and merged.headers["location"] == f"/assets/{asset.id}"
    assert f"{old_tag} was merged into {asset.asset_tag}." in client.get(f"/assets/{asset.id}").text


def test_short_link_lets_staff_confirm_own_device_and_hides_others(app, db, make_asset):
    owner = _make_user(db, "owner@shortlink.test", "staff")
    other = _make_user(db, "other@shortlink.test", "staff")
    asset = make_asset(name="Staff laptop", owner_id=owner.id)
    db.commit()

    other_client = _client(app, other)
    assert other_client.get(f"/a/{asset.asset_tag}").status_code == 404
    assert other_client.post(
        f"/a/{asset.asset_tag}/confirm",
        data={"csrf_token": other_client.csrf_token},
    ).status_code == 404

    owner_client = _client(app, owner)
    page = owner_client.get(f"/a/{asset.asset_tag}")
    assert page.status_code == 200 and "Do you have this device?" in page.text
    # Missing CSRF token is refused.
    assert owner_client.post(f"/a/{asset.asset_tag}/confirm", data={}).status_code == 403
    confirm = owner_client.post(
        f"/a/{asset.asset_tag}/confirm",
        data={"csrf_token": owner_client.csrf_token},
    )
    assert confirm.status_code == 303 and confirm.headers["location"] == "/my-assets"
    db.refresh(asset)
    assert asset.last_reviewed is not None


def test_short_link_refuses_staff_confirmation_on_retired_asset(app, db, make_asset):
    owner = _make_user(db, "retired-owner@shortlink.test", "staff")
    retired = make_asset(name="Retired laptop", owner_id=owner.id, lifecycle_stage="retired")
    db.commit()

    client = _client(app, owner)
    page = client.get(f"/a/{retired.asset_tag}")
    assert page.status_code == 200 and 'action="/a/' not in page.text
    resp = client.post(
        f"/a/{retired.asset_tag}/confirm",
        data={"csrf_token": client.csrf_token},
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/my-assets"
    db.refresh(retired)
    assert retired.last_reviewed is None


def test_short_link_enforces_company_and_tag_isolation(app, db, make_asset):
    other_co = paid_rows.create_company(db, "Other Co", "tests")
    db.commit()
    other_viewer = _make_user(db, "other-viewer@shortlink.test", "viewer", company_id=other_co.id)
    other_staff = _make_user(db, "other-staff@shortlink.test", "staff", company_id=other_co.id)
    limited = _make_user(db, "limited@shortlink.test", "viewer")
    allowed_tag = tags.create_tag(db, "Allowed", "tests")
    visible = make_asset(name="Visible kit")
    hidden = make_asset(name="Hidden kit")
    tags.apply_form_tags(db, visible, "Allowed")
    paid_rows.set_limits(db, [allowed_tag.id], "tests", user=limited)
    db.commit()

    assert _client(app, limited).get(f"/a/{visible.asset_tag}").status_code == 303
    assert _client(app, limited).get(f"/a/{hidden.asset_tag}").status_code == 404
    assert _client(app, other_viewer).get(f"/a/{visible.asset_tag}").status_code == 404
    other_staff_client = _client(app, other_staff)
    assert other_staff_client.get(f"/a/{visible.asset_tag}").status_code == 404
    assert other_staff_client.post(
        f"/a/{visible.asset_tag}/confirm",
        data={"csrf_token": other_staff_client.csrf_token},
    ).status_code == 404


def test_historical_counts_list_and_detail_are_read_only_and_scoped(app, db, admin_client, make_asset):
    other_co = paid_rows.create_company(db, "Foreign Co", "tests")
    loc = Location(name="Bristol Archive")
    db.add(loc)
    db.flush()
    visible = make_asset(name="Visible Server", location_id=loc.id)
    hidden = make_asset(name="Hidden Laptop", location_id=loc.id)
    foreign = make_asset(name="Foreign Switch", location_id=loc.id, company_id=other_co.id)
    srv_tag = tags.create_tag(db, "Servers", "tests")
    tags.apply_form_tags(db, visible, "Servers")
    limited = _make_user(db, "limited@counts.test", "viewer")
    paid_rows.set_limits(db, [srv_tag.id], "tests", user=limited)

    now = utcnow()
    take = StockTake(
        company_id=visible.company_id,
        location_id=loc.id,
        location_name=loc.name,
        status="finished",
        started_by="admin@example.test",
        started_at=now,
        finished_by="admin@example.test",
        finished_at=now,
        snapshot_at=now,
    )
    db.add(take)
    db.flush()
    db.add_all([
        StockTakeItem(stock_take_id=take.id, asset_id=visible.id, asset_tag=visible.asset_tag,
                      seen_at=now, seen_by="admin@example.test", how="typed"),
        StockTakeResult(stock_take_id=take.id, asset_id=visible.id, outcome="found",
                        asset_tag=visible.asset_tag, asset_name=visible.name, location_name=loc.name,
                        seen_at=now, seen_by="admin@example.test", how="typed"),
        StockTakeResult(stock_take_id=take.id, asset_id=hidden.id, outcome="missing",
                        asset_tag=hidden.asset_tag, asset_name=hidden.name, location_name=loc.name),
        StockTakeResult(stock_take_id=take.id, asset_id=foreign.id, outcome="found",
                        asset_tag=foreign.asset_tag, asset_name=foreign.name, location_name=loc.name),
        StockTakeResult(stock_take_id=take.id, asset_id=None, outcome="removed",
                        asset_tag="OLD-DEL-1", asset_name="Deleted asset", location_name=loc.name),
    ])
    db.commit()

    # Admin sees 3 visible rows (visible + hidden + deleted), never the foreign company's row.
    listing = admin_client.get("/reports/historical-counts")
    assert listing.status_code == 200 and "Bristol Archive" in listing.text
    assert f"/reports/historical-counts/{take.id}" in listing.text
    assert '<td class="num">3</td>' in listing.text
    assert 'aria-current="page"' in listing.text  # active Inventory rail/panel nav="assets"

    detail = admin_client.get(f"/reports/historical-counts/{take.id}")
    assert detail.status_code == 200
    assert visible.asset_tag in detail.text and hidden.asset_tag in detail.text
    assert "OLD-DEL-1" in detail.text and foreign.asset_tag not in detail.text

    # Tag-limited reader sees count=1 on the list (no deleted-row or hidden-asset count leak) and only visible on detail.
    lim_client = _client(app, limited)
    lim_list = lim_client.get("/reports/historical-counts")
    assert lim_list.status_code == 200 and '<td class="num">1</td>' in lim_list.text
    lim_detail = lim_client.get(f"/reports/historical-counts/{take.id}")
    assert lim_detail.status_code == 200
    assert visible.asset_tag in lim_detail.text
    assert hidden.asset_tag not in lim_detail.text and "OLD-DEL-1" not in lim_detail.text and foreign.asset_tag not in lim_detail.text

    staff = _make_user(db, "staff@counts.test", "staff")
    assert _client(app, staff).get("/reports/historical-counts").status_code == 403


@pytest.mark.parametrize("snapshot", [True, False])
def test_historical_totals_only_count_deleted_rows_visible_in_detail(db, admin_client, make_asset, snapshot):
    other = paid_rows.create_company(db, "Other Co", "tests")
    ours = make_asset()
    foreign = make_asset(company_id=other.id)
    take = StockTake(company_id=ours.company_id, status="finished", snapshot_at=utcnow() if snapshot else None)
    db.add(take)
    db.flush()
    for asset_id, tag in [(foreign.id, "FOREIGN"), (None, "DELETED")]:
        if snapshot:
            db.add(StockTakeResult(stock_take_id=take.id, asset_id=asset_id, asset_tag=tag, outcome="removed"))
        else:
            db.add(StockTakeItem(stock_take_id=take.id, asset_id=asset_id, asset_tag=tag))
    db.commit()
    detail = admin_client.get(f"/reports/historical-counts/{take.id}")
    assert detail.status_code == 200 and "DELETED" not in detail.text and "FOREIGN" not in detail.text
    assert '<td class="num">0</td>' in admin_client.get("/reports/historical-counts").text


def test_historical_totals_prefer_recorded_results_even_without_snapshot_date(db, admin_client, make_asset):
    asset = make_asset()
    take = StockTake(company_id=asset.company_id, status="finished")
    db.add(take)
    db.flush()
    db.add(StockTakeResult(stock_take_id=take.id, asset_id=None, asset_tag="DELETED", outcome="removed"))
    db.commit()
    detail = admin_client.get(f"/reports/historical-counts/{take.id}")
    assert detail.status_code == 200 and "DELETED" in detail.text
    assert '<td class="num">1</td>' in admin_client.get("/reports/historical-counts").text


def test_custom_role_permissions_on_short_links_historical_counts_and_missing_clear(app, db, make_asset):
    asset_view_role = _make_role(db, "Asset Reader", areas={"assets": "view"})
    asset_edit_role = _make_role(db, "Asset Editor", areas={"assets": "edit"})
    contracts_only_role = _make_role(db, "Contract Reader", areas={"contracts": "view"})

    reader = _make_user(db, "cr-view@counts.test", "custom", custom_role_id=asset_view_role.id)
    editor = _make_user(db, "cr-edit@counts.test", "custom", custom_role_id=asset_edit_role.id)
    contracts = _make_user(db, "cr-con@counts.test", "custom", custom_role_id=contracts_only_role.id)

    take = StockTake(company_id=reader.company_id, location_name="HQ", status="finished", started_by="admin@example.test")
    db.add(take)
    db.flush()
    asset = make_asset(name="Custom role laptop", missing_since=date(2026, 2, 1), missing_stock_take_id=take.id)
    db.commit()

    reader_client = _client(app, reader)
    editor_client = _client(app, editor)
    contracts_client = _client(app, contracts)

    # Custom role with assets: view (without see_reports) reaches GET on historical counts and /a/{tag}.
    from app.platform.services import permissions as perm_service

    assert perm_service.rule_for("HEAD", "/reports/historical-counts") == perm_service.rule_for(
        "GET", "/reports/historical-counts"
    )
    assert reader_client.get("/reports/historical-counts").status_code == 200
    assert reader_client.get(f"/reports/historical-counts/{take.id}").status_code == 200
    assert reader_client.get(f"/a/{asset.asset_tag}").status_code == 303
    assert reader_client.post(
        f"/assets/{asset.id}/missing/clear",
        data={"csrf_token": reader_client.csrf_token},
    ).status_code == 403

    # Custom role without assets: view is blocked on historical counts and gets 404 on /a/{tag}.
    assert contracts_client.get("/reports/historical-counts").status_code == 403
    assert contracts_client.get(f"/a/{asset.asset_tag}").status_code == 404

    # Custom role with assets: edit clears missing mark (and requires CSRF).
    assert editor_client.post(f"/assets/{asset.id}/missing/clear", data={}).status_code == 403
    assert editor_client.post(
        f"/assets/{asset.id}/missing/clear",
        data={"csrf_token": editor_client.csrf_token},
    ).status_code == 303


def test_clear_missing_mark_works_for_editor_and_respects_roles_and_tags(app, db, make_asset):
    editor = _make_user(db, "editor@missing.test", "editor")
    viewer = _make_user(db, "viewer@missing.test", "viewer")
    limited_editor = _make_user(db, "limed@missing.test", "editor")
    other_tag = tags.create_tag(db, "Other", "tests")
    paid_rows.set_limits(db, [other_tag.id], "tests", user=limited_editor)

    take = StockTake(location_name="Office", status="finished", started_by=editor.email)
    db.add(take)
    db.flush()
    asset = make_asset(name="Missing scanner", missing_since=date(2026, 1, 10), missing_stock_take_id=take.id)
    db.commit()

    viewer_client = _client(app, viewer)
    assert viewer_client.post(
        f"/assets/{asset.id}/missing/clear",
        data={"csrf_token": viewer_client.csrf_token},
    ).status_code == 403

    lim_client = _client(app, limited_editor)
    assert lim_client.post(
        f"/assets/{asset.id}/missing/clear",
        data={"csrf_token": lim_client.csrf_token},
    ).status_code == 404

    ed_client = _client(app, editor)
    assert ed_client.post(f"/assets/{asset.id}/missing/clear", data={}).status_code == 403
    resp = ed_client.post(
        f"/assets/{asset.id}/missing/clear",
        data={"csrf_token": ed_client.csrf_token},
    )
    assert resp.status_code == 303 and resp.headers["location"] == f"/assets/{asset.id}"
    db.expire_all()
    refreshed = db.get(Asset, asset.id)
    assert refreshed.missing_since is None and refreshed.missing_stock_take_id is None
