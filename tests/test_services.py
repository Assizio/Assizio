"""Service layer tests: audit, bootstrap, assets and reports (fixed today = 18 Nov 2026)."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy import select

from app import constants
from app.config import Settings
from app.db import make_session_factory
from app.models import Asset, AuditEvent, Contract, User
from app.product import SESSION_COOKIE
from app.security import verify_password
from app.platform.services import audit, bootstrap
from app.register.services import assets
from app.reporting.services import reports

TODAY = date(2026, 11, 18)
DUE_HORIZON = TODAY + timedelta(days=constants.WARNING_DAYS)  # 2027-02-16
STALE_CUTOFF = datetime.combine(TODAY - timedelta(days=constants.STALE_DAYS), time.min)  # 2026-10-19 00:00


def _build(db, make_asset, make_contract):
    """Hand-built assets and contracts positioned relative to TODAY."""
    admin = db.query(User).filter_by(email="admin@example.test").one()
    a = {
        "no_owner": make_asset(name="No owner laptop"),
        "blank_group": make_asset(name="Blank group laptop", owner_group=""),
        "grouped": make_asset(name="Group owned laptop", owner_group="Platform team"),
        "owned": make_asset(name="Owned laptop", owner_id=admin.id),
        "unclass": make_asset(name="Unclassified app", category="software", classification=None),
        "blank_class": make_asset(name="Blank class app", category="software", classification=""),
        "classified_vm": make_asset(name="Classified vm", category="virtual"),
        "warr_exp": make_asset(name="Warranty expired", warranty_end=date(2026, 11, 17)),
        "warr_today": make_asset(name="Warranty ends today", warranty_end=TODAY),
        "warr_due": make_asset(name="Warranty due", warranty_end=DUE_HORIZON),
        "warr_far": make_asset(name="Warranty far", warranty_end=DUE_HORIZON + timedelta(days=1)),
        "sup_exp": make_asset(name="Support expired", support_end=date(2026, 11, 10)),
        "sup_due": make_asset(name="Support due", support_end=date(2026, 12, 31)),
        "eol_exp": make_asset(name="EOL passed", end_of_life=date(2026, 10, 1)),
        "eol_due": make_asset(name="EOL due", end_of_life=date(2027, 1, 15)),
        "rev_over": make_asset(name="Review overdue", category="software", next_review=date(2026, 9, 1)),
        "rev_due": make_asset(name="Review due", category="software", next_review=DUE_HORIZON),
        "rev_far": make_asset(name="Review far", category="software", next_review=DUE_HORIZON + timedelta(days=14)),
        "disc": make_asset(
            name="Discovered server", source="defender", discovered=True,
            last_seen=datetime(2026, 11, 17, 12, 0),
        ),
        "stale": make_asset(name="Stale device", source="intune", last_seen=datetime(2026, 10, 1)),
        "manual_old": make_asset(name="Old manual entry", last_seen=datetime(2026, 1, 1)),
        "recent_intune": make_asset(name="Recent intune", source="intune", last_seen=datetime(2026, 11, 1)),
        "retired": make_asset(
            name="Retired pc", lifecycle_stage="retired", classification=None,
            warranty_end=date(2020, 1, 1), next_review=date(2020, 1, 1),
        ),
        "disposed": make_asset(name="Disposed vm", category="virtual", lifecycle_stage="disposed"),
    }
    c = {
        "overdue": make_contract(name="Overdue licence", end_date=date(2026, 11, 1), notice_days=30),
        "due": make_contract(
            name="Support renewal", kind="support", status="in_review",
            end_date=date(2026, 12, 15), notice_days=30,
        ),
        "far": make_contract(name="Far renewal", end_date=date(2027, 3, 1)),
        "renewed": make_contract(name="Renewed sub", status="renewed", end_date=date(2026, 12, 1)),
        "cancelled": make_contract(name="Cancelled sub", status="cancelled", end_date=date(2026, 11, 20)),
        "no_end": make_contract(name="No end date"),
    }
    return a, c, admin


# ------------------------------------------------------------------- audit

def test_diff_only_differing_keys():
    assert audit.diff({"a": 1, "b": "x"}, {"a": 2, "b": "x"}) == {"a": [1, 2]}


def test_diff_identical_dicts_empty():
    assert audit.diff({"a": 1}, {"a": 1}) == {}


def test_diff_converts_dates_to_iso_strings():
    old = {"d": date(2026, 1, 1), "dt": datetime(2026, 1, 1, 10, 0), "same": date(2026, 2, 2)}
    new = {"d": date(2026, 1, 2), "dt": datetime(2026, 1, 1, 11, 30), "same": date(2026, 2, 2)}
    assert audit.diff(old, new) == {
        "d": ["2026-01-01", "2026-01-02"],
        "dt": ["2026-01-01T10:00:00", "2026-01-01T11:30:00"],
    }


def test_diff_missing_key_counts_as_none():
    assert audit.diff({}, {"name": "x"}) == {"name": [None, "x"]}


def test_record_flushes_event_for_caller_commit(db):
    changes = {"name": [None, "New name"]}
    event = audit.record(
        db, "admin@example.test", "create", "asset", 12, "Created asset", changes=changes
    )
    assert event.id is not None  # flushed: the caller is what commits
    assert db.query(AuditEvent).count() == 1
    db.commit()
    row = db.get(AuditEvent, event.id)
    assert row.actor == "admin@example.test"
    assert row.action == "create"
    assert row.entity_type == "asset"
    assert row.entity_id == 12
    assert row.summary == "Created asset"
    assert row.changes == changes


# ---------------------------------------------------------------- bootstrap

@pytest.fixture()
def fresh_session(empty_engine):
    """A session on a brand-new database with the tables and no people (not even the bootstrap admin). Built by the
    migrations, as every register is (2.47.0: they also make the first company and its default)."""
    from app import migrate

    migrate.upgrade(empty_engine)
    session = make_session_factory(empty_engine)()
    yield session
    session.close()


def _test_settings(**overrides) -> Settings:
    values = dict(
        database_url="",
        secret_key="x" * 40,
        encryption_key="k",
        bootstrap_admin_email="admin@example.test",
        bootstrap_admin_password="correct horse battery staple",
        session_https_only=False,
    )
    values.update(overrides)
    return Settings(**values)


def test_bootstrap_creates_admin_once(db, settings):
    # create_app already ran the bootstrap; a second call must not duplicate.
    users = db.query(User).all()
    assert len(users) == 1
    admin = users[0]
    assert admin.email == "admin@example.test"
    assert admin.role == "admin"
    assert admin.is_active
    assert admin.password_hash.startswith("scrypt$")
    bootstrap.ensure_bootstrap_admin(db, settings)
    assert db.query(User).count() == 1


def test_scrypt_cost_is_production_strength_outside_the_tests(monkeypatch):
    """tests/conftest.py lowers scrypt's N for speed. The app's own value stays at the OWASP minimum,
    and a hash made at either cost verifies, because each hash carries its own N."""
    from app import security
    from tests.conftest import PRODUCTION_SCRYPT_N

    assert PRODUCTION_SCRYPT_N == 2**15
    assert security.hash_password("test cost password").startswith(f"scrypt${2**10}$8$1$")
    monkeypatch.setattr(security, "_N", PRODUCTION_SCRYPT_N)
    strong = security.hash_password("test cost password")
    assert strong.startswith(f"scrypt${2**15}$8$1$")
    monkeypatch.undo()
    assert security.verify_password("test cost password", strong)
    assert not security.verify_password("wrong password", strong)


def test_bootstrap_creates_on_fresh_db(fresh_session):
    db = fresh_session
    bootstrap.ensure_bootstrap_admin(db, _test_settings())
    admin = db.query(User).one()
    assert admin.role == "admin"
    assert admin.is_active
    assert verify_password("correct horse battery staple", admin.password_hash)


def test_bootstrap_skips_when_env_empty(caplog, fresh_session):
    db = fresh_session
    with caplog.at_level(logging.WARNING):
        bootstrap.ensure_bootstrap_admin(
            db, _test_settings(bootstrap_admin_email="", bootstrap_admin_password="")
        )
    assert db.query(User).count() == 0
    assert "bootstrap admin not created" in caplog.text.lower()


def test_bootstrap_skips_when_password_too_short(fresh_session):
    db = fresh_session
    bootstrap.ensure_bootstrap_admin(db, _test_settings(bootstrap_admin_password="short"))
    assert db.query(User).count() == 0


# ----------------------------------------------------------- asset tags

def test_next_asset_tag_starts_at_one(db):
    assert assets.next_asset_tag(db, "hardware") == "HW-000001"


def test_next_asset_tag_increments(db, make_asset):
    assert make_asset(name="First").asset_tag == "HW-000001"
    assert make_asset(name="Second").asset_tag == "HW-000002"
    assert assets.next_asset_tag(db, "hardware") == "HW-000003"


def test_next_asset_tag_reserves_each_number_and_rolls_back_with_the_transaction(db):
    """Each call issues a new number even before an asset is flushed; a rollback returns it."""
    assert assets.next_asset_tag(db, "hardware") == "HW-000001"
    assert assets.next_asset_tag(db, "hardware") == "HW-000002"
    db.rollback()
    assert assets.next_asset_tag(db, "hardware") == "HW-000001"


def test_next_asset_tag_separate_sequence_per_prefix(db, make_asset):
    make_asset(name="First hw")
    assert assets.next_asset_tag(db, "software") == "SW-000001"
    assert assets.next_asset_tag(db, "hardware") == "HW-000002"


def test_next_asset_tag_follows_highest_number(db):
    db.add(Asset(asset_tag="HW-000042", name="High number", category="hardware"))
    db.commit()
    assert assets.next_asset_tag(db, "hardware") == "HW-000043"


def test_next_asset_tag_unknown_category(db):
    with pytest.raises(ValueError):
        assets.next_asset_tag(db, "spaceship")


def test_asset_snapshot_captures_editable_fields(db, make_asset):
    asset = make_asset(name="Snapshot me", serial_number="SN1", manufacturer="Acme")
    snap = assets.asset_snapshot(asset)
    assert snap["name"] == "Snapshot me"
    assert snap["serial_number"] == "SN1"
    assert snap["manufacturer"] == "Acme"
    assert snap["owner_id"] is None
    for excluded in ("id", "asset_tag", "created_at", "updated_at"):
        assert excluded not in snap
    old = assets.asset_snapshot(asset)
    asset.name = "Renamed"
    assert audit.diff(old, assets.asset_snapshot(asset)) == {"name": ["Snapshot me", "Renamed"]}


# ---------------------------------------------------------- filter clauses

# Every active asset has no owner_id unless it is "owned" or "grouped"
# (a group name alone is not an owner), and inactive assets never match.
EXPECTED_FILTERS = {
    "no_owner": (
        "no_owner", "blank_group", "warr_exp", "warr_today", "warr_due", "warr_far",
        "sup_exp", "sup_due", "eol_exp", "eol_due",
        "unclass", "blank_class", "classified_vm",
        "rev_over", "rev_due", "rev_far",
        "disc", "stale", "manual_old", "recent_intune",
    ),
    "unclassified": ("unclass", "blank_class"),
    "warranty_expired": ("warr_exp",),
    "warranty_due": ("warr_today", "warr_due"),
    "support_expired": ("sup_exp",),
    "support_due": ("sup_due",),
    "eol_passed": ("eol_exp",),
    "eol_due": ("eol_due",),
    "review_overdue": ("rev_over",),
    "review_due": ("rev_due",),
    "discovered": ("disc",),
    "stale": ("stale",),
}


@pytest.mark.parametrize("name,expected", sorted(EXPECTED_FILTERS.items()))
def test_filter_clause(db, make_asset, make_contract, name, expected):
    a, c, _ = _build(db, make_asset, make_contract)
    got = set(db.scalars(select(Asset.asset_tag).where(assets.filter_clause(name, TODAY))).all())
    want = {a[key].asset_tag for key in expected}
    assert got == want
    # retired and disposed assets never match any filter
    assert a["retired"].asset_tag not in got
    assert a["disposed"].asset_tag not in got


def test_filter_clause_unknown_name(db):
    with pytest.raises(ValueError):
        assets.filter_clause("bogus", TODAY)


# ------------------------------------------------------- dashboard metrics

def test_dashboard_metrics(db, make_asset, make_contract):
    _build(db, make_asset, make_contract)
    m = reports.dashboard_metrics(db, today=TODAY)
    assert m["total"] == 24
    assert m["active"] == 22
    assert m["no_owner"] == 20
    assert m["unclassified"] == 2
    assert m["warranty_expired"] == 1
    assert m["warranty_due"] == 2
    assert m["support_expired"] == 1
    assert m["support_due"] == 1
    assert m["eol_passed"] == 1
    assert m["eol_due"] == 1
    assert m["review_overdue"] == 1
    assert m["review_due"] == 1
    assert m["discovered_untriaged"] == 1
    assert m["stale"] == 1
    assert m["renewals_due"] == 1
    assert m["renewals_overdue"] == 1
    assert m["by_category"] == [
        ("hardware", "Hardware", 16),
        ("software", "Software", 5),
        ("virtual", "Virtual machine / container", 1),
    ]
    assert m["by_stage"] == [
        ("planned", "Planned", 0),
        ("ordered", "Ordered", 0),
        ("in_stock", "In stock", 0),
        ("in_transit", "In transit", 0),
        ("in_use", "In use", 22),
        ("in_repair", "In repair", 0),
        ("pending_disposal", "Pending disposal", 0),
        ("retired", "Retired", 1),
        ("disposed", "Disposed", 1),
        ("lost_stolen", "Lost / stolen", 0),
    ]
    assert m["by_classification"] == [("Internal", 20), ("Unclassified", 2)]


# -------------------------------------------------------- expiring / renewals

def test_expiring_assets_includes_past_and_orders_asc(db, make_asset, make_contract):
    a, c, _ = _build(db, make_asset, make_contract)
    got = reports.expiring_assets(db, "warranty_end", 90, today=TODAY)
    assert [x.asset_tag for x in got] == [
        a["warr_exp"].asset_tag,
        a["warr_today"].asset_tag,
        a["warr_due"].asset_tag,
    ]
    # zero-day window: only already-past and ending-today dates
    got_zero = reports.expiring_assets(db, "warranty_end", 0, today=TODAY)
    assert {x.asset_tag for x in got_zero} == {a["warr_exp"].asset_tag, a["warr_today"].asset_tag}
    # other date columns do not leak in
    got_review = reports.expiring_assets(db, "next_review", 90, today=TODAY)
    assert {x.asset_tag for x in got_review} == {a["rev_over"].asset_tag, a["rev_due"].asset_tag}


def test_expiring_assets_unknown_field(db):
    with pytest.raises(ValueError):
        reports.expiring_assets(db, "purchase_date", 90, today=TODAY)


def test_upcoming_renewals_ordering_and_status_filtering(db, make_asset, make_contract):
    a, c, _ = _build(db, make_asset, make_contract)
    got = reports.upcoming_renewals(db, 365, today=TODAY)
    assert [x.name for x in got] == ["Overdue licence", "Support renewal", "Far renewal"]
    got_30 = reports.upcoming_renewals(db, 30, today=TODAY)
    assert [x.name for x in got_30] == ["Overdue licence", "Support renewal"]
    got_2 = reports.upcoming_renewals(db, 2, today=TODAY)
    assert [x.name for x in got_2] == ["Overdue licence"]
    assert all(x.status in constants.OPEN_RENEWAL_STATUSES for x in got)
    assert all(x.end_date is not None for x in got)


def test_renewal_notice_date(db, make_asset, make_contract):
    a, c, _ = _build(db, make_asset, make_contract)
    assert reports.renewal_notice_date(c["due"]) == date(2026, 11, 15)
    assert reports.renewal_notice_date(c["no_end"]) is None
    no_notice = Contract(name="No notice", kind="licence", end_date=date(2026, 12, 15))
    assert reports.renewal_notice_date(no_notice) is None


# ------------------------------------------------------------- app plumbing

def test_admin_client_is_signed_in(admin_client, db):
    assert SESSION_COOKIE in admin_client.cookies
    assert admin_client.csrf_token
    assert db.query(User).filter_by(email="admin@example.test").one().is_active
