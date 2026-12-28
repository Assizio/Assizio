"""Source freshness on visible records. Only synthetic connections and observations."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from lxml.html import document_fromstring

from app.connectors.services import freshness
from app.connectors.services.software_catalogue import Scope
from app.models import AssetTag, IntegrationRun, SourceRecord, User
from app.platform.services import access
from app.register.services import tags
from app.templating import fmt_datetime
from tests import paid_rows
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.html_query import one, text  # noqa: F401
from tests.test_dashboard_pages import _custom_user, _signed_in, _user  # noqa: F401
from tests.test_record_pages import _raw_element  # noqa: F401


NOW = datetime(2026, 11, 30, 15, 30)


WEEK = timedelta(days=7)


def _run(db, connection, when, status, note=None):
    db.add(IntegrationRun(integration_id=connection.id, started_at=when - timedelta(minutes=4),
                          finished_at=when if status != "running" else None, status=status, error=note))
    db.flush()


def _record(db, connection, asset, listed, activity=None, external="device"):
    db.add(SourceRecord(integration_id=connection.id, asset_id=asset.id if asset else None,
                        source=connection.kind, external_id=external, synced_at=listed, last_seen=activity))
    db.flush()


def test_attempt_cannot_replace_success_or_activity(db, make_asset):
    asset = make_asset()
    viewer = _user(db)
    source = _connection(db)
    source.settings = {"seen_within_days": "7"}
    db.flush()
    assert freshness.for_user(db, viewer)[0].state == "never"
    _run(db, source, NOW - WEEK, "ok", "A device reappeared.")
    _record(db, source, asset, NOW - WEEK, NOW - 10 * WEEK)
    row, = freshness.for_user(db, viewer, now=NOW)
    assert row.state == "current" and row.period_days == 7 and row.cutoff == NOW - WEEK
    assert freshness.for_user(db, viewer, now=NOW + timedelta(microseconds=1))[0].state == "delayed"
    _run(db, source, NOW, "error", "Private diagnostic")
    row, = freshness.for_user(db, viewer, asset_id=asset.id, now=NOW)
    assert row.label == "Failed" and row.attempted_at == NOW - timedelta(minutes=4)
    assert row.success_at == row.listed_at == NOW - WEEK and row.activity_at == NOW - 10 * WEEK
    assert "Private diagnostic" not in repr(row)
    _run(db, source, NOW + WEEK, "running")
    row, = freshness.for_user(db, viewer, now=NOW + WEEK)
    assert row.label == "Running" and row.success_at == NOW - WEEK


def test_incomplete_feed_and_committed_partial_results(db):
    viewer = _user(db)
    source = _connection(db, "defender")
    _run(db, source, NOW - WEEK, "ok")
    _run(db, source, NOW, "error", "Software inventory incomplete. Previous observations retained.")
    row, = freshness.for_user(db, viewer, now=NOW)
    assert row.label == "Partial" and row.success_at == NOW - WEEK
    _run(db, source, NOW + WEEK, "ok", "Endpoint software posture not updated: internal error.")
    row, = freshness.for_user(db, viewer, now=NOW + WEEK)
    assert row.state == "partial" and row.success_at == NOW + WEEK


def test_partial_run_keeps_the_last_completed_import(db, make_asset):
    source = _connection(db, "snow")
    viewer = _user(db)
    _run(db, source, NOW - WEEK, "ok")
    _record(db, source, make_asset(), NOW - WEEK)
    _run(db, source, NOW, "partial")
    source.last_status = "partial"
    source.last_run_at = NOW
    db.commit()
    summary, = freshness.for_user(db, viewer, now=NOW)
    assert summary.state == "partial"
    assert summary.attempted_at == NOW - timedelta(minutes=4)
    assert summary.success_at == summary.listed_at == NOW - WEEK
    assert summary.activity_at is None


@pytest.mark.parametrize("identity", ["person", "service"])
def test_scope_precedes_maxima_and_excludes_unmatched_and_wrong_company(db, make_asset, identity):
    source = _connection(db)
    hidden = _connection(db)
    other = _company(db, "Second company")
    foreign = _connection(db, company=other)
    tag = tags.create_tag(db, "Visible", "test")
    laptop = make_asset()
    second = make_asset()
    moved = make_asset(company_id=other.id)
    db.add_all([AssetTag(asset_id=a.id, tag_id=tag.id) for a in (laptop, moved)])
    _record(db, source, laptop, NOW - WEEK)
    _record(db, source, second, NOW, NOW, "second")
    _record(db, hidden, second, NOW, NOW)
    _record(db, source, moved, NOW, NOW, "moved")
    _record(db, foreign, laptop, NOW, NOW)
    _record(db, source, None, NOW, NOW, "unmatched")
    scope = Scope(source.company_id, read=True, tags=frozenset({tag.id}), identity=identity)
    row, = freshness.for_scope(db, scope, now=NOW)
    assert row.integration_id == source.id and row.listed_at == NOW - WEEK
    assert row.activity_at is None and row.state == "unknown"
    assert not freshness.for_scope(db, scope, asset_id=second.id)
    assert not freshness.for_scope(db, scope, kinds=[])
    for invalid in (replace(scope, tags=frozenset()), replace(scope, read=False), replace(scope, unrestricted=True),
                    replace(scope, identity="unsupported"), replace(scope, reconcile=True)):
        assert not freshness.for_scope(db, invalid)
    db.info[access.INFO_KEY] = frozenset()
    assert not freshness.for_scope(db, replace(scope, tags=frozenset(), unrestricted=True))


def _freshness_panel(page):
    doc = document_fromstring(page)
    heading = one(doc.xpath("//*[@id='source-freshness']"), "source freshness heading")
    assert heading.tag == "h2" and text(heading) == "Source freshness"
    panel = one(heading.xpath("ancestor::section[1]"), "source freshness section")
    assert panel.get("aria-labelledby") == heading.get("id")
    return _raw_element(page, panel)


def test_home_and_record_share_dates_without_disclosing_another_source(admin_client, db, make_asset):
    source = _connection(db, "intune", name="Office <north>")
    elsewhere = _connection(db, "intune", company=_company(db, "Second"), name="Hidden connection")
    laptop = make_asset()
    _record(db, source, laptop, NOW - 2 * WEEK)
    _record(db, elsewhere, laptop, NOW, NOW, "foreign-identifier")
    _run(db, source, NOW - WEEK, "ok")
    _run(db, source, NOW, "error", "Private diagnostic")
    db.commit()
    for path in ("/", f"/assets/{laptop.id}", f"/assets/{laptop.id}?tab=discovery"):
        response = admin_client.get(path)
        assert response.status_code == 200
        page = response.text
        panel = _freshness_panel(page)
        assert "Office &lt;north&gt;" in panel and "Failed" in panel and "Unknown" in panel
        for when in (NOW - 2 * WEEK, NOW - WEEK, NOW - timedelta(minutes=4)):
            assert fmt_datetime(when) in panel
        for excluded in ("Private diagnostic", "Hidden connection", "foreign-identifier"):
            assert excluded not in page


def test_home_does_not_advertise_hidden_connections_or_devices(app, db, make_asset):
    visible = _connection(db, name="Local inventory")
    hidden = _connection(db, name="Other inventory")
    viewer = _user(db)
    tag = tags.create_tag(db, "Visible", "test")
    paid_rows.set_limits(db, [tag.id], "test", user=viewer)
    laptop, server = make_asset(), make_asset()
    db.add(AssetTag(asset_id=laptop.id, tag_id=tag.id))
    _record(db, visible, laptop, NOW - WEEK, NOW - WEEK)
    _record(db, visible, server, NOW, NOW, "hidden")
    _record(db, hidden, server, NOW, NOW)
    db.commit()
    page = _signed_in(app, viewer).get("/").text
    assert "Local inventory" in page and "1 connector on" in page and "Other inventory" not in page
    assert fmt_datetime(NOW - WEEK) in page and fmt_datetime(NOW) not in page
    no_assets = _custom_user(db, "Contracts view", {"contracts": "view"})
    page = _signed_in(app, no_assets).get("/").text
    assert "Source freshness" not in page and "connectors on" not in page
    assert not freshness.for_user(db, _user(db, "staff"))
    assert not freshness.for_user(db, User(role="viewer", is_active=False))


def test_catalogue_reader_requires_an_explicit_valid_grant(db, make_asset):
    source = _connection(db)
    _record(db, source, make_asset(), NOW)
    reader = Scope(source.company_id, read=True, unrestricted=True, identity="service")
    assert freshness.for_scope(db, reader) == []
    assert len(freshness.for_scope(db, replace(reader, identity="person"))) == 1
    for invalid in (None, replace(reader, company=True), replace(reader, review="false"),
                    replace(reader, review=True), replace(reader, reconcile=True)):
        assert freshness.for_scope(db, invalid) == []
