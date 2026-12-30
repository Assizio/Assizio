"""Companies, connections per company and the sign-in tenant list (2.47.0, issue #80; docs/TENANTS-ROLES-SPEC.md
design calls 1 to 10): each call proved here.

Core's tests. Those that need ee/ are in ee/tests/test_companies_foundation.py.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest

from app.connectors.base import DiscoveredDevice
from app.connectors.reconcile import run_sync
from app.models import Asset, AuditEvent, Company, Integration, IntegrationRun, SourceRecord, User
from app.platform.services import companies, sso
from app.register.services import teams
from tests import paid_rows
from tests.test_reconcile import FakeConnector  # noqa: F401


TENANT_A = "11111111-1111-1111-1111-111111111111"


TENANT_B = "22222222-2222-2222-2222-222222222222"


CLIENT = "33333333-3333-3333-3333-333333333333"


def _company(db, name) -> Company:
    company = paid_rows.create_company(db, name, "test")
    db.commit()
    return company


def _connection(db, kind, company=None, name=None) -> Integration:
    row = Integration(kind=kind, enabled=True, settings={}, name=name,
                      company_id=company.id if company is not None else None)
    db.add(row)
    db.commit()
    return row


def _sync(db, row, *devices):
    result = run_sync(db, row, FakeConnector(devices), f"connector:{row.kind}")
    db.commit()
    return result


def dev(kind="intune", ext="dev-1", **kw):
    return DiscoveredDevice(source=kind, external_id=ext, **kw)


# ---------------------------------------------------------------- design calls 2 to 5: connections and matching
def test_a_second_connection_of_a_kind_gets_its_own_name(db):
    first, second = _connection(db, "intune"), _connection(db, "intune")
    assert (first.name, second.name) == ("Intune", "Intune 2")
    assert first.company_id == second.company_id == companies.first_company(db).id


def test_two_tenants_identical_ids_never_collide_and_never_meet(db):
    other = _company(db, "Acquired Ltd")
    a, b = _connection(db, "intune"), _connection(db, "intune", other, "Intune (Acquired)")
    _sync(db, a, dev(ext="dev-1", serial_number="SER-1", hostname="pc-1"))
    _sync(db, b, dev(ext="dev-1", serial_number="SER-1", hostname="pc-1"))  # same id, same serial, other company
    records = db.query(SourceRecord).order_by(SourceRecord.id).all()
    assert [(r.integration_id, r.external_id) for r in records] == [(a.id, "dev-1"), (b.id, "dev-1")]
    assets = db.query(Asset).order_by(Asset.id).all()
    assert len(assets) == 2 and [x.company_id for x in assets] == [a.company_id, other.id]
    assert records[0].asset_id != records[1].asset_id


def test_two_connections_of_one_company_still_meet_on_one_asset(db):
    intune, defender = _connection(db, "intune"), _connection(db, "defender")
    _sync(db, intune, dev("intune", "i-1", serial_number="SER-9"))
    _sync(db, defender, dev("defender", "d-1", serial_number="SER-9"))
    assert db.query(Asset).count() == 1


def test_two_connections_of_one_tool_in_one_company_meet_on_a_host_name(db):
    first, second = _connection(db, "vcenter"), _connection(db, "vcenter")
    _sync(db, first, dev("vcenter", "vm-1", hostname="srv-01", is_virtual=True))
    _sync(db, second, dev("vcenter", "vm-9", hostname="srv-01", is_virtual=True))
    assert db.query(Asset).count() == 1  # the first connection's record does not count against the second


def test_counts_stay_with_their_own_connection(db, make_asset):
    from app.models import DeviceSecurity
    from app.connectors.services import device_security
    from app.connectors.services.device_security import SecurityCounts

    other = _company(db, "Acquired Ltd")
    a, b = _connection(db, "tenable"), _connection(db, "tenable", other, "Tenable (Acquired)")
    ours, theirs = make_asset(name="ours"), make_asset(name="theirs", company_id=other.id)
    db.add(SourceRecord(source="tenable", external_id="t-1", asset_id=ours.id, integration_id=a.id))
    db.add(SourceRecord(source="tenable", external_id="t-1", asset_id=theirs.id, integration_id=b.id))
    db.commit()
    device_security.store(db, "tenable", {"t-1": SecurityCounts(critical=5, high=0, medium=0, low=0)}, {"t-1"},
                          integration_id=b.id)
    db.commit()
    assert [row.asset_id for row in db.query(DeviceSecurity).all()] == [theirs.id]
    # The other connection's sync of the same id writes its own asset and leaves the first one's counts alone, so the
    # two never land on one asset whichever order the records come back in.
    device_security.store(db, "tenable", {"t-1": SecurityCounts(critical=7, high=0, medium=0, low=0)}, {"t-1"},
                          integration_id=a.id)
    db.commit()
    assert {row.asset_id: row.critical for row in db.query(DeviceSecurity).all()} == {theirs.id: 5, ours.id: 7}


def test_a_connection_never_moves_an_asset_a_person_moved(db):
    other = _company(db, "Acquired Ltd")
    intune = _connection(db, "intune")
    _sync(db, intune, dev(serial_number="SER-2"))
    asset = db.query(Asset).one()
    companies.move_asset(db, asset, other.id, "editor@example.test")
    db.commit()
    _sync(db, intune, dev(serial_number="SER-2", os_name="Windows"))
    assert db.query(Asset).count() == 1
    db.refresh(asset)
    assert asset.company_id == other.id and asset.os_name == "Windows"
    assert db.query(AuditEvent).filter_by(entity_type="asset", entity_id=asset.id, action="update").first()


# #757: 29 February has no counterpart in most other years, so a date a year back is counted in days.
@pytest.mark.parametrize("now", [datetime(2028, 2, 29, 9), datetime(2026, 6, 15, 9)], ids=["leap day", "ordinary day"])
def test_one_connections_success_never_retires_anothers_machines(db, make_asset, now):
    from app.connectors.services import source_presence

    other = _company(db, "Acquired Ltd")
    first = _connection(db, "vcenter")
    second = _connection(db, "vcenter", other, "vCenter (Acquired)")
    second.settings = {"retire_missing": "yes"}
    old = now - timedelta(days=365)
    asset = make_asset(name="first's vm", category="virtual")
    db.add(SourceRecord(source="vcenter", external_id="vm-1", asset_id=asset.id, synced_at=old,
                        integration_id=first.id))
    db.add(IntegrationRun(integration_id=second.id, status="ok", started_at=now))
    db.commit()
    assert source_presence.retire_missing_machines(db, second, now=now) == source_presence.RetireOutcome()
    db.refresh(asset)
    assert asset.lifecycle_stage == "in_use"
    # The machine is old enough to retire: its own connection, under the same rule, does retire it.
    first.settings = {"retire_missing": "yes"}
    db.add(IntegrationRun(integration_id=first.id, status="ok", started_at=now))
    db.commit()
    assert source_presence.retire_missing_machines(db, first, now=now).retired == (asset.asset_tag,)


def test_an_asset_made_by_hand_takes_the_first_company(db, make_asset):
    assert make_asset(name="by hand").company_id == companies.first_company(db).id


# ---------------------------------------------------------------- design calls 7 and 8: sign-in
def _config(*tenants) -> sso.SsoConfig:
    return sso.SsoConfig(enabled=True, tenant_id=TENANT_A, client_id=CLIENT, require_mfa=False, auto_create=True,
                         allowed_tenants=tuple(tenants))


def _claims(tid, **over):
    base = {"tid": tid, "iss": f"https://login.microsoftonline.com/{tid}/v2.0", "oid": "44444444-4444-4444-4444-4444"
            "44444444", "aud": CLIENT, "exp": int(time.time()) + 600, "preferred_username": "pat@acquired.example",
            "name": "Pat"}
    base.update(over)
    return base


def test_one_tenant_keeps_its_own_authority_and_a_second_opens_organizations():
    assert _config().authority == f"https://login.microsoftonline.com/{TENANT_A}"
    assert _config(TENANT_B).authority == "https://login.microsoftonline.com/organizations"


@pytest.mark.parametrize("claims", [
    _claims(TENANT_B),                                                         # not listed
    _claims(TENANT_A, iss=f"https://login.microsoftonline.com/{TENANT_B}/v2.0"),  # another tenant's issuer
    _claims(TENANT_A, iss="https://sts.windows.net/" + TENANT_A + "/"),       # v1 issuer
    _claims(TENANT_A, aud="55555555-5555-5555-5555-555555555555"),            # another app
    _claims(TENANT_A, exp=int(time.time()) - 3600),                           # expired
    _claims(TENANT_A, exp=None),                                              # no expiry
])
def test_a_token_is_refused_before_any_account_is_made(db, claims):
    before = db.query(User).count()
    with pytest.raises(sso.SsoError):
        sso.resolve_sign_in(db, _config(), {k: v for k, v in claims.items() if v is not None})
    assert db.query(User).count() == before


def test_a_listed_tenants_person_joins_that_tenants_company(db):
    other = _company(db, "Acquired Ltd")
    paid_rows.add_tenant(db, other, TENANT_B, "test")
    db.commit()
    done = sso.resolve_sign_in(db, _config(TENANT_B), _claims(TENANT_B))
    assert done.created and done.user.company_id == other.id
    assert (done.user.entra_tenant_id, done.user.entra_object_id) == (TENANT_B, _claims(TENANT_B)["oid"])
    assert sso.load(db).tenants == (TENANT_B,)  # no sign-in tenant stored in this test, so only the listed one


def test_imports_read_the_people_imports_tenant_first_then_each_listed_one(db):
    from app.platform.services import app_settings

    app_settings.set(db, teams.DIRECTORY_KEY, {"tenant_id": TENANT_A, "client_id": CLIENT}, "test")
    other = _company(db, "Acquired Ltd")
    paid_rows.add_tenant(db, other, TENANT_B, "test")
    paid_rows.add_tenant(db, companies.first_company(db), TENANT_A, "test")
    db.commit()
    assert teams.import_tenants(db) == [TENANT_A, TENANT_B]


def test_the_database_refuses_a_custom_role_without_a_role(db):
    user = db.query(User).first()
    user.role = "custom"
    with pytest.raises(Exception, match="ck_sign_in_accounts_custom_role_pair"):
        db.commit()
    db.rollback()


# ---------------------------------------------------------------- design call 6: company is a filter
def test_the_asset_filter_takes_company_and_not_company(db, make_asset):
    from app.register.services import asset_filters

    other = _company(db, "Acquired Ltd")
    ours, theirs = make_asset(name="ours"), make_asset(name="theirs", company_id=other.id)
    first = companies.first_company(db)

    def names(params):
        flt = asset_filters.parse(db, params, strict=True)
        return sorted(a.name for a in asset_filters.apply(db.query(Asset), flt, db).all())

    assert names({"company": [str(other.id)]}) == ["theirs"]
    assert names({"not_company": [str(other.id)]}) == ["ours"]
    assert names({"company": [str(first.id), str(other.id)]}) == ["ours", "theirs"]
    with pytest.raises(asset_filters.FilterError):
        asset_filters.parse(db, {"company": ["acme"]}, strict=True)
    assert asset_filters.parse(db, {"company": [str(other.id)]}).query_pairs()[-1] == ("company", str(other.id))
    assert ours.id and theirs.id


def test_the_builder_offers_company_only_when_there_are_two(db, admin_client):
    page = admin_client.get("/assets?fb=list")
    assert page.status_code == 200 and 'fb=company' not in page.text
    _company(db, "Acquired Ltd")
    assert "fb=company" in admin_client.get("/assets?fb=list").text


def test_sso_refuses_cross_tenant_email_auto_link_with_multiple_tenants(db):
    """#1064 / RC-04: With two listed M365 tenants, Tenant B cannot auto-link an unlinked account or person by email."""
    from app.models import PersonDirectoryLink

    first = companies.first_company(db)
    paid_rows.add_tenant(db, first, TENANT_A, "test")
    paid_rows.add_tenant(db, first, TENANT_B, "test")
    local_editor = User(email="alice@example.org", display_name="Alice", role="editor", is_active=True,
                        company_id=first.id)
    accountless = User(email="bob@example.org", display_name="Bob", sign_in=False, is_active=True,
                       company_id=first.id)
    imported = User(email="carol@example.org", display_name="Carol", role="viewer", is_active=True,
                    company_id=first.id)
    db.add_all([local_editor, accountless, imported])
    db.flush()
    oid_carol_a = "77777777-7777-7777-7777-777777777777"
    oid_attacker_b = "88888888-8888-8888-8888-888888888888"
    db.add(PersonDirectoryLink(person_id=imported.id, tenant_id=TENANT_A, entra_object_id=oid_carol_a))
    db.commit()

    cfg = _config(TENANT_A, TENANT_B)
    # 1. Unlinked local editor cannot be hijacked by email from Tenant B
    with pytest.raises(sso.SsoError) as exc_info:
        sso.resolve_sign_in(db, cfg, {**_claims(TENANT_B), "oid": oid_attacker_b, "preferred_username": "alice@example.org"})
    assert exc_info.value.message == sso.MSG_MULTI_TENANT_LINK
    assert exc_info.value.user_id == local_editor.id
    # 2. Account-less person cannot be hijacked by email from Tenant B even with auto_create=True
    with pytest.raises(sso.SsoError) as exc_info2:
        sso.resolve_sign_in(db, cfg, {**_claims(TENANT_B), "oid": oid_attacker_b, "preferred_username": "bob@example.org"})
    assert exc_info2.value.message == sso.MSG_MULTI_TENANT_LINK
    # 3. Even on a single-tenant config, a person linked to Tenant A cannot auto-link from Tenant B
    single_b = sso.SsoConfig(enabled=True, tenant_id=TENANT_B, client_id=CLIENT, redirect_base="https://assets.example.org",
                             require_mfa=False, auto_create=True)
    with pytest.raises(sso.SsoError) as exc_info3:
        sso.resolve_sign_in(db, single_b, {**_claims(TENANT_B), "oid": oid_attacker_b, "preferred_username": "carol@example.org"})
    assert exc_info3.value.message == sso.MSG_TENANT_AFFINITY_LINK
    # 3b. Single-tenant primary tenant (unlisted in CompanyTenant) cannot auto-link a user in a second company
    other_co = _company(db, "Other Co")
    other_user = User(email="dave@example.org", display_name="Dave", role="editor", is_active=True, company_id=other_co.id)
    db.add(other_user)
    db.commit()
    unlisted_tid = "99999999-9999-9999-9999-999999999999"
    single_unlisted = sso.SsoConfig(enabled=True, tenant_id=unlisted_tid, client_id=CLIENT,
                                    redirect_base="https://assets.example.org", require_mfa=False,
                                    auto_create=True)
    with pytest.raises(sso.SsoError) as exc_info4:
        sso.resolve_sign_in(db, single_unlisted, {**_claims(unlisted_tid), "oid": oid_attacker_b, "preferred_username": "dave@example.org"})
    assert exc_info4.value.message == sso.MSG_TENANT_AFFINITY_LINK
    # 4. Single-tenant auto-link for the matching tenant still succeeds
    single_a = sso.SsoConfig(enabled=True, tenant_id=TENANT_A, client_id=CLIENT, redirect_base="https://assets.example.org",
                             require_mfa=False, auto_create=True)
    done = sso.resolve_sign_in(db, single_a, {**_claims(TENANT_A), "oid": oid_carol_a, "preferred_username": "carol@example.org"})
    assert done.linked and done.user.id == imported.id
    assert (done.user.entra_tenant_id, done.user.entra_object_id) == (TENANT_A, oid_carol_a)
