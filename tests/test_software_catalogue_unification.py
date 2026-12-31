"""Wave 15 (v4.15.0, Item 1): Pre-install Software Catalogue decisions, review history & zero-loss request migration."""
from __future__ import annotations

from datetime import date, timedelta

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.connectors.services import software_catalogue as catalogue
from app.connectors.services import software_inventory, software_posture
from app.models import (
    Asset,
    BusinessApplication,
    Company,
    CustomRole,
    FreshserviceReference,
    Integration,
    SoftwareApplicationLink,
    SoftwareDecision,
    SoftwareDecisionHistory,
    SourceRecord,
    Supplier,
    User,
    today_utc,
    utcnow,
)
from app.platform.services import modules, permissions, pseudonymise
from app.register.services import software_query, tags
from tests import paid_rows


def _sign_in(app, user: User) -> TestClient:
    client = TestClient(app, follow_redirects=False)
    resp = client.post(f"/test/sign-in/{user.id}")
    assert resp.status_code == 200
    client.csrf_token = resp.json()["csrf"]
    return client


def _make_user(db, email: str, role: str = "editor", company_id: int = 1, custom_role_id: int | None = None) -> User:
    u = User(
        email=email,
        display_name=email.split("@")[0].title(),
        role=role,
        custom_role_id=custom_role_id,
        company_id=company_id,
        is_active=True,
    )
    db.add(u)
    db.commit()
    return u


def test_pre_install_decision_lifecycle_history_and_discovery_convergence(app, db, make_asset):
    """Pre-install decision is created before discovery, records immutable history, links app/supplier, and converges when discovered."""
    editor = _make_user(db, "ed.sw@example.test", role="editor", company_id=1)
    sup = Supplier(name="Slack Technologies")
    biz_app = BusinessApplication(company_id=1, name="Company Messaging", name_key="company messaging", owner_id=editor.id)
    db.add_all([sup, biz_app])
    db.commit()

    client = _sign_in(app, editor)

    # 1. GET /software/decisions/new renders form
    get_resp = client.get("/software/decisions/new?company_id=1")
    assert get_resp.status_code == 200
    assert "Add software decision" in get_resp.text
    assert "Company Messaging" in get_resp.text

    # 2. POST /software/decisions/new creates pre-install SoftwareDecision + SoftwareDecisionHistory + BusinessApplication link
    next_rev = (today_utc() + timedelta(days=180)).isoformat()
    post_resp = client.post(
        "/software/decisions/new?company_id=1",
        data={
            "csrf_token": client.csrf_token,
            "title": "Slack",
            "publisher": "Slack Technologies",
            "decision": "approved",
            "next_review": next_rev,
            "personal_data": "yes",
            "ai_use": "feature",
            "service_desk_ref": "SR-9001",
            "service_desk_url": "https://servicedesk.example.test/tickets/SR-9001",
            "supplier_id": str(sup.id),
            "business_app_id": str(biz_app.id),
            "conditions": "SSO via Entra ID mandatory.",
            "notes": "Approved for internal collaboration.",
        },
    )
    assert post_resp.status_code == 303
    expected_key = catalogue.product_key("Slack Technologies", "Slack")
    assert f"/software/{expected_key}" in post_resp.headers["location"]

    dec = db.query(SoftwareDecision).filter_by(company_id=1, product=expected_key).one()
    assert dec.pre_install is True
    assert dec.title == "Slack"
    assert dec.publisher == "Slack Technologies"
    assert dec.decision == "approved"
    assert dec.conditions == "SSO via Entra ID mandatory."
    assert dec.service_desk_ref == "SR-9001"
    assert dec.supplier_id == sup.id
    assert dec.business_app_id == biz_app.id
    assert dec.reviewer_id == editor.id

    hist = catalogue.decision_history(db, 1, dec.id)
    assert len(hist) == 1
    assert hist[0].stage == "pre_install"
    assert hist[0].decision == "approved"
    assert hist[0].conditions == "SSO via Entra ID mandatory."

    link = db.query(SoftwareApplicationLink).filter_by(
        company_id=1, product=expected_key, application_id=biz_app.id
    ).one_or_none()
    assert link is not None

    # 3. Appears immediately in /software?tab=approved and /software/{key} BEFORE any device reports it
    list_resp = client.get("/software?company_id=1&tab=approved")
    assert list_resp.status_code == 200
    assert "Slack" in list_resp.text
    assert "Slack Technologies" in list_resp.text

    detail_resp = client.get(f"/software/{expected_key}?company_id=1")
    assert detail_resp.status_code == 200
    assert "Decision and review history (1)" in detail_resp.text
    assert "SSO via Entra ID mandatory." in detail_resp.text

    # 4. Updating the decision appends a second immutable history row and preserves service_desk_url
    upd_resp = client.post(
        f"/software/{expected_key}/decision?company_id=1&context=internal&delivery=installed",
        data={
            "csrf_token": client.csrf_token,
            "decision": "denied",
            "next_review": "",
            "personal_data": "yes",
            "ai_use": "service",
            "service_desk_ref": "SR-9002",
            "service_desk_url": "https://servicedesk.example.test/tickets/SR-9002",
            "conditions": "Suspended pending AI review.",
            "notes": "Revoked after AI feature launch.",
            "business_app_id": str(biz_app.id),
            "supplier_id": str(sup.id),
        },
    )
    assert upd_resp.status_code == 303
    db.expire_all()
    dec_reloaded = db.get(SoftwareDecision, dec.id)
    assert dec_reloaded.service_desk_url == "https://servicedesk.example.test/tickets/SR-9002"
    hist2 = catalogue.decision_history(db, 1, dec.id)
    assert len(hist2) == 2
    assert hist2[0].decision == "denied"
    assert "slack" in software_posture.unapproved_titles(db, company_id=1)

    # 4b. Duplicate pre-install creation for the same (publisher, title) is refused cleanly with field error on title
    dup_resp = client.post(
        "/software/decisions/new?company_id=1",
        data={
            "csrf_token": client.csrf_token,
            "title": "Slack",
            "publisher": "Slack Technologies",
            "decision": "approved",
        },
    )
    assert dup_resp.status_code == 422
    assert "already exists" in dup_resp.text.lower()
    assert 'id="dec-title"' in dup_resp.text and 'aria-invalid="true"' in dup_resp.text

    # 4c. Changing/clearing business_app_id cleans up the old SoftwareApplicationLink and audits unlink
    clear_resp = client.post(
        f"/software/{expected_key}/decision?company_id=1&context=internal&delivery=installed",
        data={
            "csrf_token": client.csrf_token,
            "decision": "denied",
            "next_review": "",
            "personal_data": "yes",
            "ai_use": "service",
            "service_desk_ref": "SR-9002",
            "service_desk_url": "https://servicedesk.example.test/tickets/SR-9002",
            "conditions": "Suspended pending AI review.",
            "notes": "Revoked after AI feature launch.",
            "business_app_id": "",
            "supplier_id": str(sup.id),
        },
    )
    assert clear_resp.status_code == 303
    db.expire_all()
    assert (
        db.query(SoftwareApplicationLink)
        .filter_by(company_id=1, product=expected_key, application_id=biz_app.id)
        .one_or_none()
        is None
    )

    # 5. Seamless convergence: when a connector later reports Slack on a real laptop, it matches the EXACT decision!
    conn = Integration(kind="intune", name="Intune Sw", company_id=1, enabled=True)
    db.add(conn)
    db.commit()
    laptop = make_asset(name="Dev Laptop", category="hardware", serial_number="SW-CONVERGE-1")
    db.add(
        SourceRecord(
            source="intune",
            integration_id=conn.id,
            external_id="dev-sw-1",
            asset_id=laptop.id,
            payload={"hostname": "dev-sw-1"},
            synced_at=utcnow(),
            last_seen=utcnow(),
        )
    )
    db.commit()

    from app.connectors.base import DiscoveredSoftware
    from app.platform.services import access

    # 5a. Platform-qualified Intune/Defender observation (platform="windows") has a distinct product_key from a
    # platformless pre-install decision and MUST NOT falsely clear pre_install=True or hide /software/{key} (404)!
    pre_win_resp = client.post(
        "/software/decisions/new?company_id=1",
        data={
            "csrf_token": client.csrf_token,
            "title": "VS Code",
            "publisher": "Microsoft",
            "decision": "approved",
        },
    )
    assert pre_win_resp.status_code == 303
    vsc_key = catalogue.product_key("Microsoft", "VS Code")
    software_inventory.stage(
        db,
        [
            DiscoveredSoftware(
                source="intune",
                name="VS Code",
                vendor="Microsoft",
                version="1.95.0",
                platform="windows",
                device_external_id="dev-sw-1",
                last_seen=utcnow(),
            )
        ],
        "intune",
    )
    software_inventory.publish(db, conn, None, ["dev-sw-1"], complete=True)
    db.commit()
    db.expire_all()
    vsc_dec = db.query(SoftwareDecision).filter_by(company_id=1, product=vsc_key).one()
    assert vsc_dec.pre_install is True
    assert client.get(f"/software/{vsc_key}?company_id=1").status_code == 200

    # 5b. Exact-key convergence: when a connector reports Slack with matching (publisher, title, "", "") on a linked device,
    # it converges onto the pre-install decision and clears pre_install = False!
    software_inventory.stage(
        db,
        [
            DiscoveredSoftware(
                source="intune",
                name="Slack",
                vendor="Slack Technologies",
                version="4.40.0",
                device_external_id="dev-sw-1",
                last_seen=utcnow(),
            )
        ],
        "intune",
    )
    software_inventory.publish(db, conn, None, ["dev-sw-1"], complete=True)
    db.commit()

    # Publishing discovery observations automatically clears pre_install = False on the converged decision
    db.expire_all()
    assert db.get(SoftwareDecision, dec.id).pre_install is False

    access.install(db, editor)
    scope = software_query.reader(db, editor, {"company_id": "1"})
    prods = [p for p in software_query.products(db, scope) if p.key == expected_key]
    assert len(prods) == 1
    assert prods[0].outcome == "denied"
    assert len(prods[0].devices) == 1

    # 6. Deciding a newly discovered product populates title & publisher so posture rollups see it immediately
    software_inventory.stage(
        db,
        [
            DiscoveredSoftware(
                source="intune",
                name="TeamViewer",
                vendor="TeamViewer GmbH",
                version="15.0",
                device_external_id="dev-sw-1",
                last_seen=utcnow(),
            )
        ],
        "intune",
    )
    software_inventory.publish(db, conn, None, ["dev-sw-1"], complete=True)
    db.commit()
    tv_key = catalogue.product_key("TeamViewer GmbH", "TeamViewer")
    tv_resp = client.post(
        f"/software/{tv_key}/decision?company_id=1&context=internal&delivery=installed",
        data={
            "csrf_token": client.csrf_token,
            "decision": "denied",
            "next_review": "",
            "personal_data": "",
            "ai_use": "",
            "notes": "Remote access tool not permitted.",
        },
    )
    assert tv_resp.status_code == 303
    db.expire_all()
    tv_dec = db.query(SoftwareDecision).filter_by(company_id=1, product=tv_key).one()
    assert tv_dec.title == "TeamViewer"
    assert tv_dec.publisher == "TeamViewer GmbH"
    assert tv_dec.pre_install is False
    assert "teamviewer" in software_posture.unapproved_titles(db, company_id=1)


def test_pre_install_decision_security_retired_routes_and_gdpr(app, db):
    """Enforces tag-limit, supplier:edit, cross-company isolation, retired /requests 404, and GDPR erasure on decisions."""
    editor = _make_user(db, "ed.sec.sw@example.test", role="editor", company_id=1)
    limited_editor = _make_user(db, "lim.ed.sw@example.test", role="editor", company_id=1)
    office = tags.create_tag(db, "SW Office", "test")
    db.commit()
    paid_rows.set_limits(db, [office.id], "test", user=limited_editor)
    db.commit()

    no_sup_role = CustomRole(
        name="Assets Only Editor",
        name_key="assets-only-editor-sw",
        permissions={"areas": {"assets": "edit"}, "actions": []},
    )
    db.add(no_sup_role)
    db.flush()
    custom_no_sup = _make_user(db, "nosup.sw@example.test", role="custom", company_id=1, custom_role_id=no_sup_role.id)

    co_b = Company(name="Other Co SW", name_key="other-co-sw")
    db.add(co_b)
    db.commit()
    co_b_owner = _make_user(db, "owner.cob.sw@example.test", role="editor", company_id=co_b.id)
    other_app = BusinessApplication(company_id=co_b.id, name="Other Co App", name_key="other co app", owner_id=co_b_owner.id)
    inactive_owner = User(email="inactive.sw@example.test", display_name="Inactive Owner", role="editor", company_id=1, is_active=False)
    db.add_all([other_app, inactive_owner])
    db.flush()
    inactive_app = BusinessApplication(company_id=1, name="Inactive Owner App", name_key="inactive owner app", owner_id=inactive_owner.id)
    db.add(inactive_app)
    db.commit()

    # Tag-limited editor & custom role without suppliers:edit are refused (403) on BOTH GET and POST
    for forbidden_user in (limited_editor, custom_no_sup):
        fc = _sign_in(app, forbidden_user)
        assert fc.get("/software/decisions/new").status_code == 403
        assert fc.post(
            "/software/decisions/new?company_id=1",
            data={
                "csrf_token": fc.csrf_token,
                "title": "Blocked Tool",
                "publisher": "Blocked Corp",
                "decision": "approved",
            },
        ).status_code == 403

    # Retired /requests routes & software_requests module are gone
    ed_client = _sign_in(app, editor)
    assert ed_client.get("/requests").status_code == 404
    assert "software_requests" not in modules.MODULES
    assert "requests" not in permissions.AREAS

    # Cross-company BusinessApplication (with active owner in Co 2) and inactive-owner BusinessApplication in Co 1 rejected with 422
    for bad_app_id in (other_app.id, inactive_app.id):
        bad_app_resp = ed_client.post(
            "/software/decisions/new?company_id=1",
            data={
                "csrf_token": ed_client.csrf_token,
                "title": "Zoom",
                "publisher": "Zoom Video",
                "decision": "approved",
                "business_app_id": str(bad_app_id),
            },
        )
        assert bad_app_resp.status_code == 422
        assert "active owner in this company" in bad_app_resp.text.lower()

    # Non-HTTPS URL (http://, javascript:) rejected with 422 (WCAG 3.3.1 attributed to service_desk_url)
    for bad_url in ("http://insecure.example.test/t/1", "javascript:alert(1)", "https://"):
        bad_url_resp = ed_client.post(
            "/software/decisions/new?company_id=1",
            data={
                "csrf_token": ed_client.csrf_token,
                "title": "Zoom",
                "publisher": "Zoom Video",
                "decision": "approved",
                "service_desk_url": bad_url,
            },
        )
        assert bad_url_resp.status_code == 422
        assert "https://" in bad_url_resp.text.lower()

    # Non-ASCII digit ("²") and "0" in optional int fields return 422 (never 500 or silent drop)
    for bad_id in ("²", "0", "999999999999"):
        bad_id_resp = ed_client.post(
            "/software/decisions/new?company_id=1",
            data={
                "csrf_token": ed_client.csrf_token,
                "title": "Zoom",
                "publisher": "Zoom Video",
                "decision": "approved",
                "business_app_id": bad_id,
            },
        )
        assert bad_id_resp.status_code == 422
        assert "valid business application" in bad_id_resp.text.lower()

    # Org-owner admin belonging to Company 1 can create & update decisions in Company 2 without 422
    org_owner = User(
        email="orgowner.sw@example.test",
        display_name="Org Owner",
        role="admin",
        is_owner=True,
        company_id=1,
        is_active=True,
    )
    db.add(org_owner)
    db.commit()
    owner_client = _sign_in(app, org_owner)
    co2_resp = owner_client.post(
        f"/software/decisions/new?company_id={co_b.id}",
        data={
            "csrf_token": owner_client.csrf_token,
            "title": "Miro",
            "publisher": "Miro Inc",
            "decision": "approved",
            "service_desk_url": "https://servicedesk.example.test/tickets/SR-CO2",
        },
    )
    assert co2_resp.status_code == 303
    co2_dec = db.query(SoftwareDecision).filter_by(company_id=co_b.id, title="Miro").one()
    assert co2_dec.reviewer_id == org_owner.id

    # Multi-company isolation in software_gate.kept_ids(): Company 2 decision does NOT shield Company 1 flat asset (even in a mixed batch!)
    from app.connectors.services import software_gate

    co1_flat = Asset(
        asset_tag="SW-ISO-1",
        name="Miro",
        category="software",
        company_id=1,
        source="defender",
        discovered=True,
        lifecycle_stage="in_use",
    )
    co2_flat = Asset(
        asset_tag="SW-ISO-2",
        name="Miro",
        category="software",
        company_id=co_b.id,
        source="defender",
        discovered=True,
        lifecycle_stage="in_use",
    )
    db.add_all([co1_flat, co2_flat])
    db.commit()
    kept_map = software_gate.kept_ids(db, [co1_flat, co2_flat], "defender")
    assert co1_flat.id not in kept_map
    assert co2_flat.id in kept_map

    # GDPR SAR & erasure scrub software_decisions (including embedded api-token emails) + history
    from app.platform.services import access

    reviewer = _make_user(db, "gdpr.reviewer@example.test", role="editor", company_id=1)
    access.install(db, reviewer)
    scope = software_query.reader(db, reviewer, {"company_id": "1"})
    from dataclasses import replace

    dec = catalogue.create_pre_install_decision(
        db,
        replace(scope, review=True),
        title="Notion",
        publisher="Notion Labs",
        decision="approved",
        reviewer_id=reviewer.id,
        notes=f"Reviewed by {reviewer.email}",
        conditions=f"Contact {reviewer.email} before renewal",
        actor=f"api token CI ({reviewer.email})",
    )
    db.commit()

    from app.register.services import person_erasure

    ident = pseudonymise.ident_of(db, reviewer)
    kinds_by_key = {k.key: k for k in person_erasure.all_kinds()}
    assert "software_decisions" in kinds_by_key
    assert "software_decision_history" in kinds_by_key
    assert len(pseudonymise.section_of(db, ident, kinds_by_key["software_decisions"]).rows) == 1
    assert len(pseudonymise.section_of(db, ident, kinds_by_key["software_decision_history"]).rows) == 1

    admin = _make_user(db, "gdpr.admin@example.test", role="admin", company_id=1)
    person_erasure.erase(db, reviewer, admin)
    db.commit()
    db.expire_all()

    dec_after = db.get(SoftwareDecision, dec.id)
    assert "gdpr.reviewer@example.test" not in (dec_after.decided_by or "")
    assert "gdpr.reviewer@example.test" not in (dec_after.notes or "")
    assert "gdpr.reviewer@example.test" not in (dec_after.conditions or "")
    hist_after = db.query(SoftwareDecisionHistory).filter_by(decision_id=dec.id).one()
    assert "gdpr.reviewer@example.test" not in (hist_after.reviewer_name or "")
    assert "gdpr.reviewer@example.test" not in (hist_after.notes or "")


def test_migration_0011_zero_loss_upgrade_and_downgrade(empty_engine):
    """Core migration 0011 migrates software_requests + software_reviews + freshservice_references with zero data loss and downgrades cleanly."""
    from app import migrate

    from sqlalchemy.orm import Session

    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0010")
    with Session(empty_engine) as s:
        cid = s.execute(text("SELECT id FROM companies ORDER BY id ASC LIMIT 1")).scalar_one()
        co2 = Company(name="Secondary Co", name_key="secondary-co")
        sup = Supplier(name="Figma Inc")
        integ = Integration(kind="freshservice", name="FS", company_id=cid, enabled=True)
        s.add_all([co2, sup, integ])
        s.flush()
        integ2 = Integration(kind="freshservice", name="FS Co2", company_id=co2.id, enabled=True)
        owner2 = User(email="owner2@sec.test", display_name="Owner Two", role="editor", company_id=co2.id, is_active=True)
        s.add_all([integ2, owner2])
        s.commit()
        cid2, sid, iid, iid2, oid2 = co2.id, sup.id, integ.id, integ2.id, owner2.id
    with empty_engine.begin() as conn:
        # Older approved request + newer denied request for the same product -> newer denial MUST win!
        rid_old = conn.execute(
            text(
                """
                INSERT INTO software_requests (
                    fs_ticket, fs_url, grc_reference, application_name, description, purpose,
                    currency, supplier_id, contains_personal_data, ai_used, decision, decision_date,
                    decided_by, conditions, created_by, created_at, updated_at
                )
                VALUES (
                    'SR-776', 'javascript:alert(1)', 'GRC-OLD', 'Figma',
                    'Old approval', 'Old purpose', 'GBP', :sid, 'yes', 'no',
                    'approved', :dd, 'old@acme.test',
                    'Old condition', 'requester@acme.test', NOW(), NOW()
                )
                RETURNING id
                """
            ),
            {"sid": sid, "dd": date(2025, 1, 10)},
        ).scalar_one()
        rid = conn.execute(
            text(
                """
                INSERT INTO software_requests (
                    fs_ticket, fs_url, grc_reference, application_name, description, purpose,
                    currency, supplier_id, contains_personal_data, ai_used, decision, decision_date,
                    decided_by, conditions, created_by, created_at, updated_at
                )
                VALUES (
                    'SR-777', 'https://acme.freshservice.com/tickets/777', 'GRC-99', 'Figma',
                    'Design tool', 'UI prototyping', 'GBP', :sid, 'yes', 'yes',
                    'denied', :dd, 'approver@acme.test',
                    'SSO required', 'requester@acme.test', NOW(), NOW()
                )
                RETURNING id
                """
            ),
            {"sid": sid, "dd": date(2026, 5, 1)},
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO software_reviews (request_id, stage, outcome, reviewer, review_date, reference, notes)
                VALUES (:rid, 'secops', 'approved', 'SecOps Lead', :rd, 'SEC-42', 'Looks good')
                """
            ),
            {"rid": rid, "rd": date(2026, 4, 28)},
        )
        conn.execute(
            text(
                """
                INSERT INTO freshservice_references (company_id, integration_id, kind, external_id, local_id, detail, updated_at)
                VALUES (:cid, :iid, 'request', 'SR-777', :rid, '{"ticket": "SR-777"}'::jsonb, NOW())
                """
            ),
            {"cid": cid, "iid": iid, "rid": rid},
        )
        # Company 2 unlinked request (asset_id IS NULL) resolved via freshservice_references / owner_id
        rid_co2 = conn.execute(
            text(
                """
                INSERT INTO software_requests (
                    fs_ticket, fs_url, application_name, currency, owner_id, decision, decision_date,
                    decided_by, created_at, updated_at
                )
                VALUES (
                    'SR-CO2', 'http://plain.http.example/bad', 'Linear', 'GBP', :oid2,
                    'approved', :dd, 'owner2@sec.test', NOW(), NOW()
                )
                RETURNING id
                """
            ),
            {"oid2": oid2, "dd": date(2026, 6, 1)},
        ).scalar_one()
        conn.execute(
            text(
                """
                INSERT INTO freshservice_references (company_id, integration_id, kind, external_id, local_id, detail, updated_at)
                VALUES (:cid2, :iid2, 'request', 'SR-CO2', :rid2, '{"ticket": "SR-CO2"}'::jsonb, NOW())
                """
            ),
            {"cid2": cid2, "iid2": iid2, "rid2": rid_co2},
        )
        # Existing platform-qualified Intune observation for Figma + null-publisher observation for Linear MUST NOT
        # clear pre_install=TRUE during 0011 upgrade (keys differ from platformless / supplierless migrated requests!).
        intune_id = conn.execute(
            text(
                "INSERT INTO integrations (kind, name, name_key, company_id, enabled, settings) "
                "VALUES ('intune', 'Intune 0011', 'intune 0011', :cid, TRUE, '{}'::jsonb) RETURNING id"
            ),
            {"cid": cid},
        ).scalar_one()
        snap_id = conn.execute(
            text(
                "INSERT INTO software_snapshots (company_id, integration_id, imported_at, complete) "
                "VALUES (:cid, :iid, NOW(), TRUE) RETURNING id"
            ),
            {"cid": cid, "iid": intune_id},
        ).scalar_one()
        asset_id = conn.execute(
            text(
                "INSERT INTO assets (asset_tag, name, category, lifecycle_stage, currency, contains_personal_data, "
                "source, discovered, created_at, updated_at, company_id) "
                "VALUES ('HW-0011-1', 'Laptop', 'hardware', 'in_use', 'GBP', FALSE, 'intune', FALSE, NOW(), NOW(), :cid) "
                "RETURNING id"
            ),
            {"cid": cid},
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO source_records (source, integration_id, external_id, asset_id, payload, synced_at) "
                "VALUES ('intune', :iid, 'dev-0011', :aid, '{}'::jsonb, NOW())"
            ),
            {"iid": intune_id, "aid": asset_id},
        )
        conn.execute(
            text(
                "INSERT INTO software_observations (company_id, integration_id, snapshot_id, fingerprint, device, "
                "publisher, title, platform, opened_at, imported_at) "
                "VALUES (:cid, :iid, :sid, 'fp-figma-win', 'dev-0011', 'Figma Inc', 'Figma', 'windows', NOW(), NOW()), "
                "(:cid2, :iid, :sid, 'fp-linear-null', 'dev-0011', NULL, 'Linear', NULL, NOW(), NOW())"
            ),
            {"cid": cid, "cid2": cid2, "iid": intune_id, "sid": snap_id},
        )
        assert rid_old < rid

    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0011")
    with empty_engine.connect() as conn:
        expected_key = catalogue.product_key("Figma Inc", "Figma")
        dec = conn.execute(
            text("SELECT * FROM software_decisions WHERE company_id = :cid AND product = :prod"),
            {"cid": cid, "prod": expected_key},
        ).mappings().one()
        assert dec["title"] == "Figma"
        assert dec["publisher"] == "Figma Inc"
        assert dec["decision"] == "denied"  # newer request won over older approval!
        assert dec["pre_install"] is True
        assert dec["personal_data"] == "yes"
        assert dec["ai_use"] == "feature"
        assert dec["conditions"] == "SSO required"
        assert dec["service_desk_ref"] == "SR-777"
        assert dec["service_desk_url"] == "https://acme.freshservice.com/tickets/777"
        assert "GRC reference: GRC-99" in (dec["notes"] or "")

        hist = conn.execute(
            text("SELECT stage, decision, reviewer_name, notes FROM software_decision_history WHERE decision_id = :did ORDER BY id"),
            {"did": dec["id"]},
        ).mappings().all()
        assert len(hist) == 3  # newer request + its secops review + older request history preserved
        assert any("SEC-42" in (h["notes"] or "") for h in hist)

        fs_ref = conn.execute(
            text("SELECT company_id, kind, local_id FROM freshservice_references WHERE external_id = 'SR-777'"),
        ).mappings().one()
        assert fs_ref["company_id"] == cid
        assert fs_ref["kind"] == "software_decision"
        assert fs_ref["local_id"] == dec["id"]

        # Company 2 request stayed strictly in Company 2 and stripped unsafe http:// URL!
        dec2 = conn.execute(
            text("SELECT * FROM software_decisions WHERE company_id = :cid2 AND title = 'Linear'"),
            {"cid2": cid2},
        ).mappings().one()
        assert dec2["reviewer_id"] == oid2
        assert dec2["service_desk_url"] is None
        fs_ref2 = conn.execute(
            text("SELECT company_id, kind, local_id FROM freshservice_references WHERE external_id = 'SR-CO2'"),
        ).mappings().one()
        assert fs_ref2["company_id"] == cid2
        assert fs_ref2["kind"] == "software_decision"
        assert fs_ref2["local_id"] == dec2["id"]

    # Downgrade to 0010 and re-upgrade to 0011 cleanly preserves pre_install=True!
    migrate.downgrade(empty_engine, "0010")
    migrate.upgrade(empty_engine)
    with empty_engine.connect() as conn:
        re_dec = conn.execute(
            text("SELECT pre_install FROM software_decisions WHERE company_id = :cid AND product = :prod"),
            {"cid": cid, "prod": expected_key},
        ).mappings().one()
        assert re_dec["pre_install"] is True
    assert FreshserviceReference.__tablename__ == "freshservice_references"
