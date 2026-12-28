"""Platform settings and account forms, rendered with the shared error summary.

Core's tests. Those that need ee/ are in ee/tests/test_platform_admin_forms.py.
"""

import pytest
from lxml.html import document_fromstring

from tests.form_checks import form_problems  # noqa: F401
from tests.html_query import one  # noqa: F401


def _summary(response):
    assert response.status_code == 200
    doc = document_fromstring(response.text)
    summary = one(doc.xpath("//*[@id='form-errors']"), "error summary")
    assert summary.get("role") == "alert" and summary.get("tabindex") == "-1"
    assert summary in doc.xpath("//*[@role='alert']")
    return summary


@pytest.mark.parametrize("path,invalid,targets,valid", [
    ("/admin/branding", {"primary": "invalid", "organisation_name": "x" * 101},
     {"primary", "organisation_name"}, {"primary": "#6a48b9"}),
    ("/admin/email/register-address", {"register_address": "invalid"},
     {"register_address"}, {"register_address": "https://register.example.org"}),
    ("/admin/email", {"transport": "smtp", "smtp_port": "0", "from_address": "invalid",
                      "graph_client_id": "wrong"}, {"smtp_port", "from_address", "graph_client_id"},
     {"transport": "off"}),
    ("/admin/sign-in", {"tenant_id": "invalid", "redirect_base": "invalid"},
     {"tenant_id", "redirect_base"}, {"password_sign_in": "on"}),
    ("/admin/sign-in/local-mfa", {"local_mfa": "unknown"}, {"local_mfa"}, {"local_mfa": "off"}),
    ("/admin/email/templates/test", {"subject": "", "body": "Test"}, {"subject"},
     {"subject": "Test message", "body": "Test message"}),
])
def test_settings_errors_link_to_fields_and_success_is_quiet(admin_client, path, invalid, targets, valid):
    def post(values):
        return admin_client.post(path, data={"csrf_token": admin_client.csrf_token, **values})

    failed = post(invalid)
    summary = _summary(failed)
    assert not form_problems(failed.text)
    assert set(summary.xpath(".//a/@href")) == {"#" + name for name in targets}
    if path == "/admin/email":
        assert not document_fromstring(failed.text).xpath("//*[@id='graph_client_id']/ancestor::*[@data-method]")
    if path.endswith("/templates/test"):
        doc = document_fromstring(failed.text)
        row = one(doc.xpath("//form[@action=$path]/p[contains(@class, 'form-actions')]", path=path), "save row")
        assert "sticky" not in row.classes and row.xpath("./button[@type='submit']")
        assert row.xpath("./a[@href='/admin/email/templates'][normalize-space()='Cancel']")
    saved = post(valid)
    assert saved.status_code == 303
    page = admin_client.get(saved.headers["location"])
    assert page.status_code == 200 and 'id="form-errors"' not in page.text
