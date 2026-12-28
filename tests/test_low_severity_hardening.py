"""The low-severity findings S-L1 to S-L7 of the 4.1 security review (#1009, Task 3.10), one section each."""
from __future__ import annotations

import hashlib
import hmac
import re
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.models import ApiToken, Asset, AssetMove, AssetTag, AuditEvent, Company, User, UserInvitation, issue_token, \
    today_utc, utcnow
from app.platform.services import app_settings, demo_backend, demo_data, demo_org, invitations, support_access
from app.register.services import assets as asset_service
from app.register.services import tags, teams
from tests import paid_rows
from tests.test_support_access import _operator, _support_client, on  # noqa: F401

PASSWORD = "a long enough passphrase 9"


def _user(db, email, role="editor", **fields):
    user = User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True, **fields)
    db.add(user)
    db.commit()
    return user


def _client(app, user):
    client = TestClient(app, follow_redirects=False)
    client.csrf_token = client.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return client


def _far(db):
    company = Company(name="Elsewhere", name_key="elsewhere")
    db.add(company)
    db.commit()
    return company


# ------------------------------------------------------------------ S-L1: revoking and rotating API tokens
@pytest.fixture
def owned(app, db):
    """An Owner's token, a plain admin's token and a client for each."""
    owner = db.query(User).filter_by(email="admin@example.test").one()
    owner.is_owner = True
    db.commit()
    plain = _user(db, "plain@example.test", "admin")
    ids = {}
    for name, person in (("owner", owner), ("plain", plain)):
        row, _text = issue_token(db, f"{name} token", person, ("read",), 90)
        db.flush()
        ids[name] = row.id
    db.commit()
    return ids, {"owner": _client(app, owner), "plain": _client(app, plain)}


def _post(client, path, **fields):
    return client.post(path, data={"csrf_token": client.csrf_token, **fields})


@pytest.mark.parametrize("action", ["revoke", "rotate"])
def test_only_an_owner_ends_an_owners_token(db, owned, action):
    ids, clients = owned
    refused = _post(clients["plain"], f"/admin/tokens/{ids['owner']}/{action}")
    assert refused.status_code == 403
    db.expire_all()
    assert db.get(ApiToken, ids["owner"]).is_active and db.query(ApiToken).count() == 2
    for who, target in (("owner", "owner"), ("plain", "plain")):
        assert _post(clients[who], f"/admin/tokens/{ids[target]}/{action}").status_code == 303
        db.expire_all()
        assert not db.get(ApiToken, ids[target]).is_active


def test_the_list_offers_only_the_actions_the_reader_may_take(owned):
    ids, clients = owned
    page = clients["plain"].get("/admin/tokens").text
    for action in ("revoke", "rotate"):
        assert f"/admin/tokens/{ids['owner']}/{action}" not in page
        assert f"/admin/tokens/{ids['plain']}/{action}" in page
        assert f"/admin/tokens/{ids['owner']}/{action}" in clients["owner"].get("/admin/tokens").text


def test_rotate_redirects_and_shows_the_new_token_once(db, owned):
    ids, clients = owned
    client = clients["plain"]
    answer = _post(client, f"/admin/tokens/{ids['plain']}/rotate")
    assert (answer.status_code, answer.headers["location"], answer.text) == (303, "/admin/tokens", "")
    first = client.get("/admin/tokens").text
    assert "Token rotated. The old one is revoked." in first
    token = re.search(r"<code>([^<\s]+)</code>", first).group(1)
    row = db.query(ApiToken).filter_by(token_sha256=hashlib.sha256(token.encode()).hexdigest()).one()
    assert row.is_active and row.name == "plain token"
    again = client.get("/admin/tokens").text
    assert token not in again and "Token rotated" not in again
    assert db.query(ApiToken).filter_by(name="plain token").count() == 2  # reading the page made no other


# ------------------------------------------------------------------ S-L2: accepting an invitation
def _invited(db, email="new@example.test"):
    user, token = _user(db, email, "viewer"), "T" * 43
    db.add(UserInvitation(user_id=user.id, token_sha256=invitations.token_hash(token), created_by="test",
                          expires_at=utcnow() + timedelta(hours=1)))
    db.commit()
    return user, token


def _accept(client, token, password=PASSWORD, confirm=None):
    return client.post(f"/invite/{token}", data={"csrf_token": client.csrf_token, "password": password,
                                                 "confirm_password": confirm or password})


def test_accepting_an_invitation_ends_the_session_in_that_browser(db, admin_client):
    user, token = _invited(db)
    assert admin_client.get("/admin/users").status_code == 200
    answer = _accept(admin_client, token)
    assert (answer.status_code, answer.headers["location"]) == (303, "/login")
    assert admin_client.get("/admin/users").status_code in (302, 303, 401)
    assert "Your password is set. Sign in with it now." in admin_client.get("/login").text
    db.refresh(user)
    assert user.password_hash


def test_a_refused_invitation_keeps_the_session(db, admin_client):
    _user_row, token = _invited(db)
    assert _accept(admin_client, token, confirm="something else entirely").status_code == 200
    assert _accept(admin_client, "U" * 43).status_code == 404
    assert admin_client.get("/admin/users").status_code == 200


@pytest.mark.parametrize("method", ["get", "post"])
def test_guessing_invitations_runs_out_for_the_network(db, admin_client, method):
    user, token = _invited(db)

    def guess(value):
        return admin_client.get(f"/invite/{value}") if method == "get" else _accept(admin_client, value)

    answers = [guess(f"{i:043d}") for i in range(20)]
    assert {a.status_code for a in answers} == {404}
    refused = guess(token)
    assert refused.status_code == 429 and invitations.INVALID not in refused.text
    assert "Too many requests from your network" in refused.text and user.email not in refused.text
    assert refused.headers["cache-control"] == "no-store" and refused.headers["referrer-policy"] == "no-referrer"
    assert _accept(admin_client, token).status_code == 429  # the pages share one allowance
    db.refresh(user)
    assert user.password_hash is None


def test_opening_and_using_a_good_link_costs_nothing(db, admin_client):
    _user_row, token = _invited(db)
    assert {admin_client.get(f"/invite/{token}").status_code for _ in range(25)} == {200}
    assert _accept(admin_client, token).status_code == 303


# ------------------------------------------------------------------ S-L3: the support stamp's own key
def test_the_support_stamp_has_a_key_of_its_own(on, db):  # noqa: F811
    op, secret = _operator(db, on)
    key = on.state.settings.secret_key
    material = f"support|{op.id}|{op.password_hash}|mfa:{op.mfa_counter}".encode()
    stamp = support_access.stamp(op, key)
    raw = hmac.new(key.encode(), material, hashlib.sha256).hexdigest()[:32]
    from app.security import _credential_stamp_key

    register = hmac.new(_credential_stamp_key(key), material, hashlib.sha256).hexdigest()[:32]
    assert len(stamp) == 32 and stamp not in (raw, register)
    assert stamp == support_access.stamp(op, key) != support_access.stamp(op, key + "x")
    assert _support_client(on, db, op, secret).get("/support/reports").status_code == 200


# ------------------------------------------------------------------ S-L4: where confirming receipt leads
def _transit(db, asset, to=None):
    asset.lifecycle_stage = "in_transit"
    row = AssetMove(asset_id=asset.id, status="in_transit", moved_on=today_utc(), moved_by="test",
                    stage_before="in_use", from_user_id=asset.assigned_user_id, from_location_id=asset.location_id,
                    to_user_id=to.id if to else None, to_user_name=to.display_name if to else None)
    db.add(row)
    db.commit()
    return row


def test_another_companys_move_is_not_found_and_names_no_asset(app, db, make_asset):
    asset = make_asset(name="Abroad", company_id=_far(db).id)
    move = _transit(db, asset)
    client = _client(app, _user(db, "ed@example.test"))
    answer, missing = _post(client, f"/moves/{move.id}/receive"), _post(client, "/moves/999999/receive")
    assert (answer.status_code, missing.status_code) == (404, 404)
    assert "location" not in answer.headers and "Move not found" in answer.text
    db.expire_all()
    assert db.get(AssetMove, move.id).status == "in_transit"


def test_receipt_ignores_a_posted_destination(app, db, make_asset):
    asset = make_asset(name="Laptop")
    move = _transit(db, asset)
    client = _client(app, _user(db, "ed@example.test"))
    evil = {name: "https://evil.example/" for name in ("next", "back", "return_to", "url")}
    answer = client.post(f"/moves/{move.id}/receive?next=//evil.example", data={"csrf_token": client.csrf_token, **evil})
    assert (answer.status_code, answer.headers["location"]) == (303, f"/assets/{asset.id}")


def test_receipt_leads_only_to_a_page_the_person_can_open(app, db, make_asset, monkeypatch):
    """The receiving person may have no view of the asset list, or lose sight of the asset as it arrives."""
    from app.platform.services import permissions

    viewer = _user(db, "viewer@example.test", "viewer")
    asset = make_asset(name="Laptop")
    move = _transit(db, asset, viewer)
    real = permissions.can
    monkeypatch.setattr(permissions, "can", lambda session, user, area, *a, **k:
                        False if area == "assets" else real(session, user, area, *a, **k))
    answer = _post(_client(app, viewer), f"/moves/{move.id}/receive")
    assert (answer.status_code, answer.headers["location"]) == (303, "/my-assets")
    db.expire_all()
    assert db.get(AssetMove, move.id).status == "received"


# ------------------------------------------------------------------ S-L5: "Shares a serial number"
def _shared(client):
    page = client.get("/assets?filter=shared_serial")
    assert page.status_code == 200
    return page.text


def test_a_shared_serial_says_nothing_about_another_company(app, db, make_asset):
    probe = make_asset(name="Probe laptop", serial_number="SN-FAR")
    far = _far(db)
    make_asset(name="Abroad", serial_number="SN-FAR", company_id=far.id)
    client = _client(app, _user(db, "ed@example.test"))
    assert probe.asset_tag not in _shared(client)
    twin = make_asset(name="Twin", serial_number=" sn-far ")
    page = _shared(client)
    assert probe.asset_tag in page and twin.asset_tag in page and "Abroad" not in page


def test_a_shared_serial_says_nothing_about_an_asset_outside_the_limit(app, db, make_asset):
    probe = make_asset(name="Probe laptop", serial_number="SN-HID")
    hidden = make_asset(name="Hidden", serial_number="SN-HID")
    office = tags.create_tag(db, "Office A", "test")
    db.add(AssetTag(asset_id=probe.id, tag_id=office.id))
    limited, everyone = _user(db, "limited@example.test"), _user(db, "open@example.test")
    paid_rows.set_limits(db, [office.id], "test", user=limited)
    db.commit()
    assert probe.asset_tag not in _shared(_client(app, limited))
    assert probe.asset_tag in _shared(_client(app, everyone))
    db.add(AssetTag(asset_id=hidden.id, tag_id=office.id))
    db.commit()
    assert probe.asset_tag in _shared(_client(app, limited))


def test_the_clause_itself_pairs_assets_within_one_company(db, make_asset):
    far = _far(db)
    here = [make_asset(name="A", serial_number="S1"), make_asset(name="B", serial_number="S1")]
    make_asset(name="C", serial_number="S1", company_id=far.id)
    make_asset(name="D", serial_number="S2")
    make_asset(name="E", serial_number="S2", company_id=far.id)
    clause = asset_service.filter_clause("shared_serial", today_utc())
    assert {a.id for a in db.query(Asset).filter(clause)} == {a.id for a in here}


# ------------------------------------------------------------------ S-L6: the audit log's actor filter
@pytest.mark.parametrize("typed,found", [("%", {"100%@x.test"}), ("a_b", {"a_b@x.test"}), ("\\", {"dom\\sam"}),
                                         ("A_B", {"a_b@x.test"}), ("%_%", set()), ("acb", {"acb@x.test"}),
                                         ("0%@", {"100%@x.test"})])
def test_the_actor_filter_takes_wildcards_literally(admin_client, db, typed, found):
    actors = ("100%@x.test", "a_b@x.test", "acb@x.test", "dom\\sam")
    for number, actor in enumerate(actors):
        db.add(AuditEvent(actor=actor, action="create", entity_type="asset", entity_id=number, summary=f"by-{number}-x"))
    db.commit()
    page = admin_client.get("/audit", params={"actor": typed})
    assert page.status_code == 200
    assert {a for n, a in enumerate(actors) if f"by-{n}-x" in page.text} == found


# ------------------------------------------------------------------ S-L7: the demo tenant's stand-in for Microsoft
def _is_mock(app):
    client = app.state.entra_client_factory()
    try:
        return isinstance(client._client._transport, httpx.MockTransport)
    finally:
        client.close()


def _name_demo_tenant(app, db):
    assert teams.save_directory(db, app.state.settings.encryption_key, {
        "tenant_id": demo_org.TENANT_ID, "client_id": demo_org.CLIENT_ID, "client_secret": "x"}, "test") == []
    db.commit()


def test_typing_the_demo_tenant_id_gets_a_real_client(app, db, admin_client):
    """The tenant ID is in the published source, so naming it proves nothing: an admin's form cannot start the mock."""
    _post(admin_client, "/admin/people-import/entra", tenant_id=demo_org.TENANT_ID, client_id=demo_org.CLIENT_ID,
          client_secret="x")
    db.expire_all()
    assert teams.directory_config(db).tenant_id == demo_org.TENANT_ID
    assert not demo_backend.demo_tenant_active(db) and not _is_mock(app)


@pytest.mark.parametrize("marker,mock", [
    ({"loaded_at": "2026-12-01T00:00:00", "tenant_id": demo_org.TENANT_ID}, True), ({}, False), (True, False),
    ({"tenant_id": "11111111-2222-3333-4444-555555555555"}, False), ([demo_org.TENANT_ID], False)])
def test_only_a_register_the_demo_command_loaded_gets_the_stand_in(app, db, marker, mock):
    _name_demo_tenant(app, db)
    app_settings.set(db, demo_data.SETTING, marker, "test")
    db.commit()
    assert _is_mock(app) is mock


def test_a_demo_register_given_a_real_tenant_gets_a_real_client(app, db):
    app_settings.set(db, demo_data.SETTING, {"loaded_at": "2026-12-01T00:00:00", "tenant_id": demo_org.TENANT_ID}, "test")
    assert teams.save_directory(db, app.state.settings.encryption_key, {
        "tenant_id": "11111111-2222-3333-4444-555555555555", "client_id": demo_org.CLIENT_ID, "client_secret": "x"},
        "test") == []
    db.commit()
    assert not _is_mock(app)
