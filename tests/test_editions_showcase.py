"""Tests for the Core vs. Assizio Intelligence showcase (DDR-052): /editions and Settings -> Connectors."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.models import CustomRole, User
from app.platform.services import editions_catalog, entitlements


def _sign_in(app, db, *, role: str, email: str, custom_role_id: int | None = None) -> TestClient:
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, custom_role_id=custom_role_id)
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    resp = c.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    return c


def test_editions_page_access_by_role(app, db, client, admin_client):
    assert client.get("/editions").status_code == 303
    staff = _sign_in(app, db, role="staff", email="staff-ed@example.test")
    viewer = _sign_in(app, db, role="viewer", email="viewer-ed@example.test")
    editor = _sign_in(app, db, role="editor", email="editor-ed@example.test")
    assert staff.get("/editions").status_code == 403
    for c in (viewer, editor, admin_client):
        resp = c.get("/editions")
        assert resp.status_code == 200
        assert "Editions" in resp.text
        assert "Assizio Core" in resp.text
        assert "Assizio Intelligence" in resp.text
        assert "Assizio Identity" not in resp.text
        assert "multi-company" not in resp.text.lower()
        assert "Core vs. Assizio Intelligence at a glance" in resp.text
        assert "img/editions/blast-radius-light.webp" in resp.text
        assert "img/editions/blast-radius-dark.webp" in resp.text
        assert "img/editions/identities-light.webp" in resp.text
        assert "img/editions/identities-dark.webp" in resp.text


def test_editions_page_accessible_to_custom_role(app, db):
    role = CustomRole(name="Asset Reader", name_key="asset reader", permissions={"areas": {"assets": "view"}, "actions": []})
    db.add(role)
    db.commit()
    custom_client = _sign_in(app, db, role="custom", email="custom-ed@example.test", custom_role_id=role.id)
    resp = custom_client.get("/editions")
    assert resp.status_code == 200
    assert "Editions" in resp.text


def test_help_index_links_editions_for_non_staff_only(app, db, admin_client):
    staff = _sign_in(app, db, role="staff", email="staff-help@example.test")
    viewer = _sign_in(app, db, role="viewer", email="viewer-help@example.test")
    assert 'href="/editions"' not in staff.get("/help").text
    assert 'href="/editions"' in viewer.get("/help").text
    assert 'href="/editions"' in admin_client.get("/help").text
    assert "Assizio Identity" not in viewer.get("/help").text


def test_modules_page_shows_editions_tab(admin_client):
    resp = admin_client.get("/admin/modules")
    assert resp.status_code == 200
    assert 'href="/editions"' in resp.text


def test_connectors_page_shows_unentitled_addon_group_only(admin_client, monkeypatch):
    monkeypatch.setattr(entitlements, "current", lambda _req: entitlements.CORE_ONLY)
    resp = admin_client.get("/integrations")
    assert resp.status_code == 200
    assert "Available with Assizio Intelligence" in resp.text
    assert "Assizio Identity" not in resp.text
    assert "Microsoft Defender for Endpoint" in resp.text
    assert "CrowdStrike Falcon" in resp.text and 'href="/integrations/crowdstrike"' not in resp.text
    assert "Jamf Pro" in resp.text and "FleetDM" in resp.text
    assert 'href="/integrations/jamf"' not in resp.text and 'href="/integrations/fleetdm"' not in resp.text
    assert "Microsoft 365 Directory" in resp.text
    assert 'href="/editions"' in resp.text

    full = entitlements.EntitlementState(
        edition="commercial",
        modules=frozenset({entitlements.INTELLIGENCE}),
        source="test",
        status="active",
    )
    monkeypatch.setattr(entitlements, "current", lambda _req: full)
    resp_full = admin_client.get("/integrations")
    assert resp_full.status_code == 200
    assert "Available with Assizio Intelligence" not in resp_full.text


def test_editions_page_shows_active_badges_when_entitled(admin_client, monkeypatch):
    monkeypatch.setattr(entitlements, "current", lambda _req: entitlements.CORE_ONLY)
    body_core = admin_client.get("/editions").text
    assert body_core.count('<span class="badge ok">Active</span>') == 1
    assert body_core.count('<span class="badge muted">Available upgrade</span>') == 1
    assert editions_catalog.LICENSING_EMAIL in body_core

    # Expired read-only licence shows Read-only badge and hides upgrade CTA
    expired = entitlements.EntitlementState(
        edition="commercial",
        read_only_modules=frozenset({entitlements.INTELLIGENCE}),
        source="test",
        status="expired",
    )
    monkeypatch.setattr(entitlements, "current", lambda _req: expired)
    body_expired = admin_client.get("/editions").text
    assert '<span class="badge warn">Read-only</span>' in body_expired
    assert "ed-cta" not in body_expired

    # Active Assizio Intelligence shows both Active badges and hides upgrade CTA
    full = entitlements.EntitlementState(
        edition="commercial",
        modules=frozenset({entitlements.INTELLIGENCE}),
        source="test",
        status="active",
    )
    monkeypatch.setattr(entitlements, "current", lambda _req: full)
    body_full = admin_client.get("/editions").text
    assert body_full.count('<span class="badge ok">Active</span>') == 2
    assert "Enquire about Assizio Intelligence" not in body_full
    assert "ed-cta" not in body_full


def test_non_admin_editions_keeps_help_breadcrumb(app, db):
    viewer = _sign_in(app, db, role="viewer", email="viewer-crumb@example.test")
    resp = viewer.get("/editions")
    assert resp.status_code == 200
    assert 'aria-current="page">Editions<' in resp.text
    assert 'href="/help"' in resp.text


def test_intelligence_connector_counts_match_listed_sources():
    assert len(editions_catalog.ADDON_CONNECTOR_GROUPS) == 1
    group = editions_catalog.ADDON_CONNECTOR_GROUPS[0]
    card = editions_catalog.ADDON_MODULES[0]
    assert group.module_key == entitlements.INTELLIGENCE
    assert {"AWS", "Okta", "Google Workspace", "CrowdStrike Falcon", "Microsoft 365 Directory",
            "Exchange Online mailboxes", "SharePoint Online sites"} <= {item.name for item in group.items}
    assert group.count_label == f"{len(group.items)} sources"
    assert group.count_label in card.included_summary
    assert group.count_label in editions_catalog.INTELLIGENCE_PILLARS[0].included_summary
