"""Wave 11 Slice 11.2: Organisation name, Microsoft 365 sign-in tenants, and admin-consent callback
under Settings -> Organisation & sign-in (/admin/sign-in & /admin/sso/consented), plus 404 on
retired /admin/companies routes."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from lxml.html import document_fromstring

from app.models import AccessLimit, AuditEvent, Company, CompanyTenant, CustomRole, Tag, User
from app.platform.services import companies, organisation, permissions, sso
from tests.form_checks import form_problems

TENANT_A = "11111111-1111-1111-1111-111111111111"
TENANT_B = "22222222-2222-2222-2222-222222222222"
CLIENT = "66666666-7777-8888-9999-aaaaaaaaaaaa"


def _post(client: TestClient, path: str, **data):
    return client.post(path, data={"csrf_token": client.csrf_token, **data})


def _client_for(app, db, role: str, email: str) -> TestClient:
    user = User(email=email, display_name=role.title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    c = TestClient(app, follow_redirects=False)
    c.csrf_token = c.post(f"/test/sign-in/{user.id}").json()["csrf"]
    return c


@pytest.mark.parametrize("method,path", [
    ("GET", "/admin/companies"),
    ("POST", "/admin/companies"),
    ("GET", "/admin/companies/consented"),
    ("POST", "/admin/companies/1/rename"),
    ("POST", "/admin/companies/1/tenants"),
])
def test_retired_companies_routes_return_404(admin_client, method, path):
    resp = admin_client.get(path) if method == "GET" else _post(admin_client, path, name="X")
    assert resp.status_code == 404, (method, path, resp.status_code)


def test_admin_can_rename_organisation_and_validation_refuses_blank(db, admin_client):
    resp = _post(admin_client, "/admin/sign-in/organisation", name="  Harbourside   Logistics  ")
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/sign-in"
    db.expire_all()
    org = companies.first_company(db)
    assert org.name == "Harbourside Logistics"
    assert db.query(AuditEvent).filter_by(action="update", entity_type="company", entity_id=org.id).count() == 1

    bad = _post(admin_client, "/admin/sign-in/organisation", name="   ")
    assert bad.status_code == 200 and "Enter a name for the organisation." in bad.text
    assert not form_problems(bad.text)


def test_admin_can_add_validate_and_remove_microsoft_tenants(app, db, admin_client):
    # Configure SSO client_id and redirect_base so admin-consent links render.
    assert sso.save(db, app.state.settings.encryption_key, {
        "tenant_id": TENANT_A,
        "client_id": CLIENT,
        "redirect_base": "https://assets.example.org",
        "password_sign_in": "on",
        "_checkboxes": "1",
    }, "admin@example.test") == []
    db.commit()

    # Invalid GUID is refused with status 200 and WCAG-valid field error.
    bad = _post(admin_client, "/admin/sign-in/tenants", tenant_id="contoso.onmicrosoft.com")
    assert bad.status_code == 200 and "GUID" in bad.text
    assert not form_problems(bad.text)

    # Valid uppercase GUID is normalised, saved, refreshes policy, and renders consent link with /admin/sso/consented.
    added = _post(admin_client, "/admin/sign-in/tenants", tenant_id=TENANT_B.upper())
    assert added.status_code == 303 and added.headers["location"] == "/admin/sign-in"
    db.expire_all()
    row = db.query(CompanyTenant).filter_by(tenant_id=TENANT_B).one()
    assert TENANT_B in sso.current_policy(app).tenants

    page = admin_client.get("/admin/sign-in").text
    assert TENANT_B in page
    assert "admin%2Fsso%2Fconsented" in page or "/admin/sso/consented" in page

    # Duplicate tenant is refused.
    dup = _post(admin_client, "/admin/sign-in/tenants", tenant_id=TENANT_B)
    assert dup.status_code == 200 and "already listed" in dup.text

    # Removing the tenant updates policy at once; missing id returns 404.
    removed = _post(admin_client, f"/admin/sign-in/tenants/{row.id}/delete")
    assert removed.status_code == 303
    db.expire_all()
    assert db.query(CompanyTenant).filter_by(tenant_id=TENANT_B).first() is None
    assert TENANT_B not in sso.current_policy(app).tenants
    assert _post(admin_client, "/admin/sign-in/tenants/999999/delete").status_code == 404


def test_sso_consented_callback_escapes_untrusted_values_and_enforces_admin_role(app, db, admin_client):
    ok = admin_client.get(f"/admin/sso/consented?tenant={TENANT_B}&admin_consent=True")
    assert ok.status_code == 200
    assert f"Consent given for tenant {TENANT_B}." in ok.text
    doc = document_fromstring(ok.text)
    assert doc.xpath("//*[@aria-labelledby='consent-title']//a[@href='/admin/sign-in']")

    # Non-GUID / XSS payload in tenant query param is NEVER reflected verbatim.
    xss = admin_client.get("/admin/sso/consented?tenant=<script>alert(1)</script>&admin_consent=True")
    assert xss.status_code == 200
    assert "<script>" not in xss.text and "an unknown tenant" in xss.text

    # Error description is escaped cleanly.
    denied = admin_client.get(
        f"/admin/sso/consented?tenant={TENANT_B}&error=access_denied&error_description=<b>No</b>"
    )
    assert denied.status_code == 200
    assert "<b>No</b>" not in denied.text and "&lt;b&gt;No&lt;/b&gt;" in denied.text

    empty = admin_client.get("/admin/sso/consented")
    assert empty.status_code == 200 and "no consent answer" in empty.text

    viewer = _client_for(app, db, "viewer", "viewer@org-sso.test")
    editor = _client_for(app, db, "editor", "editor@org-sso.test")
    # Full-grants custom role and tag-limited Admin must also be refused on all four routes.
    role = CustomRole(
        name="Everything",
        name_key="everything",
        permissions={
            "areas": {area: "edit" for area in permissions.AREAS},
            "actions": list(permissions.ACTIONS),
        },
    )
    db.add(role)
    tag = Tag(name="Scoped", name_key="scoped")
    db.add(tag)
    db.flush()
    custom_user = User(email="custom@org-sso.test", display_name="Custom", role="custom",
                       custom_role_id=role.id, is_active=True)
    limited_admin = User(email="limadmin@org-sso.test", display_name="Limited Admin", role="admin",
                         is_active=True)
    db.add_all([custom_user, limited_admin])
    db.flush()
    db.add(AccessLimit(user_id=limited_admin.id, tag_id=tag.id))
    row = organisation.add_tenant(db, TENANT_B, "admin@example.test")
    db.commit()

    clients = [viewer, editor]
    for u in (custom_user, limited_admin):
        c = TestClient(app, follow_redirects=False)
        c.csrf_token = c.post(f"/test/sign-in/{u.id}").json()["csrf"]
        clients.append(c)

    for client in clients:
        assert client.get("/admin/sso/consented?admin_consent=True").status_code == 403
        assert _post(client, "/admin/sign-in/organisation", name="Taken").status_code == 403
        assert _post(client, "/admin/sign-in/tenants", tenant_id=TENANT_A).status_code == 403
        assert _post(client, f"/admin/sign-in/tenants/{row.id}/delete").status_code == 403

    # Missing CSRF token is refused on all three POST routes.
    assert admin_client.post("/admin/sign-in/organisation", data={"name": "No CSRF"}).status_code == 403
    assert admin_client.post("/admin/sign-in/tenants", data={"tenant_id": TENANT_A}).status_code == 403
    assert admin_client.post(f"/admin/sign-in/tenants/{row.id}/delete").status_code == 403


def test_legacy_non_first_company_tenant_is_visible_and_removable(app, db, admin_client):
    """H4: an upgraded database with a CompanyTenant on a legacy secondary company still trusts that
    tenant for SSO, so /admin/sign-in must list it and allow Admins to remove it."""
    second = Company(name="Legacy Subsidiary", name_key="legacy subsidiary")
    db.add(second)
    db.flush()
    legacy_tenant = CompanyTenant(company_id=second.id, tenant_id=TENANT_B)
    db.add(legacy_tenant)
    db.commit()
    sso.refresh_policy(app, db)
    assert TENANT_B in sso.current_policy(app).tenants

    page = admin_client.get("/admin/sign-in").text
    assert TENANT_B in page

    legacy_id = legacy_tenant.id
    resp = _post(admin_client, f"/admin/sign-in/tenants/{legacy_id}/delete")
    assert resp.status_code == 303
    db.expire_all()
    assert db.get(CompanyTenant, legacy_id) is None
    assert TENANT_B not in sso.current_policy(app).tenants


def test_consent_url_targets_specific_tenant():
    url = organisation.consent_url(TENANT_B, CLIENT, "https://assets.example.org/admin/sso/consented")
    assert url.startswith(f"https://login.microsoftonline.com/{TENANT_B}/adminconsent?client_id={CLIENT}&")
