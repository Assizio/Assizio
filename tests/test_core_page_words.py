"""What the pages of a register without a commercial module, or on its own server, leave out (#1006).

test_core_link_crawl.py follows the links; these hold the rules in the services that choose what a page offers.
"""
from __future__ import annotations

from datetime import date

import pytest

from app.collaboration.services import inbox_view, notifications
from app.models import Asset, Suggestion, User
from app.platform.services import entitlements, help_connectors, help_facts, job_schedule
from app.reporting.services import dashboards

INTELLIGENCE, IDENTITY = entitlements.INTELLIGENCE, entitlements.IDENTITY


def _state(*modules: str) -> entitlements.EntitlementState:
    return entitlements.EntitlementState(edition="commercial" if modules else "core", modules=frozenset(modules))


def test_help_lists_only_the_connectors_the_register_has():
    core = set(help_connectors.available_pages(_state()))
    assert {"people-import", "licences", "intune"} <= core
    assert core.isdisjoint({"directory", "sharepoint", "mailboxes", "vcenter", "azure", "tenable", "defender", "snow", "configmgr"})
    assert {"directory", "sharepoint", "mailboxes"} <= set(help_connectors.available_pages(_state(IDENTITY)))
    assert set(help_connectors.available_pages(_state(INTELLIGENCE, IDENTITY))) == set(help_connectors.CONNECTOR_PAGES)


def test_only_a_register_we_host_is_sent_to_our_support_team():
    pages = help_connectors.CONNECTOR_PAGES
    assert any("our support team" in str(page) for page in pages.values())
    for page in pages.values():
        assert help_connectors.worded(page, True) == page
        own = help_connectors.worded(page, False)
        assert "our support team" not in str(own) and own.keys() == page.keys()


def test_help_lists_only_the_jobs_that_run():
    def names(state):
        with entitlements.bind(state):
            return {row["name"] for rows in help_facts.schedule_groups().values() for row in rows}

    core, everything = names(_state()), names(_state(INTELLIGENCE, IDENTITY))
    commercial = {s.name for s in job_schedule.all_schedules()
                  if not entitlements.command_allowed(_state(), s.argv, write=False)}
    assert core and core.isdisjoint(commercial)
    assert everything - core == everything & commercial


@pytest.mark.parametrize("address, allowed", [
    ("/explore/asset/1", False), ("/people/7/access", False), ("/directory?q=a#top", False),
    ("/people/7", True), ("/assets/1", True), ("/explorers", True), ("/", True),
])
def test_a_stored_address_is_followed_only_when_core_serves_it(address, allowed):
    with entitlements.bind(_state()):
        assert entitlements.active_path_allowed(address) is allowed
    with entitlements.bind(_state(INTELLIGENCE, IDENTITY)):
        assert entitlements.active_path_allowed(address) is True


def test_a_stored_suggestion_offers_the_explorer_only_where_it_opens(db):
    """Evidence saved while Intelligence was licensed keeps its address; the card leaves the link out afterwards."""
    admin = User(email="inbox@example.test", display_name="Inbox", role="admin")
    asset = Asset(asset_tag="FIN-01", name="FIN-01", category="Laptop")
    db.add_all([admin, asset])
    db.flush()
    row = Suggestion(company_id=asset.company_id, tier="deterministic", rule_key="compound_pii_risk", severity="critical",
                     fingerprint=f"compound_pii_risk:asset:{asset.id}", entity_type="asset", entity_id=asset.id,
                     title="A stored case", rationale="Saved earlier.", status="pending",
                     evidence_json={"internal_url": f"/assets/{asset.id}", "entity_label": asset.name,
                                    "explore_page_url": f"/explore/asset/{asset.id}"})
    db.add(row)
    db.commit()

    def card(state):
        with entitlements.bind(state):
            return inbox_view.cards_for(db, admin, date.today(), [row])["cards"][0]

    assert card(_state())["explore_url"] is None and card(_state())["internal_url"] == f"/assets/{asset.id}"
    assert card(_state(INTELLIGENCE))["explore_url"] == f"/explore/asset/{asset.id}"


@pytest.mark.parametrize("kind", ["report", "trend"])
def test_home_never_shows_a_tile_whose_report_does_not_open(monkeypatch, kind):
    """A tile saved while Intelligence was licensed: the installed package would still draw it."""
    from types import SimpleNamespace

    from app.platform import extensions
    monkeypatch.setattr(extensions, "load", lambda: SimpleNamespace(capability=lambda name: lambda *args: True))
    viewer = SimpleNamespace(types={"assets"}, user=None)
    with entitlements.bind(_state()):
        assert dashboards.tile_access(None, viewer, {"kind": kind, "ref": 1}) is False
    with entitlements.bind(_state(INTELLIGENCE)):
        assert dashboards.tile_access(None, viewer, {"kind": kind, "ref": 1}) is True


def test_core_offers_no_tile_channel_or_email_that_only_the_alerts_and_reports_use(db):
    from app.platform.routes import mail_admin
    from app.platform.services.entitlements import IDENTITY

    with entitlements.bind(_state()):
        assert not {"trend", "report"} & {tile["kind"] for key in dashboards.READY for tile in dashboards.ready_tiles(db, key)}
        assert not notifications.ALERT_KINDS & set(notifications.offered_kinds())
        assert not notifications.IDENTITY_KINDS & set(notifications.offered_kinds())
        assert not any(mail_admin._offered(key) for key in mail_admin.ALERT_EMAILS)
        assert mail_admin._offered("invitation")
    with entitlements.bind(_state(INTELLIGENCE)):
        assert not notifications.IDENTITY_KINDS & set(notifications.offered_kinds())
        assert all(mail_admin._offered(key) for key in mail_admin.ALERT_EMAILS)
    with entitlements.bind(_state(INTELLIGENCE, IDENTITY)):
        assert notifications.offered_kinds() == list(notifications.KINDS)


def test_saving_the_channels_core_offers_keeps_the_ones_it_does_not(db):
    whole = {kind: "off" for kind in notifications.KINDS}
    assert notifications.save_defaults(db, whole, "admin@example.test") == []
    assert notifications.save_defaults(db, {"mention": "app"}, "admin@example.test") == []
    assert notifications.defaults(db) == whole | {"mention": "app"}


def test_help_describes_tags_as_each_edition_has_them(admin_client):
    page = admin_client.get("/help/ownership").text
    limits = entitlements.current(admin_client.app).can_read(INTELLIGENCE)
    assert ("Tags and limited access" in page) is limits
    assert ('<a href="/admin/tags">Tags</a>' in page) is not limits
    assert ("or by a rule" in admin_client.get("/help/using").text) is limits
    assert ("Access limited by tag" in admin_client.get("/assets/new").text) is limits
