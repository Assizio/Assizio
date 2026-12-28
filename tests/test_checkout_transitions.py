"""Competing check-out actions in separate PostgreSQL transactions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from queue import Queue
from time import monotonic, sleep

import pytest
from sqlalchemy import text

from app.collaboration.services import checkouts
from app.models import Asset, AuditEvent, User

NOW = datetime(2026, 12, 15, 10)


@pytest.fixture
def loan(db, make_asset):
    asset = make_asset()
    admin = db.query(User).filter_by(email="admin@example.test").one()
    recipient = User(email="recipient@example.test", display_name="Recipient", role="viewer")
    editor = User(email="editor@example.test", display_name="Editor", role="editor")
    db.add_all([recipient, editor])
    db.flush()
    row = checkouts.check_out(db, asset, recipient, admin, {"ask_acceptance": "on"}, NOW)
    db.commit()
    return asset, row, admin, recipient, editor


@pytest.mark.parametrize("first, second, refusal", [
    ("return", "return", "not checked out"),
    ("return", "accept", "has been returned"),
    ("accept", "accept", "already accepted"),
])
def test_competing_action_waits_and_rechecks_the_loan(app, db, loan, first, second, refusal):
    asset, row, admin, recipient, editor = loan
    asset_id, recipient_id, editor_id = asset.id, recipient.id, editor.id
    when = NOW + timedelta(hours=1)
    if first == "return":
        checkouts.record_return(db, asset, admin, {"return_condition": "damaged", "return_notes": "Screen"}, when)
    else:
        checkouts.accept(db, row.id, recipient, "password", when)

    # Keep the first write uncommitted until PostgreSQL confirms that the second session is waiting for it.
    ready = Queue()

    def compete():
        with app.state.session_factory() as other:
            other.execute(text("SET LOCAL lock_timeout = '10s'"))
            cached = checkouts.open_checkout(other, asset_id)
            assert cached is not None
            ready.put(other.scalar(text("SELECT pg_backend_pid()")))
            later = when + timedelta(minutes=1)
            if second == "return":
                checkouts.record_return(other, other.get(Asset, asset_id), other.get(User, editor_id),
                                        {"return_condition": "good", "return_notes": "Bag"}, later)
            else:
                checkouts.accept(other, cached.id, other.get(User, recipient_id), "entra", later)
            other.commit()

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(compete)
        try:
            pid = ready.get(timeout=5)
            deadline = monotonic() + 5
            while not db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                if result.done():
                    result.result()
                    pytest.fail("The second action completed before the first committed")
                assert monotonic() < deadline, "The second action did not wait for the first"
                sleep(0.01)
        finally:
            db.commit()
        with pytest.raises(checkouts.CheckoutError, match=refusal):
            result.result(timeout=5)

    db.refresh(row)
    db.refresh(asset)
    events = db.query(AuditEvent).filter(AuditEvent.action.in_(["return", "accept"])).all()
    expected_actor = admin.email if first == "return" else recipient.email
    assert [(event.action, event.actor) for event in events] == [(first, expected_actor)]
    if first == "return":
        assert (row.returned_at, row.returned_by, row.return_condition, row.return_notes) == (
            when, admin.email, "damaged", "Screen")
        assert asset.assigned_user_id is None
        assert row.accepted_at is None and row.accepted_via is None
    else:
        assert (row.accepted_at, row.accepted_via) == (when, "password")
        assert asset.assigned_user_id == recipient_id
        assert row.returned_at is None


@pytest.mark.parametrize("concurrent", [True, False])
def test_return_preserves_reassignment_after_asset_read(app, db, loan, concurrent):
    asset, _, admin, recipient, editor = loan
    assert asset.assigned_user_id == recipient.id
    if concurrent:
        with app.state.session_factory() as other:
            other.get(Asset, asset.id).assigned_user_id = editor.id
            other.commit()
    else:
        asset.assigned_user_id = editor.id

    checkouts.record_return(db, asset, admin, {}, NOW)
    db.commit()
    db.refresh(asset)
    assert asset.assigned_user_id == editor.id
    assert "assigned_user_id" not in db.query(AuditEvent).filter_by(action="return").one().changes


def _triage(client, path, **data):
    response = client.post(path, data={"csrf_token": client.csrf_token, **data})
    assert response.status_code == 303
    return client.get("/discovered").text


@pytest.mark.parametrize("path, data", [("/discovered/{id}/retire", {}), ("/discovered/bulk", {"op": "retire"})])
def test_a_discovered_device_on_loan_is_retired_only_after_its_return(admin_client, db, loan, path, data):
    """#849 Block retirement of a device that is on loan."""
    asset, row, admin, recipient, _editor = loan
    asset.discovered, asset.source = True, "intune"
    db.commit()
    path, data = path.format(id=asset.id), {**data, "row": str(asset.id)} if data else {}
    events = db.query(AuditEvent).count()
    page = _triage(admin_client, path, **data)
    assert "on loan" in page and "ecord its return before" in page or "record the return first" in page
    db.expire_all()
    assert (asset.discovered, asset.lifecycle_stage, asset.assigned_user_id) == (True, "in_use", recipient.id)
    assert row.returned_at is None and db.query(AuditEvent).count() == events
    checkouts.record_return(db, asset, admin, {}, NOW + timedelta(hours=1))
    db.commit()
    assert f"{asset.asset_tag} retired." in _triage(admin_client, path, **data)
    db.expire_all()
    assert (asset.discovered, asset.lifecycle_stage) == (False, "retired")


def test_a_bulk_retirement_names_loans_and_stages_apart(admin_client, db, loan, make_asset):
    asset = loan[0]
    asset.discovered = True
    free = make_asset(name="Free", discovered=True)
    gone = make_asset(name="Gone", discovered=True, lifecycle_stage="disposed")
    db.commit()
    page = _triage(admin_client, "/discovered/bulk", op="retire", ids=[str(a.id) for a in (asset, free, gone)])
    assert (f"{free.asset_tag} retired. 1 on loan: record the return first. 1 could not be retired from their stage."
            in page)


def test_a_loan_cannot_start_on_a_device_retired_at_the_same_moment(app, db, make_asset):
    """The check-out waits for the retirement's lock, then reads the stage it left (#849)."""
    asset, admin = make_asset(), db.query(User).filter_by(email="admin@example.test").one()
    person = User(email="late@example.test", display_name="Late", role="viewer")
    db.add(person)
    db.commit()
    asset_id, person_id, admin_id = asset.id, person.id, admin.id
    ready = Queue()

    def lend():
        with app.state.session_factory() as other:
            other.execute(text("SET LOCAL lock_timeout = '10s'"))
            cached = other.get(Asset, asset_id)
            assert cached.lifecycle_stage == "in_use"
            ready.put(other.scalar(text("SELECT pg_backend_pid()")))
            checkouts.check_out(other, cached, other.get(User, person_id), other.get(User, admin_id), {}, NOW)

    from app.connectors.routes import integrations

    assert integrations._retire(db, admin, asset) is None
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(lend)
        pid, deadline = ready.get(timeout=10), monotonic() + 10
        while monotonic() < deadline and not db.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
            sleep(0.02)
        db.commit()
        with pytest.raises(checkouts.CheckoutError, match="cannot be checked out"):
            waiting.result(timeout=15)
