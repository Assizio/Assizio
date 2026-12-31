"""Wave 17 (Item 15): Unified Governance Inbox — one stored record per finding, uniform recheck,
three-valued incomplete/stale feed protection, authorised owner picker, and legacy dismissal migration.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.collaboration.services import (
    home_suggestions,
    inbox_view,
    operational_cases,
    suggestion_actions,
    suggestion_inbox,
    suggestions,
)
from app.models import (
    Asset,
    CaseEvent,
    Company,
    CustomRole,
    Integration,
    IntegrationRun,
    Suggestion,
    Tag,
    User,
    AssetTag,
)
from app.platform.services import implementation_mode, permissions
from tests import paid_rows

TODAY = date(2026, 12, 31)
NOW = datetime(2026, 12, 31, 9, 0)


def _user(db, *, role="editor", email=None, name=None, company_id=1, is_active=True, custom_role_id=None):
    idx = db.query(User).count() + 1
    u = User(
        email=email or f"{role}.{idx}@example.test",
        display_name=name or f"{role.title()} {idx}",
        role=role,
        company_id=company_id,
        is_active=is_active,
        custom_role_id=custom_role_id,
    )
    db.add(u)
    db.commit()
    return u


def _client(app, user) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    r = c.post(f"/test/sign-in/{user.id}")
    assert r.status_code == 200
    c.csrf_token = r.json()["csrf"]
    return c


# ------------------------------------------------------------------ 1. All 8 legacy checks stored uniformly
def test_legacy_asset_checks_become_first_class_stored_cases(db, make_asset):
    leaver = _user(db, role="staff", email="leaver@example.test", name="Marcus Vance", is_active=False)
    leaver.entra_account_enabled = False
    db.flush()

    laptop = make_asset(
        name="MacBook Pro 14",
        category="hardware",
        owner_id=leaver.id,
        warranty_end=TODAY + timedelta(days=20),
        support_end=TODAY + timedelta(days=30),
        last_seen=NOW - timedelta(days=60),
    )
    db.commit()

    res = suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW)
    db.commit()
    assert res.created >= 4

    rows = {
        r.rule_key: r
        for r in db.query(Suggestion).filter_by(company_id=laptop.company_id, entity_id=laptop.id).all()
    }
    assert {"leaver", "warranty", "unseen", "end_of_support"} <= set(rows)
    for rk in ("leaver", "warranty", "unseen", "end_of_support"):
        row = rows[rk]
        assert operational_cases.operational(row) is True
        assert row.last_rechecked_at == NOW
        assert row.recheck_outcome == "still_open"
        assert row.evidence_completeness == "complete"
        assert row.auto_close_policy == "safe_when_complete"

    # Asset Detail & Asset List read from stored Suggestion rows uniformly
    admin = _user(db, role="admin")
    asset_findings = suggestions.for_asset(db, admin, laptop, TODAY)
    assert {"leaver", "warranty", "unseen", "end_of_support"} <= {f.check for f in asset_findings}
    marks = suggestions.asset_marks(db, admin, [laptop.id], TODAY)
    assert marks[laptop.id] >= 4

    # Home preview reads from unified stored Suggestion rows
    totals, urgent = home_suggestions.preview(db, admin, TODAY, 5, now=NOW)
    assert sum(totals.values()) >= 4
    assert len(urgent) >= 4


# ------------------------------------------------------------------ 2. Dismiss until facts change + Snooze + Reopen
def test_migrated_check_dismiss_snooze_facts_change_and_reopen(db, make_asset):
    editor = _user(db, role="editor")
    laptop = make_asset(name="ThinkPad X1", category="hardware", warranty_end=TODAY + timedelta(days=20))
    db.commit()

    suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW, rule_keys=["warranty"])
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()

    # Dismiss works directly in unified suggestions table (no longer refused as legacy!)
    suggestion_actions.dismiss_suggestion(db, row.id, editor, "Replacement already ordered", revision=row.case_revision, now=NOW)
    db.commit()
    db.refresh(row)
    assert row.status == "dismissed"
    assert row.dismiss_reason == "Replacement already ordered"
    assert db.query(CaseEvent).filter_by(suggestion_id=row.id, action="dismiss").count() == 1

    # Re-evaluating with same warranty_end keeps it suppressed
    res_same = suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW + timedelta(hours=1), rule_keys=["warranty"])
    db.commit()
    assert res_same.suppressed == 1
    assert db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id, status="pending").count() == 0

    # Changing underlying facts (warranty_end) reopens a new finding automatically!
    laptop.warranty_end = TODAY + timedelta(days=10)
    db.commit()
    res_changed = suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW + timedelta(hours=2), rule_keys=["warranty"])
    db.commit()
    assert res_changed.resurfaced == 1
    new_row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id, status="pending").one()
    assert (new_row.evidence_json or {}).get("reopened_because") == "facts_changed"

    # Snooze works directly on migrated checks too
    suggestion_actions.snooze_suggestion(db, new_row.id, editor, days=30, revision=new_row.case_revision, today=TODAY, now=NOW)
    db.commit()
    db.refresh(new_row)
    assert new_row.status == "snoozed"
    assert new_row.snoozed_until == TODAY + timedelta(days=30)


# ------------------------------------------------------------------ 3. Uniform on-demand Recheck + Three-Valued Safety
def test_on_demand_recheck_clears_fixed_finding_and_blocks_on_incomplete_feed(db, make_asset):
    editor = _user(db, role="editor")
    laptop = make_asset(name="Dell Latitude", category="hardware", warranty_end=TODAY + timedelta(days=15))
    db.commit()

    suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW, rule_keys=["warranty"])
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()

    # Still open on recheck before fix
    row, r1 = suggestion_inbox.recheck_suggestion(db, row.id, editor, today=TODAY, now=NOW + timedelta(minutes=5))
    db.commit()
    assert r1.outcome == "still_open"
    assert row.status == "pending"
    assert row.last_rechecked_at == NOW + timedelta(minutes=5)

    # Fix warranty -> on-demand recheck auto-resolves cleanly
    laptop.warranty_end = TODAY + timedelta(days=365)
    db.commit()
    row, r2 = suggestion_inbox.recheck_suggestion(db, row.id, editor, today=TODAY, now=NOW + timedelta(minutes=10))
    db.commit()
    assert r2.outcome == "cleared"
    assert row.status == "auto_resolved"
    assert row.recheck_outcome == "cleared"
    assert row.evidence_completeness == "complete"

    # Three-valued safety (Core): an open compound_pii_risk finding whose Tenable security feed failed
    # MUST stay open with evidence_completeness = incomplete_feed and recheck_outcome = kept_open_incomplete!
    from app.models import DeviceSecurity

    laptop.contains_personal_data = True
    integ = Integration(company_id=laptop.company_id, kind="tenable", name="Tenable", enabled=True)
    db.add(integ)
    db.flush()
    db.add(DeviceSecurity(
        asset_id=laptop.id,
        integration_id=integ.id,
        source="tenable",
        synced_at=NOW - timedelta(hours=1),
        critical=0,
        high=0,
        evidence_state="incomplete_import",
    ))
    pii_row = Suggestion(
        company_id=laptop.company_id,
        tier="deterministic",
        rule_key="compound_pii_risk",
        fingerprint=f"compound_pii_risk:asset:{laptop.id}",
        severity="critical",
        entity_type="asset",
        entity_id=laptop.id,
        title="Personal data at compound risk: Dell Latitude",
        rationale="Holds personal data with critical vulnerabilities.",
        evidence_json={"signal_keys": ["critical_vulns"]},
        status="pending",
    )
    db.add(pii_row)
    db.commit()

    # Recheck must keep it open — NOT auto-close — and mark incomplete_feed!
    pii_row, r3 = suggestion_inbox.recheck_suggestion(db, pii_row.id, editor, today=TODAY, now=NOW + timedelta(minutes=15))
    db.commit()
    assert r3.outcome == "kept_open_incomplete"
    assert r3.completeness == "incomplete_feed"
    assert "incomplete" in r3.message.lower()
    assert pii_row.status == "pending"
    assert pii_row.evidence_completeness == "incomplete_feed"
    assert pii_row.recheck_outcome == "kept_open_incomplete"

    # Trying to Resolve via operational_cases.change must also refuse while feed is incomplete!
    with pytest.raises(ValueError, match="incomplete"):
        operational_cases.change(
            db, editor, pii_row.id, "resolve",
            revision=pii_row.case_revision, reason="Marking done",
        )


# ------------------------------------------------------------------ 4. Authorised Owner Picker security boundaries
def test_authorised_owner_picker_enforces_staff_company_role_and_tag_limits(db, make_asset):
    admin = _user(db, role="admin", name="Admin A")
    editor_all = _user(db, role="editor", name="Editor All")
    viewer = _user(db, role="viewer", name="Viewer Only")
    staff = _user(db, role="staff", name="Staff Member")
    inactive_editor = _user(db, role="editor", name="Inactive Editor", is_active=False)

    other_company = Company(name="Company B", name_key="company b")
    db.add(other_company)
    db.flush()
    other_admin = _user(db, role="admin", name="Admin B", company_id=other_company.id)

    # Tag-limited editor who only sees tag "Finance", while laptop is tagged "Engineering"
    tag_fin = Tag(name="Finance", name_key="finance")
    tag_eng = Tag(name="Engineering", name_key="engineering")
    db.add_all([tag_fin, tag_eng])
    db.flush()
    limited_editor = _user(db, role="editor", name="Finance Editor")
    paid_rows.set_limits(db, [tag_fin.id], "test", user=limited_editor)

    # Custom role with view-only on assets (cannot edit -> cannot own/act on asset finding)
    view_role = CustomRole(
        name="Asset Looker",
        name_key="asset looker",
        permissions=permissions.to_json(permissions.clean({"areas": {"assets": "view"}, "actions": []})),
    )
    db.add(view_role)
    db.flush()
    custom_viewer = _user(db, role="custom", name="Custom Viewer", custom_role_id=view_role.id)

    laptop = make_asset(name="Eng Laptop", category="hardware", warranty_end=TODAY + timedelta(days=10))
    db.flush()
    db.add(AssetTag(asset_id=laptop.id, tag_id=tag_eng.id))
    db.commit()

    suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW, rule_keys=["warranty"])
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()

    choices = dict(operational_cases.authorised_owners(db, row))
    assert admin.id in choices
    assert editor_all.id in choices
    assert viewer.id not in choices
    assert staff.id not in choices
    assert inactive_editor.id not in choices
    assert other_admin.id not in choices
    assert limited_editor.id not in choices
    assert custom_viewer.id not in choices

    # Server-side enforcement: assigning an unauthorised owner raises SuggestionForbidden
    for bad_user in (viewer, staff, inactive_editor, other_admin, limited_editor, custom_viewer):
        with pytest.raises(suggestion_actions.SuggestionForbidden):
            operational_cases.change(
                db, admin, row.id, "assign",
                revision=row.case_revision, reason="Invalid assign", owner_id=bad_user.id,
            )

    # Assigning an authorised owner succeeds and records CaseEvent
    operational_cases.change(
        db, admin, row.id, "assign",
        revision=row.case_revision, reason="Routing to editor", owner_id=editor_all.id,
    )
    db.commit()
    db.refresh(row)
    assert row.case_owner_id == editor_all.id

    # Unassign clears owner cleanly
    operational_cases.change(
        db, admin, row.id, "unassign",
        revision=row.case_revision, reason="Back to queue",
    )
    db.commit()
    db.refresh(row)
    assert row.case_owner_id is None


# ------------------------------------------------------------------ 5. Setup Mode baseline works cleanly on unified store
def test_setup_mode_baseline_uses_unified_suggestions_and_single_revision_increment(db, make_asset):
    admin = _user(db, role="admin")
    laptop = make_asset(name="Setup Laptop", category="hardware", warranty_end=TODAY + timedelta(days=15))
    db.commit()

    res = implementation_mode.baseline_findings(db, laptop.company_id, admin.email, today=TODAY, now=NOW)
    db.commit()
    assert res["inbox_baselined"] >= 1
    assert res["legacy_baselined"] == 0

    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()
    assert row.status == "dismissed"
    assert row.dismiss_reason == implementation_mode.BASELINE_REASON
    # Verify single revision increment (Wave 17 fixed the pre-existing double increment bug)
    assert row.case_revision == 1
    assert db.query(CaseEvent).filter_by(suggestion_id=row.id, revision=1, action="dismiss").count() == 1

    r = implementation_mode.readiness(db, laptop.company_id, today=TODAY, now=NOW)
    assert r.open_inbox_suggestions == 0
    assert r.open_legacy_suggestions == 0
    assert r.open_findings_total == 0


# ------------------------------------------------------------------ 6. Dropped Wave 16 tables + HTTP E2E flow
def test_wave16_coverage_alert_tables_are_dropped(db):
    tables = {
        r[0]
        for r in db.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        ).all()
    }
    for retired in (
        "coverage_gaps",
        "coverage_alert_exclusions",
        "coverage_alert_people",
        "coverage_alert_teams",
        "coverage_alerts",
    ):
        assert retired not in tables
    # suggestion_dismissals was retained in 0013 and dropped in Wave 18 Core 0014
    assert "suggestion_dismissals" not in tables


# ------------------------------------------------------------------ 7. Security regressions: people:none, #1009, Option A/C E2E
def test_people_none_hides_owner_names_and_forbids_assigning_others(db, make_asset):
    admin = _user(db, role="admin", name="Secret Admin Name")
    other_editor = _user(db, role="editor", name="Other Editor")
    no_people_role = CustomRole(
        name="Assets Only Editor",
        name_key="assets only editor",
        permissions=permissions.to_json(permissions.clean({"areas": {"assets": "edit", "people": "none"}, "actions": []})),
    )
    db.add(no_people_role)
    db.flush()
    no_people_editor = _user(db, role="custom", name="Blind Editor", custom_role_id=no_people_role.id)

    laptop = make_asset(name="Private Laptop", category="hardware", warranty_end=TODAY + timedelta(days=12))
    db.commit()
    suggestion_inbox.evaluate(db, company_id=laptop.company_id, today=TODAY, now=NOW, rule_keys=["warranty"])
    db.commit()
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()

    # Assign case to admin
    operational_cases.change(db, admin, row.id, "assign", revision=row.case_revision, reason="Own", owner_id=admin.id)
    db.commit()

    # User with people:none sees "Assigned" (NOT admin's name) and only themselves in owner_choices
    data = inbox_view.cards_for(db, no_people_editor, TODAY, [row], include_owner_choices=True)
    card = data["cards"][0]
    assert card["owner"] == "Assigned"
    assert "Secret Admin Name" not in card["owner"]
    assert [uid for uid, _ in card["owner_choices"]] == [no_people_editor.id]

    # Server-side enforcement: people:none user cannot assign another user (prevents enumeration oracle)
    with pytest.raises(suggestion_actions.SuggestionForbidden):
        operational_cases.change(
            db, no_people_editor, row.id, "assign",
            revision=row.case_revision, reason="Enumerate", owner_id=other_editor.id,
        )

    # Self-assign IS allowed
    operational_cases.change(
        db, no_people_editor, row.id, "assign",
        revision=row.case_revision, reason="Take it", owner_id=no_people_editor.id,
    )
    db.commit()
    db.refresh(row)
    assert row.case_owner_id == no_people_editor.id


def test_tag_limit_withholds_related_secret_names_on_asset_detail_and_home(db, make_asset):
    tag_vis = Tag(name="Visible", name_key="visible")
    tag_hid = Tag(name="Hidden", name_key="hidden")
    db.add_all([tag_vis, tag_hid])
    db.flush()
    limited = _user(db, role="editor", name="Limited Reader")
    paid_rows.set_limits(db, [tag_vis.id], "test", user=limited)

    cert = make_asset(name="Public Cert", category="certificate")
    secret_srv = make_asset(name="Zanzibar Secret Server", category="hardware")
    db.flush()
    db.add_all([AssetTag(asset_id=cert.id, tag_id=tag_vis.id), AssetTag(asset_id=secret_srv.id, tag_id=tag_hid.id)])
    db.add(Suggestion(
        company_id=cert.company_id,
        tier="deterministic",
        rule_key="critical_cert_expiry",
        fingerprint=f"critical_cert_expiry:certificate:{cert.id}",
        severity="critical",
        entity_type="certificate",
        entity_id=cert.id,
        title="Certificate on a critical path: Public Cert",
        rationale="Expires soon. It secures Zanzibar Secret Server.",
        evidence_json={"related": [{"entity_type": "asset", "entity_id": secret_srv.id}], "signal_keys": []},
        status="pending",
    ))
    db.commit()

    # Asset Detail reader & Home preview both withhold the hidden asset's name (#1009)
    for_cert = suggestions.for_asset(db, limited, cert, TODAY)
    assert len(for_cert) == 1
    assert "Zanzibar" not in for_cert[0].why
    assert for_cert[0].why == inbox_view.WITHHELD

    _totals, urgent = home_suggestions.preview(db, limited, TODAY, 5, now=NOW)
    assert len(urgent) == 1
    assert "Zanzibar" not in urgent[0].why
    assert urgent[0].why == inbox_view.WITHHELD


def test_unified_inbox_e2e_journey_option_a_and_option_c_with_owner_and_recheck(app, db, make_asset):
    admin = _user(db, role="admin", name="Alex Admin")
    editor = _user(db, role="editor", name="Claire Editor")
    laptop = make_asset(name="Harbourside Laptop", category="hardware", warranty_end=TODAY + timedelta(days=12))
    db.commit()

    client = _client(app, admin)
    # 1. Manual Refresh materialises stored finding
    r_ref = client.post("/suggestions/refresh", data={"csrf_token": client.csrf_token})
    assert r_ref.status_code == 303
    row = db.query(Suggestion).filter_by(rule_key="warranty", entity_id=laptop.id).one()

    # 2. Option A (Detailed list) renders finding, Recheck now, Update case, and toggle to Compact triage
    opt_a = client.get("/suggestions")
    assert opt_a.status_code == 200
    assert "Harbourside Laptop" in opt_a.text
    assert "Recheck now" in opt_a.text
    assert "Compact triage" in opt_a.text

    # 3. Option C (Compact triage split) renders inspector with Authorised Owner Picker
    opt_c = client.get(f"/suggestions?layout=split&selected={row.id}")
    assert opt_c.status_code == 200
    assert 'id="case-inspector"' in opt_c.text
    assert "Claire Editor" in opt_c.text

    # 4. Assign to authorised editor from Option C inspector
    r_assign = client.post(
        f"/suggestions/inbox/{row.id}/case",
        data={
            "csrf_token": client.csrf_token,
            "revision": str(row.case_revision),
            "action": "assign",
            "owner_id": str(editor.id),
            "reason": "Routing to endpoint team",
            "layout": "split",
            "selected": str(row.id),
        },
    )
    assert r_assign.status_code == 303
    assert "layout=split" in r_assign.headers["location"]
    db.expire_all()
    assert db.get(Suggestion, row.id).case_owner_id == editor.id

    # 5. Fix underlying warranty -> Recheck now via HTTP auto-resolves cleanly
    db.get(Asset, laptop.id).warranty_end = TODAY + timedelta(days=400)
    db.commit()
    r_recheck = client.post(
        f"/suggestions/inbox/{row.id}/recheck",
        data={"csrf_token": client.csrf_token, "layout": "split", "selected": str(row.id)},
    )
    assert r_recheck.status_code == 303
    db.expire_all()
    updated = db.get(Suggestion, row.id)
    assert updated.status == "auto_resolved"
    assert updated.recheck_outcome == "cleared"


def test_migration_0013_migrates_active_dismissals_and_skips_expired_snoozes(make_empty_engine):
    from alembic import command
    from app import migrate

    engine = make_empty_engine()
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0012")
        cid = conn.execute(text("SELECT id FROM companies ORDER BY id LIMIT 1")).scalar_one()
        a_dismissed = conn.execute(text(
            "INSERT INTO assets (asset_tag, name, category, contains_personal_data, lifecycle_stage, currency, "
            "source, discovered, created_at, updated_at, company_id) "
            "VALUES ('MIG-1', 'Dismissed Asset', 'hardware', false, 'active', 'GBP', 'manual', false, now(), now(), :cid) RETURNING id"
        ), {"cid": cid}).scalar_one()
        a_expired = conn.execute(text(
            "INSERT INTO assets (asset_tag, name, category, contains_personal_data, lifecycle_stage, currency, "
            "source, discovered, created_at, updated_at, company_id) "
            "VALUES ('MIG-2', 'Expired Snooze Asset', 'hardware', false, 'active', 'GBP', 'manual', false, now(), now(), :cid) RETURNING id"
        ), {"cid": cid}).scalar_one()
        a_snoozed = conn.execute(text(
            "INSERT INTO assets (asset_tag, name, category, contains_personal_data, lifecycle_stage, currency, "
            "source, discovered, created_at, updated_at, company_id) "
            "VALUES ('MIG-3', 'Active Snooze Asset', 'hardware', false, 'active', 'GBP', 'manual', false, now(), now(), :cid) RETURNING id"
        ), {"cid": cid}).scalar_one()

        # 1. Active dismissal -> should become status='dismissed'
        conn.execute(text(
            "INSERT INTO suggestion_dismissals (check_key, asset_id, fingerprint, until, reason, dismissed_by, dismissed_at) "
            "VALUES ('warranty', :aid, 'warranty_end=2027-01-10', NULL, 'Accepted risk', 'admin@example.test', now())"
        ), {"aid": a_dismissed})
        # 2. Expired snooze (past date) -> MUST NOT become permanent dismissal!
        conn.execute(text(
            "INSERT INTO suggestion_dismissals (check_key, asset_id, fingerprint, until, reason, dismissed_by, dismissed_at) "
            "VALUES ('warranty', :aid, 'warranty_end=2026-01-01', DATE '2020-01-01', 'Old snooze', 'admin@example.test', now())"
        ), {"aid": a_expired})
        # 3. Active future snooze -> should become status='snoozed'
        conn.execute(text(
            "INSERT INTO suggestion_dismissals (check_key, asset_id, fingerprint, until, reason, dismissed_by, dismissed_at) "
            "VALUES ('warranty', :aid, 'warranty_end=2027-02-01', CURRENT_DATE + INTERVAL '30 days', 'Later', 'admin@example.test', now())"
        ), {"aid": a_snoozed})

    migrate.upgrade(engine)
    with engine.connect() as conn:
        rows = {
            r.entity_id: (r.status, r.dismiss_reason, r.snoozed_until)
            for r in conn.execute(text("SELECT entity_id, status, dismiss_reason, snoozed_until FROM suggestions")).all()
        }
    assert rows[a_dismissed][0] == "dismissed" and rows[a_dismissed][1] == "Accepted risk"
    assert a_expired not in rows  # expired snooze was NOT converted into permanent dismissal!
    assert rows[a_snoozed][0] == "snoozed" and rows[a_snoozed][2] is not None

