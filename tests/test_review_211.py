"""Regression tests for the outside review of 2.11.0 (fixed in 2.12.0).

Each test pins one finding: it fails on the 2.11.0 code and passes with the fix. The findings and
the reasons for those not taken are in the review notes.

Core's tests. Those that need ee/ are in ee/tests/test_review_211.py.
"""

from __future__ import annotations

import email.policy
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from lxml.html import document_fromstring
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import security
from app.collaboration.services import checkouts, confirmations
from app.connectors import entra, tls
from app.connectors.base import ConnectorError, DiscoveredDevice, HttpClient, SecurityCounts
from app.connectors.reconcile import run_sync
from app.ids import MAX_ID, parse_id
from app.main import MAX_REQUEST_BYTES, SECURITY_HEADERS
from app.models import AssetCheckout, AuditEvent, DeviceSecurity, Integration, SourceRecord, Team, TeamMember, User
from app.platform.services import mail, sso
from app.register.routes.assets import _asset_to_form
from app.register.services import assets as asset_service, teams
from tests.html_query import one  # noqa: F401
from tests.test_exports import _token_from  # noqa: F401


NOW = datetime(2026, 11, 28, 15, 0, 0)


TENANT = "11111111-2222-3333-4444-555555555555"


def _user(db, email_address, role="viewer", active=True, password=None):
    user = User(email=email_address, display_name=email_address.split("@")[0].title(), role=role,
                is_active=active, password_hash=security.hash_password(password) if password else None)
    db.add(user)
    db.commit()
    return user


def _sign_in(client, user, via="password"):
    client.csrf_token = client.post(f"/test/sign-in/{user.id}?via={via}").json()["csrf"]
    return client


# ============================================================ sign-in
def test_wrong_passwords_against_a_passwordless_account_are_not_counted(db):
    """Pins: Microsoft-only accounts were locked by wrong passwords typed against them."""
    user = _user(db, "entra.only@example.test")
    for _ in range(security.LOCKOUT_THRESHOLD + 2):
        assert security.authenticate(db, user.email, "anything at all") is None
    db.refresh(user)
    assert (user.failed_logins or 0) == 0 and user.locked_until is None


def test_lockout_is_applied_in_the_counting_statement(db):
    user = _user(db, "pw@example.test", password="right password here")
    for _ in range(security.LOCKOUT_THRESHOLD):
        security.authenticate(db, user.email, "wrong")
    db.refresh(user)
    assert user.locked_until is not None and user.failed_logins == 0
    assert security.authenticate(db, user.email, "right password here") is None  # locked


def test_authenticate_alone_does_not_record_last_sign_in(db):
    """#381: the sign-in route records it once the sign-in is complete (tests/test_next_auth_fixes.py)."""
    user = _user(db, "pw2@example.test", password="right password here")
    signed_in = security.authenticate(db, user.email, "right password here")
    assert signed_in is not None and signed_in.last_sign_in_at is None


def test_authenticate_hands_the_connection_back_before_hashing(db, monkeypatch):
    """Pins: the read transaction (and its pooled connection) was held while scrypt ran."""
    user = _user(db, "pw3@example.test", password="right password here")
    seen = []
    real = security.verify_password

    def spy(password, hashed):
        seen.append(db.in_transaction())
        return real(password, hashed)

    monkeypatch.setattr(security, "verify_password", spy)
    security.authenticate(db, user.email, "right password here")
    assert seen == [False]


def test_a_post_without_a_session_token_is_refused_before_the_body_is_read(client, monkeypatch):
    """Pins: require_csrf parsed (and spooled) the whole form before finding there was no session.

    Only for routes that read the form themselves (form_fields, or none at all): FastAPI parses
    declared Form(...) parameters before any dependency runs, so for those the request size cap in
    app.main is the protection."""
    from starlette.requests import Request

    async def boom(self, *a, **kw):
        raise AssertionError("the body was read")

    monkeypatch.setattr(Request, "form", boom)
    response = client.post("/logout", data={"pad": "x"})
    assert response.status_code == 403


def test_a_non_ascii_csrf_token_is_a_403_not_a_500(admin_client):
    response = admin_client.post("/logout", data={"csrf_token": "tökén"})
    assert response.status_code == 403


def test_form_action_allows_the_microsoft_redirect():
    """Pins: Connect Microsoft account redirects to login.microsoftonline.com after a form post,
    and Chrome/Edge apply form-action to that redirect (checked with a browser probe for 2.12.0)."""
    policy = SECURITY_HEADERS["Content-Security-Policy"]
    directive = next(part.strip() for part in policy.split(";") if part.strip().startswith("form-action"))
    assert directive == "form-action 'self' https://login.microsoftonline.com"


def test_safe_next_is_length_capped():
    from app.platform.routes.auth import safe_next

    assert safe_next("/" + "a" * 5000) == "/"
    assert safe_next("/assets?q=1") == "/assets?q=1"


# ============================================================ request size and database
def test_a_declared_oversized_body_is_refused_with_413(client):
    response = client.post("/login", content=b"x", headers={"content-length": str(MAX_REQUEST_BYTES + 1),
                                                             "content-type": "application/x-www-form-urlencoded"})
    assert response.status_code == 413


def test_a_chunked_oversized_body_is_refused_with_413(admin_client):
    def chunks():
        block = b"a" * (1024 * 1024)
        for _ in range(MAX_REQUEST_BYTES // len(block) + 2):
            yield block

    response = admin_client.post("/admin/branding", content=chunks(),
                                 headers={"content-type": "multipart/form-data; boundary=x",
                                          "x-csrf-token": admin_client.csrf_token})
    assert response.status_code == 413


def test_a_body_under_the_cap_still_works(admin_client):
    response = admin_client.post("/logout", data={"csrf_token": admin_client.csrf_token, "pad": "x" * 100_000})
    assert response.status_code == 303


def test_database_sessions_run_in_utc(db):
    assert db.execute(text("SHOW TIME ZONE")).scalar() == "UTC"


def test_migrations_take_the_advisory_lock(app, monkeypatch):
    from app import migrate

    statements = []
    real = migrate._run_guarded

    def spy(engine, action, *timeouts):  # 2.50.0: upgrade() also passes the lock and statement timeouts
        def wrapped(conn):
            statements.append(conn.execute(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :id AND pid = pg_backend_pid()"),
                {"id": migrate.MIGRATION_LOCK_ID}).scalar())
            action(conn)
        real(engine, wrapped, *timeouts)

    monkeypatch.setattr(migrate, "_run_guarded", spy)
    migrate.upgrade(app.state.engine)
    assert statements == [1]


# ============================================================ ids
@pytest.mark.parametrize("raw, expected", [
    ("1", 1), (" 42 ", 42), (str(MAX_ID), MAX_ID), (str(MAX_ID + 1), None), ("99999999999999999999", None),
    ("0", None), ("-1", None), ("１", None), ("²", None), ("", None), (None, None), ("1.0", None),
])
def test_parse_id(raw, expected):
    assert parse_id(raw) == expected


def test_an_owner_id_past_the_integer_range_is_a_form_error(app, db, make_asset):
    """Pins: db.get(User, 99999999999) raised DataError, a 500 that lost the form."""
    asset = make_asset(name="Laptop")
    form = _asset_to_form(asset, db)
    form["owner_id"] = "99999999999"
    errors = asset_service.apply_asset_form(asset, form, db, app.state.settings)
    db.rollback()
    assert any("Owner must be an existing user" in e for e in errors)


def test_api_owner_filter_past_the_integer_range_is_a_400(admin_client):
    response = admin_client.get("/api/v1/assets", params={"owner": "99999999999"})
    assert response.status_code == 400


# ============================================================ Microsoft sign-in
@pytest.mark.parametrize("claims, guest", [
    ({"acct": 1}, True),
    ({"acct": "1"}, True),
    ({"acct": 0}, False),
    ({"upn": "jane_contoso.com#EXT#@tenant.onmicrosoft.com"}, True),
    ({"idp": "https://sts.windows.net/99999999-8888-7777-6666-555555555555/"}, True),
    ({"idp": f"https://sts.windows.net/{TENANT}/"}, False),
    ({"idp": "live.com"}, True),
    ({}, False),
])
def test_is_guest(claims, guest):
    assert sso.is_guest(claims, TENANT) is guest


def test_a_guest_gets_no_automatic_account(db):
    """Pins: a B2B guest's token carries the tenant's tid, so auto_create gave them an account."""
    config = sso.SsoConfig(enabled=True, tenant_id=TENANT, client_id="66666666-7777-8888-9999-aaaaaaaaaaaa",
                           auto_create=True, require_mfa=False)
    claims = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "tid": TENANT,
              "oid": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff", "preferred_username": "guest@partner.example",
              "name": "Guest", "acct": 1, "amr": ["pwd", "mfa"],
              "aud": "66666666-7777-8888-9999-aaaaaaaaaaaa", "exp": 4_000_000_000}  # 2.47.0: aud and exp checked
    with pytest.raises(sso.SsoError) as info:
        sso.resolve_sign_in(db, config, claims)
    assert info.value.message == sso.MSG_GUEST
    assert db.query(User).filter_by(email="guest@partner.example").count() == 0
    assert sso.error_message(sso.error_code(sso.MSG_GUEST)) == sso.MSG_GUEST


def test_msal_clients_are_reused_and_dropped_on_refresh(app, db, monkeypatch):
    made = []

    class Fake:
        def __init__(self, *args):
            made.append(args)

    monkeypatch.setattr(sso, "msal_factory", Fake)
    monkeypatch.setattr(sso, "client_secret", lambda db, key: "secret-value")
    config = sso.SsoConfig(enabled=True, tenant_id=TENANT, client_id="66666666-7777-8888-9999-aaaaaaaaaaaa")
    first = sso._msal_app(db, config, "key")
    assert sso._msal_app(db, config, "key") is first and len(made) == 1
    sso.refresh_policy(app, db)
    assert sso._msal_app(db, config, "key") is not first and len(made) == 2


def test_an_unreachable_microsoft_is_a_retry_message(db, monkeypatch):
    import requests

    def unreachable(*args):
        raise requests.exceptions.ConnectionError("no route")

    monkeypatch.setattr(sso, "msal_factory", unreachable)
    monkeypatch.setattr(sso, "client_secret", lambda db, key: "secret-value")
    sso.clear_msal_clients()
    config = sso.SsoConfig(enabled=True, tenant_id=TENANT, client_id="66666666-7777-8888-9999-aaaaaaaaaaaa")
    with pytest.raises(sso.SsoError) as info:
        sso._msal_app(db, config, "key")
    assert info.value.message == sso.MSG_RETRY


def test_break_glass_needs_a_password(db):
    """Pins: a Microsoft-only admin could be marked break-glass, which can never sign in with a password."""
    admin = _user(db, "entra.admin@example.test", role="admin")
    policy = sso.policy_from(sso.SsoConfig(enabled=True, tenant_id=TENANT, password_sign_in=True))
    problem = sso.break_glass_problem(db, admin, "admin", True, True, policy)
    assert problem and "password" in problem


# ============================================================ reconcile
class _Fake:
    provides_software = False

    def __init__(self, kind, devices, counts=None):
        self.kind, self.devices, self.counts = kind, devices, counts
        self.secrets = {}

    def fetch_devices(self):
        return iter(self.devices)

    def fetch_security_counts(self):
        return self.counts


def _integration(db, kind):
    row = Integration(kind=kind, enabled=True, settings={})
    db.add(row)
    db.commit()
    return row


def test_an_overlong_external_id_is_left_out_with_a_note(db):
    """Pins: the id was cut to 200 characters, so the next sync could never find the record again."""
    row = _integration(db, "intune")
    long_id = "x" * 201
    result = run_sync(db, row, _Fake("intune", [DiscoveredDevice(source="intune", external_id=long_id, hostname="h1"),
                                                DiscoveredDevice(source="intune", external_id="ok", hostname="h2")]), "t")
    db.commit()
    assert result.fetched == 1
    assert any("longer than 200" in note for note in result.notes)
    assert db.query(SourceRecord).count() == 1


def test_a_deactivated_person_is_never_assigned_by_a_sync(db):
    _user(db, "left@example.test", active=False)
    row = _integration(db, "intune")
    run_sync(db, row, _Fake("intune", [DiscoveredDevice(source="intune", external_id="d1", hostname="pc1",
                                                        assigned_user_email="left@example.test")]), "t")
    db.commit()
    record = db.query(SourceRecord).one()
    assert record.asset.assigned_user_id is None


def test_a_sync_never_reassigns_a_device_with_check_out_history(db, make_asset):
    """Pins: after a return cleared the assigned user, the next Intune sync handed the laptop back."""
    alice = _user(db, "alice@example.test")
    editor = _user(db, "ed@example.test", role="editor")
    asset = make_asset(name="Laptop", serial_number="SN-1")
    checkouts.check_out(db, asset, alice, editor, {}, now=NOW)
    db.commit()
    checkouts.record_return(db, asset, editor, {}, now=NOW + timedelta(hours=1))
    db.commit()
    assert asset.assigned_user_id is None
    row = _integration(db, "intune")
    run_sync(db, row, _Fake("intune", [DiscoveredDevice(source="intune", external_id="d1", serial_number="SN-1",
                                                        assigned_user_email="alice@example.test")]), "t")
    db.commit()
    db.refresh(asset)
    assert asset.assigned_user_id is None


def test_new_devices_get_their_counts_on_the_first_sync(db):
    """A new asset's record was always flushed by the asset's own audit entry; kept as a guard."""
    row = _integration(db, "tenable")
    dev = DiscoveredDevice(source="tenable", external_id="t-1", hostname="srv1", serial_number="S1")
    run_sync(db, row, _Fake("tenable", [dev], {"t-1": SecurityCounts(critical=2, high=0, medium=0, low=0)}), "t")
    db.commit()
    assert db.query(DeviceSecurity).one().critical == 2


def test_a_device_matched_to_an_existing_asset_gets_its_counts_on_the_first_sync(db, make_asset):
    """The record of a device matched to an asset that needed no change was never flushed before
    device_security.store looked it up, so its counts were dropped on the first sync."""
    asset = make_asset(name="srv1", hostname="srv1", serial_number="S1")
    row = _integration(db, "tenable")
    first = DiscoveredDevice(source="tenable", external_id="t-1", hostname="srv1", serial_number="S1")
    run_sync(db, row, _Fake("tenable", [first], {}), "t")  # links the record
    db.commit()
    db.query(SourceRecord).delete()
    db.commit()
    run_sync(db, row, _Fake("tenable", [first], {"t-1": SecurityCounts(critical=4, high=0, medium=0, low=0)}), "t")
    db.commit()
    assert db.query(DeviceSecurity).filter_by(asset_id=asset.id).one().critical == 4


def test_retired_devices_keep_their_last_counts(db):
    """Pins: a terminated host got zeros, so it looked freshly clean."""
    row = _integration(db, "tenable")
    dev = DiscoveredDevice(source="tenable", external_id="t-1", hostname="srv1", serial_number="S1")
    run_sync(db, row, _Fake("tenable", [dev], {"t-1": SecurityCounts(critical=5, high=0, medium=0, low=0)}), "t")
    db.commit()
    gone = DiscoveredDevice(source="tenable", external_id="t-1", hostname="srv1", serial_number="S1",
                            retired_in_source=True)
    run_sync(db, row, _Fake("tenable", [gone], {}), "t")
    db.commit()
    assert db.query(DeviceSecurity).one().critical == 5


def test_reconcile_takes_per_integration_and_match_key_locks(db):
    from app.connectors.reconcile import INTEGRATION_SYNC_LOCK_CLASS, MATCH_KEY_LOCK_CLASS, RECONCILE_LOCK_ID

    row = _integration(db, "intune")
    run_sync(db, row, _Fake("intune", [DiscoveredDevice(source="intune", external_id="d1", hostname="pc1")]), "t")
    per_int = db.execute(
        text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = CAST(:c AS oid) "
             "AND objid = CAST(:o AS oid) AND pid = pg_backend_pid()"),
        {"c": INTEGRATION_SYNC_LOCK_CLASS, "o": row.id},
    ).scalar()
    key_locks = db.execute(
        text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = CAST(:c AS oid) "
             "AND pid = pg_backend_pid()"),
        {"c": MATCH_KEY_LOCK_CLASS},
    ).scalar()
    old_global = db.execute(
        text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :id AND pid = pg_backend_pid()"),
        {"id": RECONCILE_LOCK_ID},
    ).scalar()
    db.rollback()
    assert per_int == 1
    assert key_locks >= 1
    assert old_global == 0


def test_mac_addresses_are_capped(db):
    row = _integration(db, "intune")
    macs = [f"02:00:00:00:{i // 256:02x}:{i % 256:02x}" for i in range(asset_service.MAX_LIST_ITEMS + 10)]
    run_sync(db, row, _Fake("intune", [DiscoveredDevice(source="intune", external_id="d1", hostname="pc1",
                                                        mac_addresses=macs)]), "t")
    db.commit()
    assert len(db.query(SourceRecord).one().asset.mac_addresses) == asset_service.MAX_LIST_ITEMS


def _self_signed(pss: bool, days_valid=(1, 30)):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "cm.example.test")])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(days=days_valid[0])).not_valid_after(now + timedelta(days=days_valid[1]))
               .add_extension(x509.SubjectAlternativeName([x509.DNSName("cm.example.test")]), critical=False))
    if pss:
        cert = builder.sign(key, hashes.SHA256(),
                            rsa_padding=padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32))
    else:
        cert = builder.sign(key, hashes.SHA256())
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def test_an_rsa_pss_self_signed_certificate_can_be_pinned():
    """Pins: the self-signed check assumed PKCS#1 v1.5 and refused RSA-PSS certificates."""
    assert tls.is_pinned_server_certificate(_self_signed(pss=True))
    assert tls.is_pinned_server_certificate(_self_signed(pss=False))


def _ca(name: str, not_before: datetime, not_after: datetime) -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(not_before).not_valid_after(not_after)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def test_an_expired_ca_beside_a_current_one_still_connects():
    """Pins: one expired CA in the stored bundle stopped every connection, even with the new CA there."""
    now = datetime.now(timezone.utc)
    old = _ca("Old CA", now - timedelta(days=400), now - timedelta(days=1))
    new = _ca("New CA", now - timedelta(days=1), now + timedelta(days=400))
    assert tls.ca_context(old + new) is not None
    with pytest.raises(ValueError):
        tls.ca_context(old)


def test_entra_paging_stops_on_a_repeated_next_link():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"value": [{"id": len(calls)}],
                                         "@odata.nextLink": "https://graph.microsoft.com/v1.0/devices?page=2"})

    http = HttpClient(max_retries=0)
    http._client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ConnectorError, match="already sent"):
        list(entra.follow_next_links(http, "https://graph.microsoft.com/v1.0/devices", {}, "graph.microsoft.com"))
    assert len(calls) == 2


# ============================================================ assets and check-out
def test_an_asset_with_check_out_records_cannot_be_deleted(admin_client, db, make_asset):
    """Pins: deleting the asset cascaded away its check-out evidence (ISO/IEC 27002 5.11)."""
    alice = _user(db, "alice@example.test")
    admin = db.query(User).filter_by(email="admin@example.test").one()
    asset = make_asset(name="Laptop", lifecycle_stage="disposed")
    db.add(AssetCheckout(asset_id=asset.id, user_id=alice.id, recipient_email=alice.email, recipient_name="Alice",
                         checked_out_at=NOW - timedelta(days=2), checked_out_by=admin.email, notes="",
                         acceptance_required=False, returned_at=NOW - timedelta(days=1), returned_by=admin.email,
                         return_notes=""))
    db.commit()
    response = admin_client.post(f"/assets/{asset.id}/delete", data={"csrf_token": admin_client.csrf_token, "force": "1"})
    assert response.status_code == 200 and "check-out records" in response.text
    db.expire_all()
    assert db.query(AssetCheckout).filter_by(asset_id=asset.id).count() == 1


def test_the_database_refuses_to_cascade_check_outs(db, make_asset):
    alice = _user(db, "alice2@example.test")
    asset = make_asset(name="Laptop")
    db.add(AssetCheckout(asset_id=asset.id, user_id=alice.id, recipient_email=alice.email, recipient_name="Alice",
                         checked_out_at=NOW, checked_out_by="x", notes="", acceptance_required=False, return_notes=""))
    db.commit()
    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM assets WHERE id = :id"), {"id": asset.id})
    db.rollback()


def test_a_checked_out_device_cannot_be_reassigned_or_retired(app, db, make_asset):
    """Pins: the asset form could move a checked-out laptop to someone else, or retire it, while
    the check-out record still said Alice held it."""
    alice, bob = _user(db, "alice@example.test"), _user(db, "bob@example.test")
    editor = _user(db, "ed@example.test", role="editor")
    asset = make_asset(name="Laptop")
    checkouts.check_out(db, asset, alice, editor, {}, now=NOW)
    db.commit()
    form = _asset_to_form(asset, db)
    form["assigned_user_id"] = str(bob.id)
    errors = asset_service.apply_asset_form(asset, form, db, app.state.settings)
    db.rollback()
    assert any("checked out to" in e for e in errors)
    form = _asset_to_form(asset, db)
    form.update(lifecycle_stage="retired")
    errors = asset_service.apply_asset_form(asset, form, db, app.state.settings)
    db.rollback()
    assert any("before retiring" in e for e in errors)
    form = _asset_to_form(asset, db)
    form["name"] = "Laptop (renamed)"
    assert asset_service.apply_asset_form(asset, form, db, app.state.settings) == []  # other edits still save
    db.rollback()


def test_acceptance_is_refused_when_the_terms_changed_meanwhile(db, make_asset):
    """Pins: the record said the person accepted the newest terms, which the page never showed them."""
    alice = _user(db, "alice@example.test")
    editor = _user(db, "ed@example.test", role="editor")
    checkouts.save_settings(db, {"terms": "Version one"}, "admin@example.test")
    db.commit()
    shown = checkouts.current_terms(db).id
    asset = make_asset(name="Laptop")
    row = checkouts.check_out(db, asset, alice, editor, {"ask_acceptance": "on"}, now=NOW)
    db.commit()
    checkouts.save_settings(db, {"terms": "Version two"}, "admin@example.test")
    db.commit()
    with pytest.raises(checkouts.CheckoutError, match="changed"):
        checkouts.accept(db, row.id, alice, "password", now=NOW, shown_terms_id=str(shown))
    db.rollback()
    accepted = checkouts.accept(db, row.id, alice, "password", now=NOW, shown_terms_id=str(checkouts.current_terms(db).id))
    assert accepted.terms_id == checkouts.current_terms(db).id


def test_my_assets_sends_the_terms_version_it_showed(client, db, make_asset):
    alice = _user(db, "alice@example.test")
    editor = _user(db, "ed@example.test", role="editor")
    checkouts.save_settings(db, {"terms": "Be careful with it"}, "admin@example.test")
    asset = make_asset(name="Laptop")
    row = checkouts.check_out(db, asset, alice, editor, {"ask_acceptance": "on"}, now=NOW)
    db.commit()
    _sign_in(client, alice)
    page = client.get("/my-assets")
    action = f"/checkouts/{row.id}/accept"
    form = one(document_fromstring(page.text).xpath("//form[@method='post'][@action=$url]", url=action),
               "device acceptance form")
    terms = one(form.xpath(".//input[@name='terms_id']"), "terms version")
    assert terms.get("type") == "hidden" and terms.get("value") == str(checkouts.current_terms(db).id)


@pytest.mark.usefixtures("modules_on")  # 3.10.0 (#520): check-outs are an optional module
def test_a_double_check_out_is_a_message_not_a_500(admin_client, db, make_asset, monkeypatch):
    alice = _user(db, "alice@example.test")
    asset = make_asset(name="Laptop")
    monkeypatch.setattr(checkouts, "open_checkout", lambda db, asset_id: None)  # as if both requests passed the check
    for _ in range(2):
        response = admin_client.post(f"/assets/{asset.id}/checkout",
                                     data={"csrf_token": admin_client.csrf_token, "user_id": str(alice.id)})
        assert response.status_code == 303
    db.expire_all()
    assert db.query(AssetCheckout).filter_by(asset_id=asset.id).count() == 1


def test_the_history_tab_is_capped(admin_client, db, make_asset, monkeypatch):
    from app.register.routes import assets as routes

    monkeypatch.setattr(routes, "MAX_HISTORY_EVENTS", 3)
    asset = make_asset(name="Laptop")
    for i in range(5):
        db.add(AuditEvent(actor="x", action="update", entity_type="asset", entity_id=asset.id, summary=f"e{i}"))
    db.commit()
    page = admin_client.get(f"/assets/{asset.id}?tab=history")
    assert page.status_code == 200 and "Showing the newest 3 of 5 changes" in page.text


def test_overview_does_not_load_the_relationship_picker(admin_client, make_asset):
    target = make_asset(name="Picker target asset")
    asset = make_asset(name="Laptop")
    assert "Picker target asset" not in admin_client.get(f"/assets/{asset.id}").text
    assert "Picker target asset" in admin_client.get(f"/assets/{asset.id}?tab=relationships").text


def test_owner_group_spaces_collapse(app, db, make_asset):
    asset = make_asset(name="Laptop")
    form = _asset_to_form(asset, db)
    form["owner_group"] = "  Service    Desk "
    assert asset_service.apply_asset_form(asset, form, db, app.state.settings) == []
    assert asset.owner_group == "Service Desk"
    db.rollback()


# ============================================================ teams, confirmations, coverage, import
def test_clear_secret_false_does_not_clear(db, app):
    errors = teams.save_directory(db, app.state.settings.encryption_key,
                                  {"tenant_id": TENANT, "client_id": "66666666-7777-8888-9999-aaaaaaaaaaaa",
                                   "client_secret": "first-secret-value"}, "admin@example.test")
    db.commit()
    assert errors == []
    teams.save_directory(db, app.state.settings.encryption_key,
                         {"tenant_id": TENANT, "client_id": "66666666-7777-8888-9999-aaaaaaaaaaaa",
                          "clear_client_secret": "false"}, "admin@example.test")
    db.commit()
    assert teams._directory_secret(db, app.state.settings.encryption_key) == "first-secret-value"


def test_a_malformed_csv_is_an_error_not_a_500(db):
    data = b'email,team\n"' + b"a" * 200_000 + b'",x\n'
    result = teams.import_csv(db, data, "admin@example.test", apply=False)
    assert result.errors and "could not be read" in result.errors[0]


def test_the_people_preview_counts_memberships(db):
    result = teams.import_csv(db, b"email,display_name,team\nann@example.test,Ann,Finance\n", "admin@example.test",
                              apply=False)
    assert result.errors == [] and result.members_added == 1


def test_confirmation_summary_keeps_people_with_the_same_name_apart(db, make_asset):
    one = User(email="sam1@example.test", display_name="Sam Smith", role="viewer", is_active=True)
    two = User(email="sam2@example.test", display_name="Sam Smith", role="viewer", is_active=True)
    db.add_all([one, two])
    db.commit()
    make_asset(name="A", owner_id=one.id)
    make_asset(name="B", owner_id=two.id)
    _rows, owners = confirmations.report(db)
    assert [o.total for o in owners if o.label == "Sam Smith"] == [1, 1]


def test_confirmation_summary_counts_only_active_members(db, make_asset):
    team = Team(name="Finance", name_key="finance", source="manual")
    gone = _user(db, "gone@example.test", active=False)
    db.add(team)
    db.flush()
    db.add(TeamMember(team_id=team.id, user_id=gone.id, source="manual"))
    db.commit()
    make_asset(name="A", owner_group="Finance")
    rows, _owners = confirmations.report(db)
    assert rows[0].team_members == 0


def test_re_importing_an_unchanged_row_writes_no_update(admin_client, db, make_asset):
    asset = make_asset(name="Laptop")
    export = admin_client.get("/export/assets.csv")
    assert export.status_code == 200
    data = export.content
    upload = admin_client.post("/import/assets", data={"csrf_token": admin_client.csrf_token},
                               files={"file": ("assets.csv", data, "text/csv")})
    token = _token_from(upload)
    applied = admin_client.post("/import/assets", data={"csrf_token": admin_client.csrf_token, "token": token, "confirm": "1"})
    assert applied.status_code == 303
    db.expire_all()
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="update").count() == 0


# ============================================================ email
@pytest.mark.parametrize("value", ["Laptop\x0bone", "Laptop\x0cone", "Laptop\u2028one", "Laptop\x85one", "a\x00b"])
def test_one_line_values_lose_every_line_break_and_control(value):
    filled = mail.fill("{{ asset }}", {"asset": value}, one_line=True)
    message = email.message.EmailMessage(policy=email.policy.SMTP)
    message["Subject"] = filled  # raised ValueError for \x0b and \x0c before the fix
    assert "\x0b" not in filled and "\u2028" not in filled and "\x00" not in filled


@pytest.mark.parametrize("host, refused", [
    ("169.254.169.254", True), ("2852039166", True), ("0xa9.0xfe.0xa9.0xfe", True), ("::ffff:169.254.169.254", True),
    ("smtp.example.org", False), ("10.1.2.3", False), ("127.0.0.1", False), ("localhost", False),
])
def test_mail_host_numeric_forms(host, refused):
    assert (mail.host_problem(host) is not None) is refused


def test_mail_port_must_be_ascii_digits(db, app):
    errors = mail.save(db, app.state.settings.encryption_key,
                       {"transport": "smtp", "from_address": "assets@example.org", "smtp_host": "smtp.example.org",
                        "smtp_port": "٥٨٧", "smtp_security": "starttls"}, "admin@example.test")
    db.rollback()
    assert any("port" in e for e in errors)


# ============================================================ migration 0015
def test_users_cannot_hold_half_an_entra_identity(db):
    db.add(User(email="half@example.test", display_name="Half", role="viewer", is_active=True,
                entra_tenant_id=TENANT, entra_object_id=None))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_migration_0015_indexes_exist(db):
    names = set(db.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")).scalars())
    assert {"ix_assets_owner_group_key", "ix_assets_assigned_user_id", "ix_assets_custodian_id",
            "ix_assets_location_id", "ix_assets_supplier_id", "ix_contracts_supplier_id"} <= names


# ---- 3.7.0 (#493, AUTH-005): a right password must not clear the count while a code step follows
def test_a_right_password_keeps_the_count_when_a_code_follows(db):
    user = _user(db, "mfa1@example.test", password="right password here")
    for _ in range(security.LOCKOUT_THRESHOLD - 1):
        security.authenticate(db, user.email, "wrong")
    db.refresh(user)
    assert user.failed_logins == security.LOCKOUT_THRESHOLD - 1
    assert security.authenticate(db, user.email, "right password here", code_follows=lambda person: True) is not None
    db.refresh(user)
    assert user.failed_logins == security.LOCKOUT_THRESHOLD - 1  # the code step clears it, not the password
    security.authenticate(db, user.email, "wrong")  # one more wrong password still locks the account
    db.refresh(user)
    assert user.locked_until is not None


def test_a_right_password_still_clears_the_count_when_no_code_follows(db):
    user = _user(db, "mfa2@example.test", password="right password here")
    security.authenticate(db, user.email, "wrong")
    assert security.authenticate(db, user.email, "right password here", code_follows=lambda person: False) is not None
    db.refresh(user)
    assert user.failed_logins == 0


def test_an_account_locked_while_the_hash_runs_stays_locked(db, monkeypatch):
    user = _user(db, "mfa3@example.test", password="right password here")
    real = security.verify_password

    def lock_then_verify(password, hashed):
        ok = real(password, hashed)
        for _ in range(security.LOCKOUT_THRESHOLD):
            security._count_failure(db, user.id, security.utcnow())  # another request locks it meanwhile
        return ok

    monkeypatch.setattr(security, "verify_password", lock_then_verify)
    assert security.authenticate(db, user.email, "right password here") is None
    db.refresh(user)
    assert user.locked_until is not None
