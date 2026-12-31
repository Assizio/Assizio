"""Tests for Wave 23 Slice 23.1: HMAC-signed cursor pagination, /api/v1/people, and /api/v1/suggestions."""
from __future__ import annotations

from datetime import date, timedelta

from app.models import (
    AccessLimit,
    Asset,
    AssetTag,
    Company,
    Contract,
    CustomRole,
    ServiceAccount,
    Suggestion,
    Tag,
    User,
    issue_token,
    utcnow,
)
from app.security import hash_password


def _make_user(
    db,
    *,
    email: str,
    display_name: str,
    role: str = "viewer",
    company_id: int | None = None,
    department: str | None = None,
    is_active: bool = True,
    entra_account_state: str | None = None,
    custom_role_id: int | None = None,
) -> User:
    if company_id is None:
        company_id = db.query(Company).order_by(Company.id).first().id
    u = User(
        email=email,
        display_name=display_name,
        role=role,
        company_id=company_id,
        department=department,
        is_active=is_active,
        entra_account_state=entra_account_state,
        custom_role_id=custom_role_id,
        password_hash=hash_password("TestPass123!@#"),
    )
    db.add(u)
    db.flush()
    return u


def _bearer(db, owner: User, *, scopes: tuple[str, ...] = ("read",)) -> dict[str, str]:
    _row, plain = issue_token(db, "test-tok", owner, scopes, 30)
    db.commit()
    return {"Authorization": f"Bearer {plain}"}


def test_assets_cursor_pagination_and_tamper_resistance(admin_client, make_asset):
    ids = [make_asset(name=f"Laptop {i}").id for i in range(5)]

    # Mutually exclusive ?page=&cursor= MUST fail with 400
    assert admin_client.get("/api/v1/assets?page=1&cursor=").status_code == 400

    # Walk all 5 assets in pages of 2 with zero skips/duplicates
    seen: list[int] = []
    cursor = ""
    pages = 0
    while True:
        r = admin_client.get("/api/v1/assets", params={"cursor": cursor, "limit": 2})
        assert r.status_code == 200
        body = r.json()
        assert set(body.keys()) == {"items", "limit", "next_cursor", "has_more"}
        seen.extend(row["id"] for row in body["items"])
        pages += 1
        if not body["has_more"]:
            assert body["next_cursor"] is None
            assert "X-Next-Cursor" not in r.headers
            break
        assert body["next_cursor"]
        assert r.headers.get("X-Next-Cursor") == body["next_cursor"]
        cursor = body["next_cursor"]

    assert seen == ids
    assert pages == 3

    # Capture a valid cursor for tamper/mismatch checks
    first = admin_client.get("/api/v1/assets", params={"cursor": "", "limit": 2}).json()
    tok = first["next_cursor"]
    assert tok

    # Tampered signature -> 400
    bad_sig = tok[:-2] + ("AA" if not tok.endswith("AA") else "BB")
    assert admin_client.get("/api/v1/assets", params={"cursor": bad_sig, "limit": 2}).status_code == 400

    # Filter mismatch -> 400
    assert admin_client.get("/api/v1/assets", params={"cursor": tok, "category": "hardware", "limit": 2}).status_code == 400

    # Cross-endpoint reuse -> 400
    assert admin_client.get("/api/v1/contracts", params={"cursor": tok, "limit": 2}).status_code == 400

    # Cross-endpoint reuse when sort_spec & filter_hash are identical (e.g. people vs identities) MUST still fail
    import pytest
    from app.platform.schemas import api_v1 as schemas

    same_sort_tok = schemas.encode_cursor(
        "test-secret-key",
        resource="people",
        sort_spec="lower_display_name:asc,id:asc",
        filter_hash="abc123",
        keys=("alice",),
        last_id=1,
    )
    with pytest.raises(schemas.CursorError, match="endpoint"):
        schemas.decode_cursor(
            "test-secret-key",
            same_sort_tok,
            resource="identities",
            sort_spec="lower_display_name:asc,id:asc",
            filter_hash="abc123",
            expected_key_count=1,
        )

    # Repeated cursor smuggling (?cursor=TAMPERED&cursor=) MUST fail with 400
    assert admin_client.get(f"/api/v1/assets?cursor={bad_sig}&cursor=&limit=2").status_code == 400

    # Malformed -> 400
    assert admin_client.get("/api/v1/assets", params={"cursor": "not-a-cursor", "limit": 2}).status_code == 400


def test_contracts_cursor_pagination_handles_nulls_last_deterministically(admin_client, db, make_contract):
    today = date.today()
    # Mix dated contracts (including duplicate end_date) and undated (NULL end_date) contracts
    c1 = make_contract(name="Alpha", end_date=today + timedelta(days=10))
    c2 = make_contract(name="Beta", end_date=today + timedelta(days=10))
    c3 = make_contract(name="Gamma", end_date=today + timedelta(days=30))
    c4 = make_contract(name="Delta", end_date=None)
    c5 = make_contract(name="Epsilon", end_date=None)
    db.commit()

    expected_order = [c1.id, c2.id, c3.id, c4.id, c5.id]

    seen: list[int] = []
    cursor = ""
    while True:
        r = admin_client.get("/api/v1/contracts", params={"cursor": cursor, "limit": 2})
        assert r.status_code == 200
        body = r.json()
        seen.extend(row["id"] for row in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]

    assert seen == expected_order


def test_people_api_v1_filters_cursor_rbac_and_company_isolation(client, db):
    co_a = db.query(Company).order_by(Company.id).first()
    co_b = Company(name="Other Co", name_key="other co")
    db.add(co_b)
    db.flush()

    admin_a = db.query(User).filter_by(email="admin@example.test").one()
    alice = _make_user(db, email="alice@a.test", display_name="Alice Active", department="Engineering", company_id=co_a.id)
    bob = _make_user(
        db, email="bob@a.test", display_name="Bob Leaver", department="Finance",
        is_active=False, entra_account_state="disabled", company_id=co_a.id,
    )
    carol_b = _make_user(db, email="carol@b.test", display_name="Carol B", department="Engineering", company_id=co_b.id)

    # Custom role WITHOUT people:view
    no_people_role = CustomRole(
        name="Assets Only",
        name_key="assets only",
        permissions={"areas": {"assets": "view", "people": "none"}, "actions": []},
    )
    db.add(no_people_role)
    db.flush()
    no_people_user = _make_user(
        db, email="nopeople@a.test", display_name="No People", role="custom",
        custom_role_id=no_people_role.id, company_id=co_a.id,
    )
    db.commit()

    hdr_admin = _bearer(db, admin_a)
    hdr_no_people = _bearer(db, no_people_user)

    # RBAC: role without people:view gets 403 (both HTTP middleware & direct handler defense-in-depth)
    assert client.get("/api/v1/people", headers=hdr_no_people).status_code == 403
    assert client.get(f"/api/v1/people/{alice.id}", headers=hdr_no_people).status_code == 403
    import pytest
    from fastapi import HTTPException
    from starlette.requests import Request as StarletteRequest
    from app.platform.routes.api import people_list

    fake_req = StarletteRequest({"type": "http", "method": "GET", "path": "/api/v1/people", "query_string": b"", "headers": []})
    with pytest.raises(HTTPException) as exc_info:
        people_list(fake_req, db=db, user=no_people_user)
    assert exc_info.value.status_code == 403

    # Unknown param & bad bool -> 400
    assert client.get("/api/v1/people?bogus=1", headers=hdr_admin).status_code == 400
    assert client.get("/api/v1/people?leaver=maybe", headers=hdr_admin).status_code == 400

    # Company isolation: Carol (Company B) never appears and detail returns 404
    r_all = client.get("/api/v1/people", headers=hdr_admin)
    assert r_all.status_code == 200
    all_emails = {row["email"] for row in r_all.json()["items"]}
    assert "alice@a.test" in all_emails and "bob@a.test" in all_emails
    assert "carol@b.test" not in all_emails
    assert client.get(f"/api/v1/people/{carol_b.id}", headers=hdr_admin).status_code == 404

    # No secret fields exposed
    detail = client.get(f"/api/v1/people/{alice.id}", headers=hdr_admin).json()
    assert detail["email"] == "alice@a.test"
    assert "password_hash" not in detail and "mfa_secret" not in detail and "notes" not in detail

    # Filter by leaver=true & department
    r_leavers = client.get("/api/v1/people?leaver=true", headers=hdr_admin).json()
    assert [row["email"] for row in r_leavers["items"]] == ["bob@a.test"]
    assert r_leavers["items"][0]["is_leaver"] is True

    # Repeated filter parameter MUST fail with 400
    assert client.get("/api/v1/people?leaver=bogus&leaver=true", headers=hdr_admin).status_code == 400

    # Cross-caller cursor replay MUST fail with 400
    p1_admin = client.get("/api/v1/people", headers=hdr_admin, params={"cursor": "", "limit": 1}).json()
    assert p1_admin["next_cursor"]
    viewer_a = _make_user(db, email="viewer2@a.test", display_name="Zed Viewer", role="viewer", company_id=co_a.id)
    db.commit()
    hdr_viewer2 = _bearer(db, viewer_a)
    assert client.get("/api/v1/people", headers=hdr_viewer2, params={"cursor": p1_admin["next_cursor"], "limit": 1}).status_code == 400

    # Unicode display_name cursor pagination never skips or loops
    uni = _make_user(db, email="istanbul@a.test", display_name="İstanbul Ops", company_id=co_a.id)
    db.commit()
    r_all_now = client.get("/api/v1/people", headers=hdr_admin).json()

    # Cursor walk across all Company A people
    seen_ids: list[int] = []
    cursor = ""
    while True:
        rc = client.get("/api/v1/people", headers=hdr_admin, params={"cursor": cursor, "limit": 2})
        assert rc.status_code == 200
        body = rc.json()
        seen_ids.extend(row["id"] for row in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]
    assert len(seen_ids) == r_all_now["total"]
    assert uni.id in seen_ids
    assert len(set(seen_ids)) == len(seen_ids)


def test_suggestions_api_v1_tag_limits_company_isolation_and_cursor(client, db, make_asset):
    co_a = db.query(Company).order_by(Company.id).first()
    co_b = Company(name="Company B", name_key="company b")
    db.add(co_b)
    db.flush()

    admin_a = db.query(User).filter_by(email="admin@example.test").one()
    tag_uk = Tag(name="UK", name_key="uk")
    tag_us = Tag(name="US", name_key="us")
    db.add_all([tag_uk, tag_us])
    db.flush()

    a_uk = make_asset(name="UK Laptop")
    a_us = make_asset(name="US Laptop")
    db.add_all([AssetTag(asset_id=a_uk.id, tag_id=tag_uk.id), AssetTag(asset_id=a_us.id, tag_id=tag_us.id)])
    a_b = Asset(asset_tag="HW-999991", name="Co B Laptop", category="hardware", company_id=co_b.id)
    db.add(a_b)
    db.flush()

    now = utcnow()
    s_uk = Suggestion(
        company_id=co_a.id, tier="deterministic", rule_key="unowned", fingerprint=f"unowned:asset:{a_uk.id}",
        severity="high", status="pending", title="UK asset has no owner", rationale="Assign an owner.",
        entity_type="asset", entity_id=a_uk.id, created_at=now - timedelta(minutes=2), updated_at=now,
    )
    s_us = Suggestion(
        company_id=co_a.id, tier="deterministic", rule_key="unowned", fingerprint=f"unowned:asset:{a_us.id}",
        severity="critical", status="pending", title="US asset has no owner", rationale="Assign an owner.",
        entity_type="asset", entity_id=a_us.id, created_at=now - timedelta(minutes=1), updated_at=now,
    )
    s_b = Suggestion(
        company_id=co_b.id, tier="deterministic", rule_key="unowned", fingerprint=f"unowned:asset:{a_b.id}",
        severity="critical", status="pending", title="Company B asset unowned", rationale="Assign an owner.",
        entity_type="asset", entity_id=a_b.id, created_at=now, updated_at=now,
    )
    db.add_all([s_uk, s_us, s_b])
    db.flush()

    uk_viewer = _make_user(db, email="uk-viewer@a.test", display_name="UK Viewer", role="viewer", company_id=co_a.id)
    db.add(AccessLimit(user_id=uk_viewer.id, tag_id=tag_uk.id))
    db.commit()

    hdr_admin = _bearer(db, admin_a)
    hdr_uk = _bearer(db, uk_viewer)

    # Admin sees both Co A findings, never Co B
    r_admin = client.get("/api/v1/suggestions", headers=hdr_admin)
    assert r_admin.status_code == 200
    assert [row["id"] for row in r_admin.json()["items"]] == [s_us.id, s_uk.id]
    assert client.get(f"/api/v1/suggestions/{s_b.id}", headers=hdr_admin).status_code == 404

    # Tag-limited UK viewer sees ONLY s_uk, gets 404 on s_us, and cursor pagination never leaks s_us
    r_uk = client.get("/api/v1/suggestions", headers=hdr_uk)
    assert r_uk.status_code == 200
    assert r_uk.json()["total"] == 1
    assert [row["id"] for row in r_uk.json()["items"]] == [s_uk.id]
    assert client.get(f"/api/v1/suggestions/{s_us.id}", headers=hdr_uk).status_code == 404

    r_uk_cur = client.get("/api/v1/suggestions", headers=hdr_uk, params={"cursor": "", "limit": 1})
    assert r_uk_cur.status_code == 200
    assert [row["id"] for row in r_uk_cur.json()["items"]] == [s_uk.id]
    assert r_uk_cur.json()["has_more"] is False

    # Admin cursor walk in severity DESC order (critical -> high)
    p1 = client.get("/api/v1/suggestions", headers=hdr_admin, params={"cursor": "", "limit": 1}).json()
    assert [row["id"] for row in p1["items"]] == [s_us.id]
    assert p1["has_more"] is True and p1["next_cursor"]
    p2 = client.get("/api/v1/suggestions", headers=hdr_admin, params={"cursor": p1["next_cursor"], "limit": 1}).json()
    assert [row["id"] for row in p2["items"]] == [s_uk.id]
    assert p2["has_more"] is False

    # Invalid filter params -> 400
    assert client.get("/api/v1/suggestions?severity=bogus", headers=hdr_admin).status_code == 400
    assert client.get("/api/v1/suggestions?unknown=1", headers=hdr_admin).status_code == 400

    # Unallocated service account (company_id=None) sees empty list and 404
    sa = ServiceAccount(name="Unallocated API SA", role="viewer", is_active=True, company_id=None)
    db.add(sa)
    db.flush()
    _tok, sa_plain = issue_token(db, "sa-tok", admin_a, ("read",), 30, service_account=sa)
    db.commit()
    hdr_sa = {"Authorization": f"Bearer {sa_plain}"}
    assert client.get("/api/v1/suggestions", headers=hdr_sa).json()["items"] == []
    assert client.get(f"/api/v1/suggestions/{s_uk.id}", headers=hdr_sa).status_code == 404

    # #1009 withheld rationale: suggestion referencing an out-of-tag related asset MUST withhold rationale
    s_uk.evidence_json = {"related": [{"type": "asset", "id": a_us.id, "label": "US Laptop"}]}
    s_uk.rationale = "Linked to secret US Laptop outside UK scope."
    s_uk.case_owner_id = admin_a.id
    s_uk.resolved_by = "admin@example.test"
    # ai_enrichment suggestion must be hidden/404 when AI enrichment is unavailable
    s_ai = Suggestion(
        company_id=co_a.id, tier="ai_enrichment", rule_key="ai_owner", fingerprint=f"ai_owner:asset:{a_uk.id}",
        severity="medium", status="pending", title="AI owner suggestion", rationale="AI proposed owner.",
        entity_type="asset", entity_id=a_uk.id, created_at=now, updated_at=now,
    )
    no_ppl_role = CustomRole(
        name="Assets No People Sug",
        name_key="assets no people sug",
        permissions={"areas": {"assets": "view", "people": "none"}, "actions": []},
    )
    db.add_all([s_ai, no_ppl_role])
    db.flush()
    no_ppl_user = _make_user(
        db, email="noppl-sug@a.test", display_name="No People Sug", role="custom",
        custom_role_id=no_ppl_role.id, company_id=co_a.id,
    )
    db.commit()

    from app.collaboration.services import inbox_view

    r_uk_withheld = client.get(f"/api/v1/suggestions/{s_uk.id}", headers=hdr_uk)
    assert r_uk_withheld.status_code == 200
    assert r_uk_withheld.json()["rationale"] == inbox_view.WITHHELD
    assert "US Laptop" not in r_uk_withheld.json()["rationale"]
    r_uk_list_withheld = client.get("/api/v1/suggestions", headers=hdr_uk, params={"cursor": "", "limit": 5})
    assert r_uk_list_withheld.json()["items"][0]["rationale"] == inbox_view.WITHHELD

    # people:none redacts case_owner_id and human resolved_by email
    hdr_no_ppl = _bearer(db, no_ppl_user)
    det_no_ppl = client.get(f"/api/v1/suggestions/{s_uk.id}", headers=hdr_no_ppl).json()
    assert det_no_ppl["case_owner_id"] is None
    assert det_no_ppl["resolved_by"] is None

    # ai_enrichment hidden from list & 404 on detail when AI enrichment is unavailable
    assert client.get(f"/api/v1/suggestions/{s_ai.id}", headers=hdr_admin).status_code == 404
    r_ai_list = client.get("/api/v1/suggestions?tier=ai_enrichment", headers=hdr_admin)
    assert r_ai_list.status_code == 200 and r_ai_list.json()["items"] == []

    # Normalized default status=pending matches omitted status in cursor pagination
    c1 = client.get("/api/v1/suggestions", headers=hdr_admin, params={"cursor": "", "limit": 1}).json()
    c2 = client.get("/api/v1/suggestions", headers=hdr_admin, params={"status": "pending", "cursor": c1["next_cursor"], "limit": 1})
    assert c2.status_code == 200
