"""Help facts (#893): the Help takes its lists from the code's own registries and keeps to customer wording.

The categories, lifecycle stages, ready-made reports, custom role actions and scheduled jobs are read from the
registries, so a new entry fails here until the Help has words for it. Every help page and every connector page is
also checked for wording that only the people who run the service can act on, for dashes, and for old menu names.

Core's tests. Those that need ee/ are in ee/tests/test_help_facts.py.
"""

from __future__ import annotations

import pytest
from lxml.html import document_fromstring

from app import constants
from app.platform.routes.help import PAGES
from app.platform.services import help_facts
from app.platform.services.help_connectors import CONNECTOR_PAGES
from app.register.services import categories
from tests.html_query import text  # noqa: F401


# Wording a customer of the hosted service cannot act on: commands, file names, settings of the server.
SERVER_ONLY = (
    "app.cli", "python -m", "docker", "DEPLOY.md", "CONNECTORS.md", "deployment guide", "shell access", "cron",
    "systemd", "ENCRYPTION_KEY", "SESSION_HTTPS_ONLY", "ALLOW_HTTP_CONNECTORS", "openssl", "netsh", "PowerShell,",
    "New-CMAdministrativeUser", "az role", "certs/lin", "download.zip", "audit-verify", "people-import command",
    "licence-import command", "directory-import command", "sharepoint-import command", "mailboxes-import command",
    "warranty-lookup command", ".env", "compose", "Hetzner", "Azure Container", "GitHub",
)


def _pages(admin_client) -> dict[str, str]:
    pages = {f"/help/{slug}": admin_client.get(f"/help/{slug}").text for slug in PAGES}
    pages["/help"] = admin_client.get("/help").text
    for kind in CONNECTOR_PAGES:
        pages[f"/help/connectors/{kind}"] = admin_client.get(f"/help/connectors/{kind}").text
    return pages


def _main_text(page: str) -> str:
    return text(document_fromstring(page).xpath("//main[@id='main']")[0])


@pytest.mark.parametrize("hosting", ["on", "off"])
def test_every_help_page_and_connector_page_is_free_of_server_only_wording(admin_client, monkeypatch, hosting):
    monkeypatch.setenv("HOSTED_MODE", hosting)
    for path, page in _pages(admin_client).items():
        main = document_fromstring(page).xpath("//main[@id='main']")[0]
        if path == "/help":
            # Only the public issue and feature links in Support and feedback may name GitHub.
            support_links = main.xpath(".//section[@aria-labelledby='part-support']//a[starts-with(@href, 'https://github.com/Assizio/Assizio/issues/new?template=')]")
            assert len(support_links) == 2, path
            for link in support_links:
                link.drop_tree()
        body = text(main)
        for word in SERVER_ONLY:
            assert word.lower() not in body.lower(), (path, word)


def test_the_help_figures_show_the_current_menu(admin_client):
    for path, page in _pages(admin_client).items():
        for side in document_fromstring(page).find_class("mock__side"):
            labels = [text(span) for span in side.iter("span")]
            assert not {"Assets", "Contracts", "People", "Reports", "Software requests"} & set(labels), (path, labels)


def test_the_connector_texts_have_no_server_only_wording():
    for kind, page in CONNECTOR_PAGES.items():
        parts = [page["intro"], page["reads"], page["test"], *page["needs"], *page["fails"], *page.get("notes", [])]
        for part in parts:
            for word in SERVER_ONLY:
                assert word.lower() not in part.lower(), (kind, word)
            assert "\u2013" not in part and "\u2014" not in part, kind


def test_the_categories_page_lists_every_category_once_with_its_register_name(admin_client):
    assert set(help_facts.CATEGORY_ORDER) == set(constants.CATEGORIES)
    assert len(help_facts.CATEGORY_ORDER) == len(set(help_facts.CATEGORY_ORDER)) == len(constants.CATEGORIES)
    assert set(help_facts.CATEGORY_EXAMPLES) == set(constants.CATEGORIES)
    page = admin_client.get("/help/categories").text
    rows = document_fromstring(page).xpath("//main//table//tbody/tr")
    assert [text(row[0]) for row in rows] == [constants.CATEGORIES[key][0] for key in help_facts.CATEGORY_ORDER]
    assert "Service account" in [text(row[0]) for row in rows]
    summary = PAGES["categories"][1]
    assert f"The {len(constants.CATEGORIES)} built-in categories" in summary


def test_the_categories_page_follows_a_renamed_category(admin_client, db):
    categories.update(db, "hardware", "End-user devices", "HW", "", "admin@example.test")
    db.commit()
    rows = document_fromstring(admin_client.get("/help/categories").text).xpath("//main//table//tbody/tr")
    names = [text(row[0]) for row in rows]
    assert "End-user devices" in names and constants.CATEGORIES["hardware"][0] not in names


def test_the_lifecycle_page_lists_every_stage_and_explains_disposal_batches(admin_client):
    assert set(help_facts.STAGE_MEANINGS) == set(constants.LIFECYCLE_STAGES)
    page = admin_client.get("/help/lifecycle").text
    rows = document_fromstring(page).xpath("//main//section[@id='s-stages']//tbody/tr")
    assert [text(row[0]) for row in rows] == list(constants.LIFECYCLE_STAGES.values())
    assert "In transit" in page and "Pending disposal" in page
    assert "Disposal batches" in page and "Close batch and dispose" in page
    assert f"{len(constants.LIFECYCLE_STAGES)} stages" in PAGES["lifecycle"][1]


def test_the_help_index_points_to_field_guidance_under_each_field(admin_client):
    body = _main_text(admin_client.get("/help").text)
    assert "under each field" in body
    assert "hover over or tab to the" not in body


def test_the_filter_help_explains_blank_values_and_older_filters(admin_client):
    for path in ("/help/using", "/help/getting-started"):
        body = _main_text(admin_client.get(path).text)
        assert "leave out records with a blank value" in body, path
        assert "is empty" in body and "Any" in body, path
        assert "Filters made before the grouped filter keep the rules they were made with" in body, path
        assert "Share and export" in body and "Copy link to this view" in body, path


def test_the_portal_help_describes_deliveries(admin_client):
    body = _main_text(admin_client.get("/help/portal").text)
    assert "On the way to you" in body and "Confirm receipt" in body
