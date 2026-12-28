"""Dashboards (2.48.0, issue #93; docs/REPORTS-DASHBOARDS-SPEC.md, design calls 19 to 23).

Core's tests. Those that need ee/ are in ee/tests/test_dashboards_foundation.py.
"""

from __future__ import annotations

from app.models import AuditEvent, Dashboard, User
from app.reporting.services import dashboards


def _user(db, role="viewer"):
    user = User(email=f"{role}.{db.query(User).count()}@example.test", display_name=role.title(), role=role,
                is_active=True)
    db.add(user)
    db.commit()
    return user


def test_own_copy_then_the_default_then_the_ready_made_overview(db):
    person = _user(db)
    assert dashboards.for_user(db, person).source == "ready"
    dashboards.save_default(db, [{"kind": "figure", "ref": "total"}], "admin@example.test")
    db.commit()
    assert dashboards.for_user(db, person).tiles == [{"kind": "figure", "size": "normal", "ref": "total"}]
    dashboards.save_own(db, person, [{"kind": "figure", "ref": "stale", "size": "wide"}])
    db.commit()
    assert dashboards.for_user(db, person).source == "own"
    # Changing the default never changes a copy.
    dashboards.save_default(db, [{"kind": "attention"}], "admin@example.test")
    db.commit()
    assert dashboards.for_user(db, person).tiles[0]["ref"] == "stale"
    assert dashboards.reset_own(db, person)
    db.commit()
    assert dashboards.for_user(db, person).tiles == [{"kind": "attention", "size": "normal"}]


def test_changing_the_default_is_audited_and_there_is_only_one(db):
    dashboards.save_default(db, [{"kind": "figure", "ref": "total"}], "admin@example.test")
    dashboards.save_default(db, [{"kind": "figure", "ref": "active"}], "admin@example.test")
    db.commit()
    assert db.query(Dashboard).filter(Dashboard.owner_id.is_(None)).count() == 1
    assert db.query(AuditEvent).filter_by(entity_type="dashboard").count() == 2


def test_moving_sizing_removing_and_adding():
    tiles = [{"kind": "figure", "ref": "total", "size": "normal"}, {"kind": "attention", "size": "normal"}]
    assert dashboards.move(tiles, 1, -1)[0]["kind"] == "attention"
    assert dashboards.move(tiles, 0, -1) == tiles
    assert dashboards.resize(tiles, 0, "wide")[0]["size"] == "wide"
    assert dashboards.resize(tiles, 0, "huge")[0]["size"] == "normal"
    assert dashboards.remove(tiles, 0) == tiles[1:]
    assert dashboards.add(tiles, {"kind": "renewals"})[-1] == {"kind": "renewals", "size": "normal"}
    assert dashboards.add(tiles, {"kind": "nope"}) == tiles
