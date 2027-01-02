"""Tests for Wave 9 Slice 9.1: Unified My items Action Hub (#637, DDR-038)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app import security
from app.collaboration.services import my_items_hub
from app.models import (
    AccessLimit,
    Asset,
    AssetCheckout,
    AssetConfirmation,
    AssetMove,
    AssetTag,
    Company,
    CustomRole,
    Tag,
    User,
    today_utc,
    utcnow,
)
from app.platform import extensions
from app.platform.services import entitlements as ent_service, permissions


def _user(db, email: str, role: str = "staff", *, company_id: int | None = None, **kw) -> User:
    if company_id is not None:
        kw["company_id"] = company_id
    user = User(
        email=email,
        display_name=email.split("@")[0].title(),
        role=role,
        is_active=True,
        password_hash=security.hash_password("password 123456"),
        **kw,
    )
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    r = client.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    client.csrf_token = r.json()["csrf"]
    return client


def test_my_items_tabs_actions_assets_and_recent_activity(app, db, make_asset):
    staff = _user(db, "staff.hub@example.test", "staff")
    due = make_asset(name="Due Laptop", owner_id=staff.id)
    due.next_review = today_utc() - timedelta(days=2)
    due.last_reviewed = today_utc() - timedelta(days=400)
    ok = make_asset(name="Fresh Monitor", owner_id=staff.id)
    ok.next_review = today_utc() + timedelta(days=180)
    ok.last_reviewed = today_utc() - timedelta(days=5)
    db.add(AssetConfirmation(
        asset_id=ok.id, confirmed_at=utcnow(), kind="owner", user_id=staff.id, actor=staff.email,
    ))
    db.add(AssetCheckout(
        asset_id=ok.id, user_id=staff.id, recipient_email=staff.email, recipient_name=staff.display_name,
        checked_out_at=utcnow() - timedelta(days=2),
        checked_out_by="admin@example.test", accepted_at=utcnow() - timedelta(days=1),
    ))
    # Received move appears; cancelled move (status="done") MUST NOT appear as Received
    db.add(AssetMove(
        asset_id=ok.id, to_user_id=staff.id, moved_on=today_utc() - timedelta(days=3),
        status="received", received_by=staff.email, received_at=utcnow() - timedelta(hours=3),
    ))
    cancelled_asset = make_asset(name="Cancelled Delivery Phone", owner_id=staff.id)
    db.add(AssetMove(
        asset_id=cancelled_asset.id, to_user_id=staff.id, moved_on=today_utc() - timedelta(days=4),
        status="done", received_by=staff.email, received_at=utcnow() - timedelta(hours=2),
    ))
    db.commit()

    client = _signed_in(app, staff)

    # All tab shows tab bar with counts and both assets
    r_all = client.get("/my-assets")
    assert r_all.status_code == 200
    doc_all = document_fromstring(r_all.text)
    assert not doc_all.xpath("//*[@style]")
    tabs = doc_all.xpath("//nav[contains(@class, 'my-hub-tabs')]//a")
    assert len(tabs) == 4
    assert "Due Laptop" in r_all.text and "Fresh Monitor" in r_all.text

    # Needs action tab focuses strictly on due confirmations (and retains staff Device details disclosure)
    r_act = client.get("/my-assets?tab=actions")
    assert r_act.status_code == 200
    assert "Due Laptop" in r_act.text
    assert "Device details" in r_act.text
    assert "Fresh Monitor" not in r_act.text
    for banned in ("Dashboard", "Audit log", "Inventory", "Directory", "Governance"):
        assert banned not in r_act.text

    # My assets & loans tab preserves tab=assets in list controls
    r_assets = client.get("/my-assets?tab=assets&q=Due")
    assert r_assets.status_code == 200
    assert "Due Laptop" in r_assets.text
    assert "Fresh Monitor" not in r_assets.text

    # Recent activity tab shows owner confirmation, accepted checkout & received move — NOT cancelled move
    r_recent = client.get("/my-assets?tab=recent")
    assert r_recent.status_code == 200
    assert "Fresh Monitor" in r_recent.text
    assert "Owner confirmation" in r_recent.text
    assert "Device checkout" in r_recent.text
    assert "Delivery receipt" in r_recent.text
    assert "Cancelled Delivery Phone" not in r_recent.text
    doc_recent = document_fromstring(r_recent.text)
    assert not doc_recent.xpath("//a[starts-with(@href, '/assets/')]")

    # Viewer DOES get /assets/ link on recent activity
    viewer = _user(db, "viewer.hub@example.test", "viewer")
    v_asset = make_asset(name="Viewer Server", owner_id=viewer.id)
    db.add(AssetConfirmation(
        asset_id=v_asset.id, confirmed_at=utcnow(), kind="owner", user_id=viewer.id, actor=viewer.email,
    ))
    db.commit()
    v_recent = _signed_in(app, viewer).get("/my-assets?tab=recent")
    assert v_recent.status_code == 200
    assert f'/assets/{v_asset.id}' in v_recent.text

    # Staff still gets 403 on register/admin routes
    assert client.get("/assets").status_code == 403
    assert client.get("/admin/users").status_code == 403


def test_my_items_recent_activity_isolates_companies_demoted_staff_and_tags(app, db, make_asset):
    co_b = Company(name="Company B Hub", name_key="company b hub")
    db.add(co_b)
    db.flush()
    user_a = _user(db, "shared.actor@example.test", "viewer", company_id=1)
    other_owner = _user(db, "other.owner@example.test", "viewer", company_id=1)
    asset_b = Asset(asset_tag="CB-900", name="Secret Company B Laptop", category="hardware",
                    lifecycle_stage="in_use", company_id=co_b.id)
    db.add(asset_b)
    db.flush()
    # Cross-company confirmation, checkout, and move must never leak
    db.add(AssetConfirmation(
        asset_id=asset_b.id, confirmed_at=utcnow(), kind="owner", user_id=user_a.id, actor=user_a.email,
    ))
    db.add(AssetCheckout(
        asset_id=asset_b.id, user_id=user_a.id, recipient_email=user_a.email, recipient_name=user_a.display_name,
        checked_out_at=utcnow(),
        checked_out_by="admin@example.test", accepted_at=utcnow(),
    ))
    db.add(AssetMove(
        asset_id=asset_b.id, to_user_id=user_a.id, moved_on=today_utc(),
        status="received", received_by=user_a.email, received_at=utcnow(),
    ))
    db.commit()

    r = _signed_in(app, user_a).get("/my-assets?tab=recent")
    assert r.status_code == 200
    assert "Secret Company B Laptop" not in r.text

    # Demoted former editor -> staff must NOT see other people's register assets OR non-owner confirmations
    demoted = _user(db, "demoted.staff@example.test", "staff", company_id=1)
    other_asset = make_asset(name="Executive Vault Server", owner_id=other_owner.id)
    own_for_ed_conf = make_asset(name="Editor Confirmed Laptop", owner_id=demoted.id)
    db.add(AssetConfirmation(
        asset_id=other_asset.id, confirmed_at=utcnow(), kind="editor", user_id=demoted.id, actor=demoted.email,
    ))
    db.add(AssetConfirmation(
        asset_id=own_for_ed_conf.id, confirmed_at=utcnow(), kind="editor", user_id=demoted.id, actor=demoted.email,
    ))
    # Custom role WITHOUT assets:view must also be restricted to their own items in Recent activity
    no_assets_role = CustomRole(
        name="Hub No Assets",
        name_key="hub no assets",
        permissions=permissions.to_json(permissions.clean({"areas": {}, "actions": []})),
    )
    db.add(no_assets_role)
    db.flush()
    no_assets_user = _user(db, "noassets.hub@example.test", "custom", custom_role_id=no_assets_role.id)
    db.add(AssetConfirmation(
        asset_id=other_asset.id, confirmed_at=utcnow(), kind="owner", user_id=no_assets_user.id, actor=no_assets_user.email,
    ))
    db.commit()
    r_dem = _signed_in(app, demoted).get("/my-assets?tab=recent")
    assert r_dem.status_code == 200
    assert "Executive Vault Server" not in r_dem.text
    assert "Editor Confirmed Laptop" not in r_dem.text
    r_na = _signed_in(app, no_assets_user).get("/my-assets?tab=recent")
    assert r_na.status_code == 200
    assert "Executive Vault Server" not in r_na.text

    # Tag-limited viewer calling recent_activity() directly must not see assets outside tag scope
    tag_ok = Tag(name="Allowed Tag", name_key="allowed tag")
    tag_hidden = Tag(name="Hidden Tag", name_key="hidden tag")
    db.add_all([tag_ok, tag_hidden])
    db.flush()
    limited_role = CustomRole(
        name="Tagged Hub Viewer",
        name_key="tagged hub viewer",
        permissions=permissions.to_json(permissions.clean({"areas": {"assets": "view"}, "actions": []})),
    )
    db.add(limited_role)
    db.flush()
    tagged_user = _user(db, "tagged.hub@example.test", "custom", custom_role_id=limited_role.id)
    db.add(AccessLimit(user_id=tagged_user.id, tag_id=tag_ok.id))
    hidden_asset = make_asset(name="Hidden Tag Server", owner_id=tagged_user.id)
    db.add(AssetTag(asset_id=hidden_asset.id, tag_id=tag_hidden.id))
    db.add(AssetConfirmation(
        asset_id=hidden_asset.id, confirmed_at=utcnow(), kind="owner", user_id=tagged_user.id, actor=tagged_user.email,
    ))
    db.commit()
    items = my_items_hub.recent_activity(db, tagged_user, None, can_view_assets=True)
    assert all("Hidden Tag Server" not in i.summary for i in items)


def test_my_items_extension_provider_live_http_entitlement_and_url_sanitization(app, db, monkeypatch):
    staff = _user(db, "ext.staff@example.test", "staff")
    viewer = _user(db, "ext.viewer@example.test", "viewer")

    def fake_provider(db_, user_, *, kind="pending"):
        if kind == "recent":
            return [
                my_items_hub.RecentActivityItem(
                    at=datetime.now(timezone.utc),  # aware datetime must normalize cleanly
                    kind_label="Ownership response",
                    summary="Payroll Sync Automation",
                    outcome_label="Confirmed",
                    href="/identities/1",
                )
            ]
        return [
            my_items_hub.ActionQueue(
                key="test_req",
                title="Ownership requests",
                badge_text="1 waiting",
                items=(
                    my_items_hub.ActionItem(
                        item_id="1",
                        title="Payroll App",
                        subtitle="Suggested owner",
                        href="/\t/evil.example/phish",
                        buttons=(
                            my_items_hub.ActionButton(
                                label="BadCtrl",
                                action_url="/\n/evil.example/steal",
                                aria_label="BadCtrl Payroll App",
                            ),
                            my_items_hub.ActionButton(
                                label="BadProto",
                                action_url="//evil.example/steal",
                                aria_label="BadProto Payroll App",
                            ),
                            my_items_hub.ActionButton(
                                label="Confirm",
                                action_url="/my-assets",
                                aria_label="Confirm Payroll App",
                                fields=(("csrf_token", "forged"), ("decision", "accept")),
                            ),
                        ),
                    ),
                ),
            )
        ]

    spec = extensions.ProviderSpec(fake_provider, entitlement="intelligence")
    monkeypatch.setattr(extensions.ExtensionRegistry, "my_items_providers", lambda self: [spec])

    # Denied when entitlement cannot read (both pending & recent)
    ro_denied = ent_service.CORE_ONLY
    assert my_items_hub.collect_extension_queues(db, staff, ro_denied) == []
    assert my_items_hub.collect_extension_queues(db, staff, None) == []
    assert my_items_hub.recent_activity(db, staff, ro_denied, can_view_assets=False) == []

    # Allowed when read+write entitled; control-char/protocol URLs & forged csrf_token stripped
    assert my_items_hub._safe_rel_path("/my-assets\r\nX-Injected: 1") is None
    assert my_items_hub._safe_rel_path("/my-assets/a\\b") is None
    full_ent = ent_service.EntitlementState(edition="commercial", modules=frozenset({"intelligence"}))
    queues = my_items_hub.collect_extension_queues(db, staff, full_ent)
    assert len(queues) == 1
    item = queues[0].items[0]
    assert item.href is None
    assert len(item.buttons) == 1
    assert item.buttons[0].action_url == "/my-assets"
    assert item.buttons[0].fields == (("decision", "accept"),)

    # Expired read-only entitlement strips POST buttons
    ro_only = ent_service.EntitlementState(
        edition="commercial", read_only_modules=frozenset({"intelligence"}), status="expired",
    )
    ro_queues = my_items_hub.collect_extension_queues(db, staff, ro_only)
    assert len(ro_queues) == 1 and ro_queues[0].items[0].buttons == ()

    # Staff-safe contract strips extension hrefs even when relative
    recent_staff = my_items_hub.recent_activity(db, staff, full_ent, can_view_assets=False)
    assert len(recent_staff) == 1 and recent_staff[0].href is None
    recent_viewer = my_items_hub.recent_activity(db, viewer, full_ent, can_view_assets=True)
    assert len(recent_viewer) == 1 and recent_viewer[0].href == "/identities/1"

    # End-to-end live HTTP test via /my-assets?tab=actions and ?tab=recent (verifies entitlements.current(request)!)
    monkeypatch.setattr(ent_service, "current", lambda req, **kw: full_ent)
    c_staff = _signed_in(app, staff)
    r_http = c_staff.get("/my-assets?tab=actions")
    assert r_http.status_code == 200
    assert "Ownership requests" in r_http.text
    assert "Payroll App" in r_http.text
    assert "evil.example" not in r_http.text
    assert 'value="forged"' not in r_http.text

    r_http_recent = c_staff.get("/my-assets?tab=recent")
    assert r_http_recent.status_code == 200
    assert "Payroll Sync Automation" in r_http_recent.text
    assert "/identities/1" not in r_http_recent.text
