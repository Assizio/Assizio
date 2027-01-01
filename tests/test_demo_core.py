"""``demo-data load`` on Assizio Core (#1004): it finishes, seeds nothing that belongs to a paid module, and leaves the
register empty when it fails, so the installer's retry works. The paid editions are in ee/tests/test_demo_data.py."""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import create_engine, func, select, table, text

from app import cli, migrate
from app.db import Base
from app.main import create_app
from app.models import (
    Asset,
    AssetLink,
    AuditEvent,
    BusinessApplication,
    Contract,
    CustomField,
    Integration,
    LicenceHolder,
    Location,
    SavedFilter,
    SoftwareDecision,
    SoftwareObservation,
    StockTake,
    StockTakeResult,
    Suggestion,
    Supplier,
    User,
)
from app.platform import extensions
from app.platform.services import audit_chain, demo_data, demo_org, entitlements, lock_ids, modules

# Every table only a paid module fills: its pages, imports and jobs are in ee/ (their extension.py files).
INTELLIGENCE_TABLES = (
    "business_services", "entity_links", "observed_connections", "relationship_feeds", "relationship_runs",
    "relationship_facts", "relationship_resets", "relationship_identities", "tags", "tag_rules", "asset_tags",
    "access_limits", "custom_roles", "service_accounts", "coverage_policies",
    "coverage_policy_versions", "coverage_policy_exceptions", "coverage_policy_notifications",
    "coverage_policy_alerted_assets", "field_source_priorities", "asset_reliability_cache", "alert_lists", "alert_list_people",
    "alert_sends", "asset_daily_facts", "licence_daily_facts", "reports", "device_security", "device_security_history",
    "device_software_posture", "device_software_posture_history", "collectors", "freshservice_references",
)
IDENTITY_TABLES = (
    "directory_accounts", "person_directory_links", "directory_role_assignments", "directory_apps",
    "directory_app_assignments", "directory_app_permissions", "sharepoint_sites", "sharepoint_site_members", "mailboxes",
    "exchange_worker_jobs",
)


def filled(db, tables) -> dict[str, int]:
    """The tables among ``tables`` that hold rows, with how many (skipping EE tables absent in Core-only exports)."""
    counts = {
        name: db.scalar(select(func.count()).select_from(Base.metadata.tables.get(name, table(name))))
        for name in tables
        if name in Base.metadata.tables or name in migrate.RETIRED_TABLES_PENDING_DROP
    }
    return {name: count for name, count in counts.items() if count}


def everything(db) -> dict[str, int]:
    return filled(db, set(Base.metadata.tables) | migrate.RETIRED_TABLES_PENDING_DROP)


@pytest.fixture(params=["without ee", "without a licence", "expired licence"])
def core_app(request, settings):
    """Core as the public repository ships it, and the commercial image before a licence is added or after it ran out."""
    paid = frozenset({entitlements.INTELLIGENCE, entitlements.IDENTITY})
    expired = entitlements.EntitlementState(edition="commercial", read_only_modules=paid, source="test",
                                            expires_at=date(2025, 1, 1), status="expired")
    if request.param == "without ee":
        extensions.reset_for_tests(allow_ee=False)
    try:
        app = create_app(replace(settings, licence_key=""),
                         entitlements=expired if request.param == "expired licence" else None)
        assert entitlements.current(app).modules == frozenset()
        yield app
        app.state.engine.dispose()
    finally:
        if request.param == "without ee":
            extensions.reset_for_tests(allow_ee=True)


def test_the_demo_loads_on_core_without_a_single_paid_row(core_app, capsys):
    assert cli.main(["demo-data", "load"], app=core_app) == 0, capsys.readouterr().out
    assert capsys.readouterr().out.startswith("demo-data: loaded ")
    with core_app.state.session_factory() as db:
        assert filled(db, INTELLIGENCE_TABLES + IDENTITY_TABLES) == {}
        assert [i.kind for i in db.query(Integration)] == ["intune"]
        assert {c.source_system for c in db.query(Contract)} == {"manual"}
        assert not modules.states(db)["business_services"].enabled
        # The free register is still full.
        assert db.query(User).filter(User.email.like(f"%@{demo_org.DOMAIN}")).count() == 60
        assert db.query(Asset).count() >= 200 and db.query(Asset).filter(Asset.discovered.is_(True)).count() == 0
        assert db.query(Location).count() == 8 and db.query(Supplier).count() == 20
        assert db.query(Contract).count() == 24 and db.query(BusinessApplication).count() == 12
        assert db.query(CustomField).count() == 3 and db.query(SavedFilter).count() >= 5
        assert db.query(AssetLink).count() > 0 and db.query(LicenceHolder).count() > 60
        take = db.query(StockTake).one()
        missing = db.query(StockTakeResult).filter_by(stock_take_id=take.id, outcome="missing").all()
        marked = db.query(Asset).filter(Asset.missing_since.is_not(None)).all()
        assert len(missing) == 2 and {a.id for a in marked} == {r.asset_id for r in missing}
        assert all(a.company_id == take.company_id and a.missing_stock_take_id == take.id
                   and a.missing_since == take.finished_at.date() for a in marked)
        assert db.query(Suggestion).count() > 0
        # Software: what Intune's discovered apps show, and decisions on those products alone.
        titles = {t for (t,) in db.query(SoftwareObservation.title).distinct()}
        assert "Python 3.12" in titles and "Microsoft SQL Server 2016" not in titles  # the second is on a server
        decisions = db.query(SoftwareDecision).all()
        assert len(decisions) >= 8 and any(d.needs_review for d in decisions)
        report = audit_chain.verify(db, seal_first=False)
        assert report.sealed > 0 and report.pending == 0 and report.problems == []

    # Asking again, as an interrupted installer does, changes nothing and is not an error.
    with core_app.state.session_factory() as db:
        before = everything(db)
    assert cli.main(["demo-data", "load"], app=core_app) == 0
    assert "already loaded" in capsys.readouterr().out
    with core_app.state.session_factory() as db:
        assert everything(db) == before


def test_a_failure_leaves_the_register_as_it_was_and_a_retry_loads_it(app, monkeypatch, capsys):
    with app.state.session_factory() as db:
        before = everything(db)
        audited = db.query(AuditEvent).count()

    # The last stage: by then every other stage has saved its work.
    with monkeypatch.context() as patched:
        patched.setattr(demo_data._Loader, "finish", lambda self: (_ for _ in ()).throw(RuntimeError("stopped here")))
        with pytest.raises(RuntimeError, match="stopped here"):
            demo_data.load(app)
    with app.state.session_factory() as db:
        assert everything(db) == before and db.query(AuditEvent).count() == audited

    assert cli.main(["demo-data", "load"], app=app) == 0, capsys.readouterr().out
    with app.state.session_factory() as db:
        assert db.query(Asset).count() >= 200


def test_a_second_load_does_not_start_while_one_is_running(app, settings, capsys):
    """Stopping the installer does not stop the load inside the container, so a quick retry can meet it."""
    engine = create_engine(app.state.engine.url)
    try:
        with engine.begin() as other:
            other.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": lock_ids.DEMO_LOAD_LOCK_ID})
            assert cli.main(["demo-data", "load"], app=app) == 1
        assert "still running" in capsys.readouterr().out
    finally:
        engine.dispose()
    with app.state.session_factory() as db:
        assert db.query(Asset).count() == 0
