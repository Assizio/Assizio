"""Core Setup / Implementation Mode & Initial Confirmation Grace (#697).

Pins:
- Per-company enter/exit/baseline lifecycle with audit events and multi-company isolation.
- Persistent calm Admin top rail (.setup-rail) visible to built-in Admins only; hidden from viewers/editors/staff.
- /admin/setup RBAC (Admin-only, CSRF required, custom roles blocked).
- Calm Day-1 Home onboarding state while Setup Mode is active (mutes unowned/unclassified/stale Day-1 noise).
- Weekly suggestion pings (suggestions.weekly) and notification digests (notification_mail.send_digests) paused
  per-company while Setup Mode is active, while live companies continue normally.
- Initial confirmation grace window prevents newly owned or quick-assigned assets with blank next_review from
  immediately becoming overdue on Day 1, and is configurable under Settings -> Owner confirmation.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

from app.collaboration.services import confirmations, notification_mail, notifications, suggestions
from app.models import (
    Asset,
    AuditEvent,
    Company,
    CustomRole,
    Integration,
    IntegrationRun,
    Notification,
    SourceRecord,
    Suggestion,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import branding as branding_service, implementation_mode, mail
from tests.asset_edit import edit_asset

ACTOR = "admin@example.test"


def _client_for(app, db, email: str, role: str, *, company_id: int | None = None, custom_role_id: int | None = None):
    kwargs = {"email": email, "display_name": email.split("@")[0].title(), "role": role, "is_active": True}
    if company_id is not None:
        kwargs["company_id"] = company_id
    if custom_role_id is not None:
        kwargs["custom_role_id"] = custom_role_id
    user = User(**kwargs)
    db.add(user)
    db.commit()
    client = TestClient(app, follow_redirects=False)
    resp = client.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    client.user = user
    client.csrf = resp.json()["csrf"]
    return client


def test_setup_mode_lifecycle_audited_and_per_company(db):
    primary = db.query(Company).order_by(Company.id).first()
    assert primary is not None
    other = Company(name="Subsidiary Ltd", name_key="subsidiary ltd")
    db.add(other)
    db.commit()

    assert implementation_mode.is_active(db, primary.id) is False
    assert implementation_mode.is_active(db, other.id) is False

    state = implementation_mode.enter(db, primary.id, ACTOR)
    db.commit()
    assert state.enabled is True and state.started_at is not None and state.exited_at is None
    assert implementation_mode.is_active(db, primary.id) is True
    assert implementation_mode.is_active(db, other.id) is False
    assert implementation_mode.active_company_ids(db) == frozenset({primary.id})
    assert implementation_mode.all_companies_active(db) is False

    exited = implementation_mode.exit_mode(db, primary.id, ACTOR)
    db.commit()
    assert exited.enabled is False and exited.exited_at is not None
    assert implementation_mode.is_active(db, primary.id) is False

    summaries = [e.summary for e in db.query(AuditEvent).order_by(AuditEvent.id).all()]
    assert any("Entered setup mode" in s for s in summaries)
    assert any("Exited setup mode" in s for s in summaries)


def test_setup_mode_routes_are_admin_only_and_csrf_protected(app, db, admin_client):
    assert admin_client.get("/admin/setup").status_code == 200
    assert admin_client.post("/admin/setup/enter", data={}).status_code == 403  # missing CSRF

    viewer = _client_for(app, db, "viewer.setup@example.test", "viewer")
    editor = _client_for(app, db, "editor.setup@example.test", "editor")
    staff = _client_for(app, db, "staff.setup@example.test", "staff")
    role = CustomRole(name="Setup Custom", name_key="setup custom",
                      permissions={"areas": {"assets": "edit"}, "actions": ["see_reports"]})
    db.add(role)
    db.commit()
    custom = _client_for(app, db, "custom.setup@example.test", "custom", custom_role_id=role.id)

    for c in (viewer, editor, staff, custom):
        assert c.get("/admin/setup").status_code == 403
        assert c.post("/admin/setup/enter", data={"csrf_token": c.csrf}).status_code == 403
        assert c.post("/admin/setup/exit", data={"csrf_token": c.csrf}).status_code == 403
        assert c.post("/admin/setup/baseline", data={"csrf_token": c.csrf}).status_code == 403


def test_setup_rail_shows_for_admin_only_and_home_calms_day1_noise(app, db, admin_client, make_asset):
    # Create Day-1 noisy assets (unowned, unclassified)
    make_asset(name="Unowned Server", owner_id=None, classification=None)
    viewer = _client_for(app, db, "viewer.rail@example.test", "viewer")
    editor = _client_for(app, db, "editor.rail@example.test", "editor")

    # Before entering Setup Mode: no rail, Home shows No owner / Unclassified
    assert "setup-rail" not in admin_client.get("/").text
    assert "No owner" in admin_client.get("/").text

    # Enter Setup Mode via POST
    resp = admin_client.post("/admin/setup/enter", data={"csrf_token": admin_client.csrf_token})
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/setup"

    # Admin sees persistent calm top rail across pages, and Home mutes Day-1 noise in Needs attention AND Dawn banner
    home_admin = admin_client.get("/").text
    assert 'class="setup-rail"' in home_admin
    assert "Quiet onboarding" in home_admin
    assert "asset findings affecting" not in home_admin
    attn_section = home_admin.split('id="queue-attention"', 1)[1].split("</section>", 1)[0]
    assert "No owner" not in attn_section
    assert "Unclassified" not in attn_section
    assert "Setup mode is active" in attn_section
    assert 'class="setup-rail"' in admin_client.get("/assets").text

    # Non-admins never see the admin setup rail, while Home still stays calm
    home_viewer = viewer.get("/").text
    assert 'class="setup-rail"' not in home_viewer
    assert "Quiet onboarding" in home_viewer
    assert 'class="setup-rail"' not in editor.get("/assets").text

    # Exit Setup Mode: rail disappears and normal Home Needs attention returns
    exit_resp = admin_client.post("/admin/setup/exit", data={"csrf_token": admin_client.csrf_token})
    assert exit_resp.status_code == 303
    home_live = admin_client.get("/").text
    assert 'class="setup-rail"' not in home_live
    assert "Quiet onboarding" not in home_live
    assert "No owner" in home_live


def test_baseline_dismisses_day1_findings_and_applies_initial_grace(app, db, admin_client, make_asset):
    from app.collaboration.services import suggestion_inbox

    company = db.query(Company).order_by(Company.id).first()
    owner = _client_for(app, db, "owner.base@example.test", "viewer").user
    # Owned asset with blank next_review AND expiring warranty (generates a stored warranty finding)
    unscheduled = make_asset(
        name="Imported Laptop",
        owner_id=owner.id,
        next_review=None,
        last_reviewed=None,
        category="hardware",
        warranty_end=today_utc() + timedelta(days=10),
    )
    # Already-dismissed warranty finding for another asset stays dismissed
    other_asset = make_asset(name="Already Dismissed", category="hardware", warranty_end=today_utc() + timedelta(days=12))
    db.add(
        Suggestion(
            company_id=company.id,
            tier="deterministic",
            rule_key="warranty",
            fingerprint=f"warranty:asset:{other_asset.id}",
            severity="low",
            entity_type="asset",
            entity_id=other_asset.id,
            title="Warranty ending",
            rationale="Already handled",
            evidence_json={"facts": f"warranty_end={(today_utc() + timedelta(days=12)).isoformat()}", "signal_keys": []},
            status="dismissed",
            dismiss_reason="Already handled",
            resolved_by=ACTOR,
            resolved_at=utcnow(),
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    # Deterministic inbox suggestion waiting on Day 1
    db.add(
        Suggestion(
            company_id=company.id,
            tier="deterministic",
            rule_key="owner_unconfirmed",
            fingerprint=f"owner_unconfirmed:asset:{unscheduled.id}",
            severity="medium",
            entity_type="asset",
            entity_id=unscheduled.id,
            title="Owner has not confirmed asset",
            rationale="Historical Day-1 finding",
            evidence_json={},
            status="pending",
            created_at=utcnow(),
            updated_at=utcnow(),
        )
    )
    db.commit()
    suggestion_inbox.evaluate(db, company_id=company.id, rule_keys=["warranty"])
    db.commit()

    implementation_mode.enter(db, company.id, ACTOR)
    db.commit()
    assert admin_client.get("/admin/setup").status_code == 200
    before = implementation_mode.readiness(db, company.id)
    assert before.open_inbox_suggestions == 2
    assert before.open_legacy_suggestions == 0
    assert before.unscheduled_owned_assets == 1

    resp = admin_client.post("/admin/setup/baseline", data={"csrf_token": admin_client.csrf_token})
    assert resp.status_code == 303
    db.expire_all()

    after = implementation_mode.readiness(db, company.id)
    assert after.open_inbox_suggestions == 0
    assert after.open_legacy_suggestions == 0
    assert after.unscheduled_owned_assets == 0
    assert suggestions.for_asset(db, owner, unscheduled) == []
    rows = db.query(Suggestion).filter_by(entity_id=unscheduled.id).all()
    assert len(rows) == 2
    assert all(r.status == "dismissed" and r.dismiss_reason == implementation_mode.BASELINE_REASON for r in rows)
    db.refresh(unscheduled)
    assert unscheduled.next_review == today_utc() + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)


def test_weekly_suggestions_and_digests_pause_per_company_in_setup_mode(db, settings, make_asset, monkeypatch):
    primary = db.query(Company).order_by(Company.id).first()
    other = Company(name="Live Co", name_key="live co")
    db.add(other)
    db.commit()

    # Enable an integration and add stale devices in BOTH companies so weekly() would emit suggestions
    old = utcnow() - timedelta(days=180)
    for cid in (primary.id, other.id):
        integ = Integration(company_id=cid, name=f"Intune {cid}", name_key=f"intune {cid}", kind="intune",
                            enabled=True, settings={}, first_synced_at=old)
        db.add(integ)
        db.flush()
        asset = make_asset(
            name=f"Stale-{cid}",
            company_id=cid,
            category="hardware",
            last_seen=old,
            warranty_end=today_utc() + timedelta(days=10),
        )
        db.add(SourceRecord(source="intune", integration_id=integ.id, external_id=f"ext-{cid}",
                            asset_id=asset.id, synced_at=old, last_seen=old))

    user_paused = User(email="paused.admin@example.test", display_name="Paused Admin", role="admin",
                       company_id=primary.id, is_active=True)
    user_live = User(email="live.admin@example.test", display_name="Live Admin", role="admin",
                     company_id=other.id, is_active=True)
    db.add_all([user_paused, user_live])
    db.commit()

    # Put ONLY primary company into Setup Mode
    implementation_mode.enter(db, primary.id, ACTOR)
    db.commit()

    made = suggestions.weekly(db)
    db.commit()
    notified_users = {
        uid for (uid,) in db.query(Notification.user_id).filter(Notification.kind == "suggestions").all()
    }
    assert user_paused.id not in notified_users
    assert user_live.id in notified_users
    assert made >= 1

    # Queue digest notifications for BOTH users and run send_digests
    n_paused = Notification(user_id=user_paused.id, kind="suggestions", event="weekly", digest=True)
    n_live = Notification(user_id=user_live.id, kind="suggestions", event="weekly", digest=True)
    db.add_all([n_paused, n_live])
    db.commit()

    sent_to: list[str] = []

    class FakeSmtp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ehlo(self):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent_to.extend(to_addrs or [])

    monkeypatch.setattr(mail, "smtp_factory", lambda cfg, ctx: FakeSmtp())
    assert mail.save(db, settings.encryption_key, {
        "transport": "smtp", "from_address": "assets@example.org", "smtp_host": "relay.example.org",
        "smtp_security": "none", "smtp_port": "25",
    }, ACTOR) == []
    db.commit()

    sent, failed = notification_mail.send_digests(
        db, settings.encryption_key, branding_service.load(db, settings, check_files=False)
    )
    assert failed == 0 and sent == 1
    assert user_live.email in sent_to
    assert user_paused.email not in sent_to

    # Exit Setup Mode for primary company -> weekly pings & digests resume
    implementation_mode.exit_mode(db, primary.id, ACTOR)
    db.commit()
    sent2, failed2 = notification_mail.send_digests(
        db, settings.encryption_key, branding_service.load(db, settings, check_files=False)
    )
    assert failed2 == 0 and sent2 == 1
    assert user_paused.email in sent_to


def test_initial_confirmation_grace_prevents_day1_overdue_on_owner_assign(app, db, admin_client, make_asset):
    owner = _client_for(app, db, "new.owner@example.test", "viewer").user
    today = today_utc()

    # 1. Creating a new asset with an owner and blank next_review applies 30-day initial grace
    resp = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Rollout Laptop 1",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "owner_id": str(owner.id),
            "next_review": "",
        },
    )
    assert resp.status_code == 303
    created = db.query(Asset).filter_by(name="Rollout Laptop 1").one()
    assert created.next_review == today + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)
    assert confirmations.status(created, today) != confirmations.STATUS_DUE

    # 2. Assigning an owner via quick-owner on an unowned asset applies initial grace
    unowned = make_asset(name="Rollout Laptop 2", owner_id=None, next_review=None, last_reviewed=None)
    qresp = admin_client.post(
        f"/assets/{unowned.id}/quick-owner",
        data={"csrf_token": admin_client.csrf_token, "person": str(owner.id)},
    )
    assert qresp.status_code == 303
    db.expire_all()
    assert db.get(Asset, unowned.id).next_review == today + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)

    # 3. Assigning an owner via edit form on an unowned asset applies initial grace
    unowned2 = make_asset(name="Rollout Laptop 3", owner_id=None, next_review=None, last_reviewed=None)
    eresp = edit_asset(
        admin_client,
        f"/assets/{unowned2.id}/edit",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Rollout Laptop 3",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "owner_id": str(owner.id),
            "next_review": "",
        },
    )
    assert eresp.status_code == 303
    db.expire_all()
    assert db.get(Asset, unowned2.id).next_review == today + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)

    # 3b. Assigning a TEAM owner (owner_group) on create applies initial grace (H3)
    team_resp = admin_client.post(
        "/assets/new",
        data={
            "csrf_token": admin_client.csrf_token,
            "name": "Team Rollout Server",
            "category": "hardware",
            "lifecycle_stage": "in_use",
            "currency": "GBP",
            "owner_group": "IT Operations",
            "next_review": "",
        },
    )
    assert team_resp.status_code == 303
    team_asset = db.query(Asset).filter_by(name="Team Rollout Server").one()
    assert team_asset.owner_group == "IT Operations"
    assert team_asset.next_review == today + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)

    # 4. Admin can configure initial_grace_days on Settings -> Owner confirmation (including 0 to disable)
    save_resp = admin_client.post(
        "/admin/owner-confirmation",
        data={
            "csrf_token": admin_client.csrf_token,
            "default_months": "12",
            "initial_grace_days": "45",
        },
    )
    assert save_resp.status_code == 303
    assert confirmations.load(db).initial_grace_days == 45
    assert "45 days" in admin_client.get("/admin/owner-confirmation").text
