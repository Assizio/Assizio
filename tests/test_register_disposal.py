"""Register disposal, concurrent writers and late stock-take corrections (#761 to #764)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from time import monotonic, sleep

import pytest
from sqlalchemy import text

from app.models import Asset, AssetStageChange, AuditEvent, DisposalBatch, Location, User
from app.platform.services import access
from app.register.services import disposal, moves, stocktake, tags
from tests import paid_rows


@pytest.fixture
def batch(db):
    row = DisposalBatch(reference="Collection", disposal_date=date(2026, 12, 1), disposal_method="wipe_recycle")
    db.add(row)
    db.flush()
    disposal.add_evidence(db, "editor", batch=row, kind="certificate", reference="Test certificate")
    db.commit()
    return row


@pytest.fixture
def editor(db):
    person = User(email="register@example.test", display_name="Editor", role="editor", is_active=True)
    db.add(person)
    db.commit()
    return person


def test_pending_move_blocks_admission_until_receipt(db, admin_client, batch, editor, make_asset):
    recipient = User(email="recipient@example.test", display_name="Recipient", role="viewer", is_active=True)
    db.add(recipient)
    asset = make_asset()
    move = moves.move(db, asset, editor, {"to_user_id": str(recipient.id), "send_in_transit": "on"})
    db.commit()
    for path in (f"/assets/{asset.id}/disposal-batch", "/bulk/disposal-batch", "/bulk/stage"):
        response = admin_client.post(path, data={"csrf_token": admin_client.csrf_token, "batch_id": batch.id,
                                                 "ids": [str(asset.id)], "bulk_stage": "pending_disposal"})
        assert response.status_code == 303
        assert "Confirm receipt of the move" in admin_client.get(response.headers["location"]).text
        db.refresh(asset)
        assert (asset.lifecycle_stage, asset.disposal_batch_id) == ("in_transit", None)
    moves.confirm_receipt(db, move, recipient)
    assert asset.assigned_user_id == recipient.id
    assert disposal.add_assets(db, editor.email, batch, [asset]) == (1, [])
    assert disposal.close_batch(db, editor.email, batch) == 1


def test_outstanding_move_blocks_closure_even_with_evidence(db, batch, editor, make_asset):
    destination = Location(name="Store")
    db.add(destination)
    asset = make_asset()
    moves.move(db, asset, editor, {"to_location_id": str(destination.id), "send_in_transit": "on"})
    # An inconsistent record saved before the admission check.
    asset.disposal_batch_id, asset.lifecycle_stage = batch.id, "pending_disposal"
    db.commit()
    with pytest.raises(disposal.DisposalError, match="Confirm receipt"):
        disposal.close_batch(db, editor.email, batch)
    db.rollback()
    assert (batch.status, asset.lifecycle_stage) == ("open", "pending_disposal")
    assert moves.in_transit(db, asset.id) is not None


@pytest.mark.parametrize("first,second", [("add", "add"), ("close", "add"), ("add", "close")])
def test_batch_writers_wait_for_current_membership(app, db, batch, make_asset, first, second):
    count = 499 if first == second else 1
    db.add_all(Asset(asset_tag=f"OLD-{i}", name="Old", category="hardware", classification="Internal",
                     lifecycle_stage="pending_disposal", disposal_batch_id=batch.id) for i in range(count))
    a, b = make_asset(), make_asset()
    with app.state.session_factory() as other, ThreadPoolExecutor(max_workers=1) as pool:
        stale = other.get(DisposalBatch, batch.id)
        candidate = other.get(Asset, b.id)
        pid = other.scalar(text("select pg_backend_pid()"))

        def compete():
            try:
                if second == "add":
                    result = disposal.add_assets(other, "second", stale, [candidate])
                else:
                    result = disposal.close_batch(other, "second", stale)
                other.commit()
                return result
            except disposal.DisposalError as exc:
                other.rollback()
                return str(exc)

        if first == "add":
            assert disposal.add_assets(db, "first", batch, [a]) == (1, [])
        else:
            assert disposal.close_batch(db, "first", batch) == 1
        future = pool.submit(compete)
        try:
            # Observe an actual wait, without guessing how long a competing transaction takes.
            deadline = monotonic() + 5
            while not db.scalar(text("select pg_backend_pid() = any(pg_blocking_pids(:pid))"), {"pid": pid}):
                assert not future.done() and monotonic() < deadline
                sleep(0.01)
        finally:
            db.commit()
        result = future.result(timeout=10)
    db.expire_all()
    members = disposal.batch_assets(db, batch)
    if first == second:
        assert result[0] == 0 and "500" in result[1][0]
        assert len(members) == 500 and batch.status == "open"
    else:
        assert result == ("This batch is closed." if first == "close" else 2)
        assert batch.status == "closed" and len(members) == (1 if first == "close" else 2)
        assert all(asset.lifecycle_stage == "disposed" for asset in members)
    assert (b.disposal_batch_id, b.lifecycle_stage) == (None, "in_use")


@pytest.mark.parametrize("finished", [False, True])
def test_stock_take_rechecks_disposal_before_moving(db, editor, batch, make_asset, finished):
    store, office = Location(name="Store"), Location(name="Office")
    db.add_all([store, office])
    db.commit()
    old, current = [make_asset(location_id=store.id) for _ in range(2)]
    take = stocktake.start(db, editor, office.id)
    for asset in (old, current):
        stocktake.record_seen(db, editor, take, asset.asset_tag, "")
    if finished:
        stocktake.finish(db, editor, take)
    disposal.add_assets(db, editor.email, batch, [old])
    disposal.close_batch(db, editor.email, batch)
    db.commit()
    history = db.query(AssetStageChange).filter_by(asset_id=old.id)
    events = db.query(AuditEvent).filter_by(entity_type="asset", entity_id=old.id)
    before = history.count(), events.count()
    assert stocktake.move_here(db, editor, take, [old.id, current.id]) == 1
    db.commit()
    assert (old.location_id, old.lifecycle_stage, old.disposal_date) == (store.id, "disposed", batch.disposal_date)
    assert (history.count(), events.count()) == before
    assert current.location_id == office.id


def test_complete_membership_required_without_disclosing_hidden_assets(db, batch, editor, make_asset):
    visible, hidden = make_asset(), make_asset(name="Private item")
    tag = tags.create_tag(db, "Visible", editor.email)
    db.commit()
    assert tags.apply_form_tags(db, visible, tag.name) == []
    paid_rows.set_limits(db, [tag.id], editor.email, user=editor)
    db.commit()
    assert disposal.add_assets(db, "admin", batch, [visible, hidden]) == (2, [])
    db.commit()
    access.install(db, editor)
    assert disposal.batch_assets(db, batch) == [visible]
    with pytest.raises(disposal.DisposalError) as error:
        disposal.close_batch(db, editor.email, batch)
    assert str(error.value) == "Ask an administrator to review the whole batch before closing it."
    assert disposal.batch_assets(db, batch) == [visible]
    db.rollback()
    with access.unlimited(db):
        assert batch.status == "open"
        assert [a.lifecycle_stage for a in disposal.batch_assets(db, batch)] == ["pending_disposal"] * 2
        assert tags.apply_form_tags(db, hidden, tag.name) == []
        db.commit()
    assert disposal.close_batch(db, editor.email, batch) == 2
    assert visible.lifecycle_stage == hidden.lifecycle_stage == "disposed"
