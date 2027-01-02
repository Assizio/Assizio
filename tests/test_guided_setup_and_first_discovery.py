"""Wave 21 (Items 26, 27, 28 / #587): 7-Stage Guided Setup Mode, Selective Per-Group Finding Disposition,
Go-Live Preview, and First-Discovery Report with Three-Valued Evidence & Onboarding-vs-Now Pilot Diffs.

Runs in BOTH Assizio Core (ee-free) and commercial builds!
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app.collaboration.services import confirmations
from app.models import (
    Asset,
    AssetTag,
    AuditEvent,
    BusinessApplication,
    CaseEvent,
    Company,
    CustomRole,
    FindingTriageDecision,
    FirstDiscoverySnapshot,
    Integration,
    Notification,
    ReconciliationQueueItem,
    SetupStageState,
    Suggestion,
    Tag,
    Team,
    TeamMember,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import access, audit_scope, implementation_mode
from app.platform.services.pseudonymise import ident_of, section_of
from app.register.services import person_erasure
from app.reporting.services import first_discovery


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


def _make_finding(db, company_id: int, asset_id: int, *, rule_key: str, severity: str, title: str, suffix: str = ""):
    row = Suggestion(
        company_id=company_id,
        tier="deterministic",
        rule_key=rule_key,
        fingerprint=f"{rule_key}:asset:{asset_id}:{suffix or rule_key}",
        severity=severity,
        entity_type="asset",
        entity_id=asset_id,
        title=title,
        rationale="Seeded Day-1 finding for Wave 21 triage test.",
        evidence_json={"auto_close_blocked": True},
        status="pending",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(row)
    db.flush()
    return row


def test_seven_stage_guided_setup_transitions_skippable_and_m7_gate(app, db, admin_client, make_asset):
    company = db.query(Company).order_by(Company.id).first()
    assert company is not None
    admin = db.query(User).filter_by(email="admin@example.test").one()

    # Enter setup mode -> auto-captures an onboarding snapshot & activates M7 gate
    r_enter = admin_client.post("/admin/setup/enter", data={"csrf_token": admin_client.csrf_token})
    assert r_enter.status_code == 303
    db.expire_all()
    assert implementation_mode.is_active(db, company.id) is True
    assert db.query(FirstDiscoverySnapshot).filter_by(company_id=company.id, kind="onboarding").count() == 1

    # Render /admin/setup and verify split-pane 2B renders all 7 stages + stage switching for Stage 6 & Stage 7
    page = admin_client.get("/admin/setup")
    assert page.status_code == 200
    assert 'class="setup-split"' in page.text
    for label in (
        "Connect sources",
        "Review first discovery",
        "Compare coverage &amp; gaps",
        "Reconcile duplicates",
        "Assign owners &amp; grace",
        "Triage Day-1 findings",
        "Preview &amp; go live",
    ):
        assert label in page.text
    p6 = admin_client.get("/admin/setup?stage=govern")
    assert p6.status_code == 200 and 'id="finding-disposition"' in p6.text
    p7 = admin_client.get("/admin/setup?stage=go_live")
    assert p7.status_code == 200 and 'id="go-live-preview"' in p7.text

    # Stage 7 (go_live) cannot be marked completed while Setup Mode is active
    with pytest.raises(implementation_mode.SetupModeError):
        implementation_mode.set_stage_status(db, company.id, "go_live", "completed", admin)

    # Skipping Stage 3 (compare) persists and counts toward progress; repeated upsert is idempotent
    r_skip = admin_client.post(
        "/admin/setup/stage/compare",
        data={"csrf_token": admin_client.csrf_token, "status": "skipped", "note": "Single-source pilot"},
    )
    assert r_skip.status_code == 303 and r_skip.headers["location"] == "/admin/setup#stage-compare"
    r_skip2 = admin_client.post(
        "/admin/setup/stage/compare",
        data={"csrf_token": admin_client.csrf_token, "status": "skipped", "note": "Updated skip note"},
    )
    assert r_skip2.status_code == 303
    db.expire_all()
    st = db.query(SetupStageState).filter_by(company_id=company.id, stage_key="compare").one()
    assert st.status == "skipped" and st.note == "Updated skip note"

    # Explicitly setting an auto-ready stage to in_progress sticks
    implementation_mode.set_stage_status(db, company.id, "reconcile", "in_progress", admin)
    db.commit()
    g = implementation_mode.guided_setup(db, company.id)
    stage_map = {s.key: s for s in g.stages}
    assert stage_map["compare"].status == "skipped"
    assert stage_map["reconcile"].status == "in_progress"
    assert stage_map["go_live"].status == "pending"

    # Stage 5 initial grace action applies grace without dismissing findings
    owner = _client_for(app, db, "owner.grace@example.test", "viewer").user
    a = make_asset(name="Grace Host", owner_id=owner.id, next_review=None, last_reviewed=None)
    f = _make_finding(db, company.id, a.id, rule_key="warranty", severity="low", title="Warranty due")
    db.commit()
    r_grace = admin_client.post("/admin/setup/grace", data={"csrf_token": admin_client.csrf_token})
    assert r_grace.status_code == 303
    db.expire_all()
    assert db.get(Asset, a.id).next_review == today_utc() + timedelta(days=confirmations.DEFAULT_INITIAL_GRACE_DAYS)
    assert db.get(Suggestion, f.id).status == "pending"  # NOT blindly dismissed!

    # Exit setup mode -> completes Go live stage & captures go_live snapshot
    r_exit = admin_client.post("/admin/setup/exit", data={"csrf_token": admin_client.csrf_token})
    assert r_exit.status_code == 303
    db.expire_all()
    assert implementation_mode.is_active(db, company.id) is False
    assert db.query(FirstDiscoverySnapshot).filter_by(company_id=company.id, kind="go_live").count() == 1
    g_live = implementation_mode.guided_setup(db, company.id)
    assert {s.key: s.status for s in g_live.stages}["go_live"] == "completed"


def test_per_group_finding_disposition_all_four_actions_validation_and_case_events(app, db, admin_client, make_asset):
    company = db.query(Company).order_by(Company.id).first()
    assert company is not None
    admin = db.query(User).filter_by(email="admin@example.test").one()
    editor = _client_for(app, db, "ops.editor@example.test", "editor").user
    viewer = _client_for(app, db, "ops.viewer@example.test", "viewer").user

    ops_team = Team(name="SecOps Team", name_key="secops team")
    empty_team = Team(name="Viewer Only Team", name_key="viewer only team")
    db.add_all([ops_team, empty_team])
    db.flush()
    db.add_all([
        TeamMember(team_id=ops_team.id, user_id=editor.id),
        TeamMember(team_id=empty_team.id, user_id=viewer.id),
    ])

    a1 = make_asset(name="Prod-DB-1", category="hardware")
    a2 = make_asset(name="Prod-Web-2", category="hardware")
    f_crit = _make_finding(db, company.id, a1.id, rule_key="leaver", severity="critical", title="Critical leaver asset")
    f_med = _make_finding(db, company.id, a2.id, rule_key="warranty", severity="medium", title="Medium warranty asset")
    f_low = _make_finding(db, company.id, a2.id, rule_key="unseen", severity="low", title="Low unseen device")
    f_obs = _make_finding(db, company.id, a1.id, rule_key="observed_connection", severity="low", title="Observed link")
    db.commit()

    # Critical/High group stays flagged keep_visible=True and sorted first
    groups = implementation_mode.finding_groups(db, company.id)
    assert groups[0].rule_key == "leaver" and groups[0].keep_visible is True
    assert any(g.rule_key == "warranty" and g.keep_visible is False for g in groups)

    # 1. Validation: accept_risk rejects short/blank justification
    with pytest.raises(implementation_mode.SetupModeError, match="at least 10"):
        implementation_mode.apply_group_disposition(
            db, company.id, "unseen", "accept_risk", admin, justification="too short"
        )
    # 2. Validation: defer_until rejects missing, past/today, or >365d date
    with pytest.raises(implementation_mode.SetupModeError):
        implementation_mode.apply_group_disposition(db, company.id, "warranty", "defer_until", admin, defer_until=None)
    with pytest.raises(implementation_mode.SetupModeError, match="future"):
        implementation_mode.apply_group_disposition(
            db, company.id, "warranty", "defer_until", admin, defer_until=today_utc()
        )
    with pytest.raises(implementation_mode.SetupModeError, match="365"):
        implementation_mode.apply_group_disposition(
            db, company.id, "warranty", "defer_until", admin, defer_until=today_utc() + timedelta(days=400)
        )
    # 3. Validation: assign_team MUST NOT silently fall back to admin when team has no authorised editor/admin!
    with pytest.raises(implementation_mode.SetupModeError, match="No active, authorised member"):
        implementation_mode.apply_group_disposition(
            db, company.id, "leaver", "assign_team", admin, team_id=empty_team.id
        )
    assert db.get(Suggestion, f_crit.id).case_owner_id is None  # zero partial mutation!

    # 4. Validation: observed_connection rejects investigate_now & assign_team
    with pytest.raises(implementation_mode.SetupModeError, match="Observed connection"):
        implementation_mode.apply_group_disposition(
            db, company.id, "observed_connection", "investigate_now", admin
        )

    # 5. investigate_now marks operational case investigating WITH owner (Wave 17 invariant) and writes CaseEvent
    dec_inv = implementation_mode.apply_group_disposition(
        db, company.id, "leaver", "investigate_now", admin, justification="Escalating immediately"
    )
    db.commit()
    db.refresh(f_crit)
    assert dec_inv.affected_count == 1
    assert f_crit.status == "pending" and f_crit.investigating is True and f_crit.case_owner_id == admin.id
    assert db.query(CaseEvent).filter_by(suggestion_id=f_crit.id, action="investigate").count() == 1

    # 6. assign_team via HTTP POST assigns to authorised team member (ops.editor) and writes CaseEvent
    r_assign = admin_client.post(
        "/admin/setup/triage",
        data={
            "csrf_token": admin_client.csrf_token,
            "rule_key": "leaver",
            "disposition": "assign_team",
            "team_id": str(ops_team.id),
            "justification": "SecOps owns leaver remediation",
        },
    )
    assert r_assign.status_code == 303
    db.expire_all()
    f_crit_after = db.get(Suggestion, f_crit.id)
    assert f_crit_after.case_owner_id == editor.id and f_crit_after.investigating is True
    last_assign = db.query(FindingTriageDecision).filter_by(rule_key="leaver", disposition="assign_team").one()
    assert last_assign.assigned_team_id == ops_team.id and last_assign.assigned_user_id == editor.id

    # 7. defer_until via HTTP POST snoozes findings AND removes them from open finding_groups!
    future_date = today_utc() + timedelta(days=21)
    r_defer = admin_client.post(
        "/admin/setup/triage",
        data={
            "csrf_token": admin_client.csrf_token,
            "rule_key": "warranty",
            "disposition": "defer_until",
            "defer_until": future_date.isoformat(),
            "justification": "Renewal budget scheduled next month",
        },
    )
    assert r_defer.status_code == 303
    db.expire_all()
    f_med_after = db.get(Suggestion, f_med.id)
    assert f_med_after.status == "snoozed" and f_med_after.snoozed_until == future_date
    # Active future snooze MUST NOT show up as open in finding_groups or readiness!
    open_keys = {g.rule_key for g in implementation_mode.finding_groups(db, company.id)}
    assert "warranty" not in open_keys
    assert implementation_mode.readiness(db, company.id).open_inbox_suggestions == 3  # leaver, unseen, observed_connection

    # 8. accept_risk with valid justification dismisses findings, clears evidence flags, and records CaseEvent
    r_acc = admin_client.post(
        "/admin/setup/triage",
        data={
            "csrf_token": admin_client.csrf_token,
            "rule_key": "unseen",
            "disposition": "accept_risk",
            "justification": "Offline lab machine intentionally disconnected during Q4 pilot.",
        },
    )
    assert r_acc.status_code == 303
    db.expire_all()
    f_low_after = db.get(Suggestion, f_low.id)
    assert f_low_after.status == "dismissed"
    assert "Accepted during setup" in (f_low_after.dismiss_reason or "")
    assert "auto_close_blocked" not in (f_low_after.evidence_json or {})
    assert db.query(CaseEvent).filter_by(suggestion_id=f_low.id, action="dismiss").count() == 1
    assert db.get(Suggestion, f_obs.id).status == "pending"  # untouched!


def test_go_live_preview_audit_scope_and_multi_company_isolation(app, db, make_asset):
    co_a = db.query(Company).order_by(Company.id).first()
    assert co_a is not None
    co_b = Company(name="Company B Setup", name_key="company b setup")
    db.add(co_b)
    db.flush()

    admin_a = db.query(User).filter_by(email="admin@example.test").one()
    admin_b = _client_for(app, db, "admin.b@example.test", "admin", company_id=co_b.id).user
    viewer_a = _client_for(app, db, "viewer.a@example.test", "viewer", company_id=co_a.id).user
    viewer_b = _client_for(app, db, "viewer.b@example.test", "viewer", company_id=co_b.id).user

    # Seed digest + overdue asset in Company A and Company B (plus a Company A asset owned by a Company B user to verify User.company_id guard!)
    a_asset = make_asset(name="Overdue A", company_id=co_a.id, owner_id=viewer_a.id, next_review=today_utc() - timedelta(days=2))
    make_asset(name="Cross-Co Owner A", company_id=co_a.id, owner_id=viewer_b.id, next_review=today_utc() - timedelta(days=2))
    b_asset = make_asset(name="Overdue B", company_id=co_b.id, owner_id=viewer_b.id, next_review=today_utc() - timedelta(days=2))
    db.add_all([
        Notification(user_id=viewer_a.id, kind="suggestions", event="weekly", digest=True),
        Notification(user_id=viewer_b.id, kind="suggestions", event="weekly", digest=True),
    ])
    _make_finding(db, co_a.id, a_asset.id, rule_key="warranty", severity="medium", title="Co A finding")
    _make_finding(db, co_b.id, b_asset.id, rule_key="warranty", severity="medium", title="Co B finding")
    db.commit()

    preview_a = implementation_mode.go_live_preview(db, co_a.id)
    emails_a = {r.email for r in preview_a.unique_recipients}
    assert "viewer.a@example.test" in emails_a
    assert "viewer.b@example.test" not in emails_a
    assert "admin.b@example.test" not in emails_a

    # Stage & triage audit events in Company A are invisible to Company B via audit_scope
    implementation_mode.set_stage_status(db, co_a.id, "connect", "completed", admin_a)
    implementation_mode.apply_group_disposition(
        db, co_a.id, "warranty", "accept_risk", admin_a, justification="Accepted during Company A rollout"
    )
    first_discovery.capture_snapshot(db, co_a.id, admin_a, kind="onboarding", label="Co A Baseline")
    db.commit()

    clause_b = audit_scope.clause(db, admin_b)
    assert clause_b is not None
    seen_b = db.query(AuditEvent).filter(clause_b).all()
    assert not any(e.entity_type in ("setup_stage", "finding_triage_decision", "first_discovery_snapshot") for e in seen_b)


def test_first_discovery_report_three_valued_evidence_deltas_rbac_and_gdpr(app, db, admin_client, make_asset):
    company = db.query(Company).order_by(Company.id).first()
    assert company is not None
    admin = db.query(User).filter_by(email="admin@example.test").one()
    viewer_client = _client_for(app, db, "viewer.fd@example.test", "viewer")
    staff_client = _client_for(app, db, "staff.fd@example.test", "staff")

    # 1. Fresh empty company -> metrics report 'incomplete' (Cannot determine — collection incomplete), NOT fake zeroes!
    r0 = first_discovery.build_report(db, admin)
    m0 = {m.key: m for m in r0.metrics}
    assert m0["unique_devices"].state == first_discovery.STATE_INCOMPLETE and m0["unique_devices"].value is None
    assert m0["suspected_duplicates"].state == first_discovery.STATE_INCOMPLETE
    assert m0["missing_owners"].state == first_discovery.STATE_INCOMPLETE
    assert m0["leaver_owned_apps_nhis"].state == first_discovery.STATE_INCOMPLETE
    assert m0["expiring_credentials"].state == first_discovery.STATE_INCOMPLETE

    # 2. Seed two synced connectors, devices, duplicate candidate, unowned asset, leaver-owned app, expiring cert
    now = utcnow()
    i1 = Integration(company_id=company.id, name="Intune", name_key="intune-fd", kind="intune", enabled=True, first_synced_at=now)
    i2 = Integration(company_id=company.id, name="Entra", name_key="entra-fd", kind="entra", enabled=True, first_synced_at=now)
    db.add_all([i1, i2])
    leaver = User(
        email="leaver.fd@example.test", display_name="Leaver Pat", role="viewer",
        company_id=company.id, is_active=False, entra_account_state="disabled",
    )
    db.add(leaver)
    db.flush()

    dev1 = make_asset(name="Laptop-01", category="hardware", owner_id=None)
    dev2 = make_asset(name="Laptop-02", category="hardware", owner_id=admin.id)
    cert = make_asset(name="TLS-Cert-01", category="certificate", owner_id=admin.id, end_of_life=today_utc() + timedelta(days=10))
    app_l = BusinessApplication(company_id=company.id, name="Legacy Payroll", status="active", owner_id=leaver.id)
    recon = ReconciliationQueueItem(
        company_id=company.id,
        source_kind="intune",
        incoming_label="Laptop-01",
        incoming_payload={"name": "Laptop-01"},
        candidate_asset_ids=[dev1.id, dev2.id],
        reason="duplicate_serial",
        status="open",
    )
    db.add_all([app_l, recon])
    db.commit()

    # Capture onboarding snapshot via HTTP POST (Admin only, CSRF required)
    assert viewer_client.post("/reports/first-discovery/snapshot", data={"csrf_token": viewer_client.csrf}).status_code == 403
    assert staff_client.get("/reports/first-discovery").status_code == 403
    r_snap = admin_client.post(
        "/reports/first-discovery/snapshot",
        data={"csrf_token": admin_client.csrf_token, "kind": "onboarding", "label": "Day 1 Pilot"},
    )
    assert r_snap.status_code == 303

    # Viewer can read First-Discovery Report
    page_v = viewer_client.get("/reports/first-discovery")
    assert page_v.status_code == 200 and "First-Discovery Report" in page_v.text and "Day 1 Pilot" in page_v.text

    # Verify measured values on Day 1
    r1 = first_discovery.build_report(db, admin)
    m1 = {m.key: m for m in r1.metrics}
    assert m1["unique_devices"].state == first_discovery.STATE_MEASURED and m1["unique_devices"].value == 2
    assert m1["suspected_duplicates"].state == first_discovery.STATE_MEASURED and m1["suspected_duplicates"].value == 1
    assert m1["missing_owners"].state == first_discovery.STATE_MEASURED and m1["missing_owners"].value == 1
    assert m1["leaver_owned_apps_nhis"].state == first_discovery.STATE_MEASURED and m1["leaver_owned_apps_nhis"].value == 1
    assert m1["expiring_credentials"].state == first_discovery.STATE_MEASURED and m1["expiring_credentials"].value == 1

    # 3. Pilot improvement: assign owner to Laptop-01, resolve duplicate, transfer Legacy Payroll -> confirmed zeroes & negative deltas!
    dev1_row = db.get(Asset, dev1.id)
    dev1_row.owner_id = admin.id
    db.get(ReconciliationQueueItem, recon.id).status = "resolved"
    db.get(BusinessApplication, app_l.id).owner_id = admin.id
    db.get(Asset, cert.id).end_of_life = today_utc() + timedelta(days=180)
    db.commit()

    r2 = first_discovery.build_report(db, admin)
    m2 = {m.key: m for m in r2.metrics}
    assert m2["missing_owners"].state == first_discovery.STATE_MEASURED_ZERO and m2["missing_owners"].value == 0
    assert m2["missing_owners"].delta == -1 and m2["missing_owners"].delta_tone == "ok"
    assert m2["suspected_duplicates"].state == first_discovery.STATE_MEASURED_ZERO and m2["suspected_duplicates"].delta == -1
    assert m2["leaver_owned_apps_nhis"].state == first_discovery.STATE_MEASURED_ZERO and m2["leaver_owned_apps_nhis"].delta == -1
    assert m2["expiring_credentials"].state == first_discovery.STATE_MEASURED_ZERO and m2["expiring_credentials"].delta == -1

    # 4. Tag-limited viewer only sees tagged devices and does not see unscoped company-wide deltas
    prod_tag = Tag(name="ProdFD", name_key="prodfd")
    db.add(prod_tag)
    db.flush()
    db.add(AssetTag(asset_id=dev1.id, tag_id=prod_tag.id))
    from app.models import AccessLimit

    lim_viewer = _client_for(app, db, "lim.fd@example.test", "viewer").user
    db.add(AccessLimit(user_id=lim_viewer.id, tag_id=prod_tag.id))
    db.commit()
    access.install(db, lim_viewer)
    r_lim = first_discovery.build_report(db, lim_viewer)
    assert r_lim.scoped_by_tags is True
    m_lim = {m.key: m for m in r_lim.metrics}
    assert m_lim["unique_devices"].value == 1  # only Laptop-01, never Laptop-02
    assert m_lim["unique_devices"].delta is None  # company-wide baseline delta hidden

    # 5. Custom role without see_reports is blocked (403); with see_reports is allowed (200)
    no_rep_role = CustomRole(name="NoRep", name_key="norep", permissions={"areas": {"assets": "view"}, "actions": []})
    rep_role = CustomRole(name="YesRep", name_key="yesrep", permissions={"areas": {"assets": "view"}, "actions": ["see_reports"]})
    db.add_all([no_rep_role, rep_role])
    db.commit()
    c_no = _client_for(app, db, "norep@example.test", "custom", custom_role_id=no_rep_role.id)
    c_yes = _client_for(app, db, "yesrep@example.test", "custom", custom_role_id=rep_role.id)
    assert c_no.get("/reports/first-discovery").status_code == 403
    assert c_yes.get("/reports/first-discovery").status_code == 200
    assert c_yes.post("/reports/first-discovery/snapshot", data={"csrf_token": c_yes.csrf}).status_code == 403

    # 6. GDPR SAR export & erasure across all 3 new Wave 21 tables (no third-party email leak & renamed-email scrubbing)
    erased_admin = _client_for(app, db, "old.admin@example.test", "admin").user
    bob = _client_for(app, db, "bob.triage@example.test", "editor").user
    implementation_mode.set_stage_status(db, company.id, "discover", "completed", erased_admin, note="Reviewed with bob.triage@example.test")
    f_g = _make_finding(db, company.id, dev1.id, rule_key="warranty", severity="low", title="GDPR test finding")
    db.commit()
    implementation_mode.apply_group_disposition(
        db, company.id, "warranty", "assign_team", erased_admin, assignee_user_id=bob.id, justification="Assigned to bob.triage@example.test"
    )
    first_discovery.capture_snapshot(db, company.id, erased_admin, kind="milestone", label="Captured by renamed.admin@example.test")
    # Simulate demotion + email rename before erasure!
    erased_admin.email = "renamed.admin@example.test"
    erased_admin.role = "viewer"
    db.commit()

    # Bob's SAR sees his assignment without leaking erased_admin's email!
    bob_ident = ident_of(db, bob)
    triage_kind = next(k for k in person_erasure.all_kinds() if k.key == "finding_triage_decisions")
    bob_sec = section_of(db, bob_ident, triage_kind)
    assert len(bob_sec.rows) == 1
    assert "old.admin@example.test" not in str(bob_sec.rows) and "renamed.admin@example.test" not in str(bob_sec.rows)

    # Erasing erased_admin scrubs old & renamed emails from all 3 tables!
    person_erasure.erase(db, erased_admin, admin)
    db.commit()
    db.expire_all()
    st_row = db.query(SetupStageState).filter_by(company_id=company.id, stage_key="discover").one()
    dec_row = db.query(FindingTriageDecision).filter_by(company_id=company.id, rule_key="warranty").one()
    snap_row = db.query(FirstDiscoverySnapshot).filter_by(company_id=company.id, kind="milestone").one()
    for text_val in (st_row.updated_by_email, dec_row.decided_by_email, snap_row.captured_by_email, snap_row.label):
        assert "old.admin@example.test" not in (text_val or "")
        assert "renamed.admin@example.test" not in (text_val or "")
    assert db.get(Suggestion, f_g.id) is not None


def test_pure_core_first_discovery_omits_protection_gaps_warning_and_uses_core_labels(app, db, admin_client, monkeypatch):
    """DDR-052: pure Assizio Core hides Protection gaps from the metric grid so synced installs read 5 of 5 measured."""
    from app.platform.services import entitlements

    admin = db.query(User).filter_by(email="admin@example.test").one()
    monkeypatch.setattr(entitlements, "current", lambda _req: entitlements.CORE_ONLY)

    with entitlements.bind(entitlements.CORE_ONLY):
        rep = first_discovery.build_report(db, admin)
        keys = [m.key for m in rep.metrics]
        assert "protection_gaps" not in keys
        assert len(keys) == 5
        by_key = {m.key: m for m in rep.metrics}
        assert by_key["leaver_owned_apps_nhis"].title == "Apps owned by leavers"
        assert by_key["expiring_credentials"].title == "Certificates expiring soon"

    resp = admin_client.get("/reports/first-discovery")
    assert resp.status_code == 200
    assert 'id="metric-protection_gaps"' not in resp.text
    assert 'class="fd-core-note"' in resp.text
    assert 'href="/editions"' in resp.text
    # Core sidebar shows "Reports" instead of "Intelligence"
    assert ">Reports<" in resp.text
