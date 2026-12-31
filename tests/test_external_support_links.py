"""External support links and retirement of the in-app support console and problem reports (Wave 10, Item 3)."""
from __future__ import annotations

import dataclasses

import pytest

from app.platform.services import support_links


@pytest.mark.parametrize("raw,expected", [
    ("https://support.example.com/tickets", "https://support.example.com/tickets"),
    ("https://support.example.com:8443/help", "https://support.example.com:8443/help"),
    ("http://support.example.com", ""),
    ("javascript:alert(1)", ""),
    ("mailto:support@example.com", ""),
    ("https://user:pass@support.example.com", ""),
    ("https://@support.example.com", ""),
    ("https://user@support.example.com", ""),
    ("https://support.example.com:abc/help", ""),
    ("https://support.example.com:99999/help", ""),
    ("https://support.example.com/path with space", ""),
    ('https://support.example.com/"quote"', ""),
    ("https://support.example.com/<tag>", ""),
    ("https://support.example.com\\path", ""),
    ("https://support.example.com\nX-Injected: 1", ""),
    ("", ""),
])
def test_clean_support_url_accepts_only_plain_https(raw, expected):
    assert support_links.clean_support_url(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("support@example.com", "support@example.com"),
    ("it.help+assizio@sub.example.co.uk", "it.help+assizio@sub.example.co.uk"),
    ("support@example.com\r\nBcc: evil@example.com", ""),
    ("support@example.com?subject=phish&body=click", ""),
    ("support@example.com#frag", ""),
    ("support@example.com%3Fsubject=x", ""),
    ("a@example.com,b@example.com", ""),
    ("a@example.com;b@example.com", ""),
    ("support..bad@example.com", ""),
    ("not-an-email", ""),
    ("<script>@example.com", ""),
    ("", ""),
])
def test_clean_support_email_rejects_invalid_and_control_chars(raw, expected):
    assert support_links.clean_support_email(raw) == expected


def test_public_github_issue_urls_point_to_public_assizio_repo():
    assert support_links.REPORT_PROBLEM_URL == "https://github.com/Assizio/Assizio/issues/new?template=bug.yml"
    assert support_links.FEATURE_REQUEST_URL == "https://github.com/Assizio/Assizio/issues/new?template=idea.yml"


def test_help_index_shows_external_support_links_and_optional_private_support(app, admin_client):
    r = admin_client.get("/help")
    assert r.status_code == 200
    assert support_links.REPORT_PROBLEM_URL in r.text
    assert support_links.FEATURE_REQUEST_URL in r.text
    assert "Contact support privately" not in r.text

    app.state.settings = dataclasses.replace(
        app.state.settings,
        support_url="https://support.example.org/portal",
        support_email="helpdesk@example.org",
    )
    r2 = admin_client.get("/help")
    assert r2.status_code == 200
    assert "https://support.example.org/portal" in r2.text
    assert "mailto:helpdesk@example.org" in r2.text


@pytest.mark.parametrize("path", [
    "/support",
    "/support/login",
    "/support/reports",
    "/support/telemetry",
    "/support/telemetry.csv",
    "/report",
    "/my-reports",
    "/feature-requests",
    "/admin/problem-reports",
])
def test_retired_support_and_problem_report_routes_return_404(admin_client, path):
    assert admin_client.get(path).status_code == 404
