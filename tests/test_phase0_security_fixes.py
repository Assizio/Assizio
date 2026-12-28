"""Regression tests for Phase 0 security fixes (#106, #123, #142, #150)."""
from __future__ import annotations

import hashlib
import hmac
import re

import pytest

from app import security
from app.models import ApiToken, ServiceAccount, User
from app.platform.services import service_accounts, sso


# ------------------------------------------------------------------ #106: Entra guests refused for email auto-linking
def test_entra_guest_cannot_auto_link_existing_account_by_email(db):
    tenant = "11111111-1111-1111-1111-111111111111"
    oid = "22222222-2222-2222-2222-222222222222"
    existing = User(
        email="contractor@partner.example",
        display_name="External Contractor",
        role="editor",
        is_active=True,
    )
    db.add(existing)
    db.commit()

    config = sso.SsoConfig(
        enabled=True,
        tenant_id=tenant,
        client_id="client-id",
        auto_create=True,
        password_sign_in=True,
    )
    guest_claims = {
        "tid": tenant,
        "iss": sso.issuer_for(tenant),
        "aud": "client-id",
        "oid": oid,
        "exp": 4102444800,
        "amr": ["pwd", "mfa"],
        "preferred_username": "contractor@partner.example",
        "acct": 1,
    }
    with pytest.raises(sso.SsoError) as exc:
        sso.resolve_sign_in(db, config, guest_claims)
    assert exc.value.message == sso.MSG_GUEST
    db.expire_all()
    reloaded = db.get(User, existing.id)
    assert reloaded is not None and reloaded.entra_object_id is None

    # Once explicitly linked (e.g. from the Account page), the same guest can sign in.
    reloaded.entra_tenant_id = tenant
    reloaded.entra_object_id = oid
    db.commit()
    completed = sso.resolve_sign_in(db, config, guest_claims)
    assert completed.user.id == existing.id


# ------------------------------------------------------------------ #123: PRG on API token & service-account token pages
def test_api_token_create_uses_prg_and_encrypted_once_cookie(admin_client, db):
    post = admin_client.post(
        "/admin/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "PRG check", "scope_read": "on"},
    )
    assert post.status_code == 303
    assert post.headers["location"] == "/admin/tokens"
    # The raw plaintext token must never appear in the Set-Cookie header unencrypted.
    set_cookie = post.headers.get("set-cookie", "")
    assert "asz_" not in set_cookie

    first = admin_client.get("/admin/tokens")
    assert first.status_code == 200
    match = re.search(r"asz_[A-Za-z0-9_\-]+", first.text)
    assert match is not None
    secret = match.group(0)

    # Refreshing GET /admin/tokens neither re-shows the secret nor issues a second token.
    second = admin_client.get("/admin/tokens")
    assert second.status_code == 200
    assert secret not in second.text
    assert db.query(ApiToken).filter_by(name="PRG check").count() == 1


def test_service_account_token_create_uses_prg_and_scopes_flash_to_account(admin_client, db):
    from app.platform import extensions

    if not extensions.load().has("ee.intelligence"):
        pytest.skip("Service account admin routes require Assizio Intelligence")
    from ee.intelligence.platform.services import service_account_admin

    admin = db.query(User).filter_by(email="admin@example.test").one()
    acct_a = service_account_admin.create(db, admin, "Sync A", "Test A", "viewer")
    acct_b = service_account_admin.create(db, admin, "Sync B", "Test B", "viewer")
    db.commit()

    post = admin_client.post(
        f"/admin/service-accounts/{acct_a.id}/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "SA PRG", "scope_read": "on"},
    )
    assert post.status_code == 303
    assert post.headers["location"] == f"/admin/service-accounts/{acct_a.id}"
    assert "asz_" not in post.headers.get("set-cookie", "")

    # Opening another account's page must not reveal acct_a's secret (and clears the stash).
    other = admin_client.get(f"/admin/service-accounts/{acct_b.id}")
    assert other.status_code == 200
    assert "asz_" not in other.text

    # Re-issuing on acct_a and opening acct_a directly reveals it strictly once.
    post2 = admin_client.post(
        f"/admin/service-accounts/{acct_a.id}/tokens/new",
        data={"csrf_token": admin_client.csrf_token, "name": "SA PRG 2", "scope_read": "on"},
    )
    assert post2.status_code == 303
    shown = admin_client.get(f"/admin/service-accounts/{acct_a.id}")
    match = re.search(r"asz_[A-Za-z0-9_\-]+", shown.text)
    assert match is not None
    assert match.group(0) not in admin_client.get(f"/admin/service-accounts/{acct_a.id}").text
    assert db.query(ServiceAccount).count() == 2


# ------------------------------------------------------------------ #142: Separate derived key for credential_stamp
def test_credential_stamp_uses_purpose_derived_key_not_raw_secret(db):
    user = db.query(User).filter_by(email="admin@example.test").one()
    secret = "a-very-long-test-secret-key-for-142-verification"
    raw_hmac = hmac.new(secret.encode(), (user.password_hash or "").encode(), hashlib.sha256).hexdigest()[:32]
    stamp = security.credential_stamp(user, secret)
    assert stamp != raw_hmac
    assert len(stamp) == 32
    assert stamp == security.credential_stamp(user, secret)


# ------------------------------------------------------------------ #150: Expanded common password blocklist
@pytest.mark.parametrize(
    "weak",
    [
        "password1234",
        "Password123456",
        "123456789012",
        "qwertyuiop12",
        "LetMeIn12345",
        "Welcome12345!",
        "Assizio12345",
        "CorrectHorseBatteryStaple",
        "1qaz2wsx3edc",
    ],
)
def test_common_password_blocklist_refuses_known_weak_passwords(weak):
    assert "That password is too common." in security.password_problems(weak, 12)


def test_common_password_blocklist_allows_strong_passphrase():
    assert security.password_problems("Harbour-Kestrel-49-Lantern!", 12) == []
    assert len(security._common_passwords()) >= 200
