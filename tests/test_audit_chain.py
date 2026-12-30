"""The audit log is append-only in the database and sealed into a hash chain (#541, 3.13.0; docs/AUDIT-INTEGRITY-SPEC.md).

Covers the trigger (migration 0067): every UPDATE, DELETE and TRUNCATE is refused except sealing an unsealed row and a
person's erasure; the sealer; the verification; person erasure keeping its place in the chain; and the two commands.
"""
from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError

from app import cli
from app.models import AuditEvent, User
from app.platform.services import audit, audit_chain
from app.register.services import person_erasure


# ------------------------------------------------------------------ helpers
# Include every audit reference so PostgreSQL can reach the append-only check.
_TRUNCATE_AUDIT = (
    "TRUNCATE audit_events, portfolio_revisions, publisher_links, software_application_links, "
    "saas_services, software_evidence_links, software_activity"
)


def _log(db, n: int, prefix: str = "e") -> list[int]:
    """n audit rows, committed; their ids."""
    events = [audit.record(db, f"{prefix}{i}@example.test", "update", "asset", i, f"Changed asset {i}", {"name": ["a", str(i)]})
              for i in range(n)]
    db.commit()
    return [e.id for e in events]


def _refused(db, sql: str, **params) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(sql), params)
    db.rollback()


def _tamper(db, sql: str | list[str], **params) -> None:
    """What someone who may switch the trigger off does: run ``sql`` with the guard disabled, then put it back."""
    db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only"))
    for statement in ([sql] if isinstance(sql, str) else sql):
        db.execute(text(statement), params)
    db.execute(text("ALTER TABLE audit_events ENABLE TRIGGER audit_events_append_only"))
    db.commit()


def _verify(db, **kwargs) -> audit_chain.Report:
    db.expire_all()
    return audit_chain.verify(db, **kwargs)


def _rows(db):
    return db.execute(text("SELECT id, seal_seq, prev_hash, row_hash, erased_at FROM audit_events ORDER BY seal_seq, id")).all()


# ------------------------------------------------------------------ the trigger
def test_an_update_of_an_audit_row_is_refused(db):
    ids = _log(db, 2)
    _refused(db, "UPDATE audit_events SET summary = 'x' WHERE id = :i", i=ids[0])
    _refused(db, "UPDATE audit_events SET actor = 'x' WHERE id = :i", i=ids[0])
    _refused(db, "UPDATE audit_events SET at = now() WHERE id = :i", i=ids[0])
    _refused(db, "UPDATE audit_events SET changes = '{}' WHERE id = :i", i=ids[0])
    assert db.query(AuditEvent).filter_by(id=ids[0]).one().summary == "Changed asset 0"


def test_an_update_through_the_orm_is_refused(db):
    event = db.query(AuditEvent).first() or (_log(db, 1) and db.query(AuditEvent).first())
    event.summary = "edited"
    with pytest.raises(DBAPIError, match="append-only"):
        db.commit()
    db.rollback()


def test_a_delete_of_an_audit_row_is_refused(db):
    ids = _log(db, 2)
    _refused(db, "DELETE FROM audit_events WHERE id = :i", i=ids[0])
    _refused(db, "DELETE FROM audit_events")
    assert db.query(AuditEvent).filter(AuditEvent.id.in_(ids)).count() == 2


def test_a_truncate_of_the_audit_log_is_refused(db):
    _log(db, 1)
    _refused(db, _TRUNCATE_AUDIT)
    assert db.query(AuditEvent).count() >= 1


def test_sealing_is_allowed_for_an_unsealed_row_and_only_for_the_seal_columns(db):
    ids = _log(db, 1)
    h = "a" * 64
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h, summary = 'x' WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h, actor = 'x' WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h, changes = '[]' WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h, at = now() WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h, erased_at = now() WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET seal_seq = 1 WHERE id = :i", i=ids[0])  # all three or nothing
    _refused(db, "UPDATE audit_events SET seal_seq = 1, prev_hash = :h WHERE id = :i", h=h, i=ids[0])
    db.execute(text("UPDATE audit_events SET seal_seq = 1, prev_hash = :h, row_hash = :h WHERE id = :i"), {"h": h, "i": ids[0]})
    db.commit()
    assert db.execute(text("SELECT seal_seq FROM audit_events WHERE id = :i"), {"i": ids[0]}).scalar_one() == 1


def test_a_sealed_row_cannot_be_sealed_again(db):
    ids = _log(db, 1)
    audit_chain.seal(db)
    h = "b" * 64
    _refused(db, "UPDATE audit_events SET seal_seq = 9999, prev_hash = :h, row_hash = :h WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET row_hash = :h WHERE id = :i", h=h, i=ids[0])
    _refused(db, "UPDATE audit_events SET prev_hash = NULL, row_hash = NULL, seal_seq = NULL WHERE id = :i", i=ids[0])


def test_erasure_needs_the_setting_and_only_changes_the_three_columns(db):
    ids = _log(db, 1)
    audit_chain.seal(db)
    i = ids[0]
    _refused(db, "UPDATE audit_events SET actor = 'erased', summary = 'erased' WHERE id = :i", i=i)  # no setting
    erasing = "SELECT set_config('assizio.audit_erasure', 'on', true)"
    for bad in ("action = 'x'", "entity_type = 'x'", "entity_id = 99", "at = now()", "id = id + 100000", "seal_seq = 77",
                "row_hash = repeat('c', 64)", "prev_hash = repeat('c', 64)", "erased_at = NULL, summary = 'x', seal_seq = NULL",
                "erased_at = now()"):  # erased_at alone, with nothing erased
        db.execute(text(erasing))
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text(f"UPDATE audit_events SET {bad} WHERE id = :i"), {"i": i})
        db.rollback()
    db.execute(text(erasing))
    db.execute(text("UPDATE audit_events SET actor = 'erased-1@erased.invalid', summary = 'S', changes = '{\"k\": 1}' WHERE id = :i"),
               {"i": i})
    db.commit()
    row = db.execute(text("SELECT actor, summary, changes::text, erased_at, seal_seq FROM audit_events WHERE id = :i"), {"i": i}).one()
    assert row.actor == "erased-1@erased.invalid" and row.summary == "S" and row.erased_at is not None and row.seal_seq == 1


def test_the_erasure_setting_does_not_outlive_its_transaction(db):
    ids = _log(db, 1)
    db.execute(text("SELECT set_config('assizio.audit_erasure', 'on', true)"))
    db.commit()
    _refused(db, "UPDATE audit_events SET summary = 'x' WHERE id = :i", i=ids[0])


def test_erasure_never_lets_the_database_forget_when_a_row_was_erased(db):
    ids = _log(db, 1)
    db.execute(text("SELECT set_config('assizio.audit_erasure', 'on', true)"))
    db.execute(text("UPDATE audit_events SET summary = 'one' WHERE id = :i"), {"i": ids[0]})
    db.commit()
    first = db.execute(text("SELECT erased_at FROM audit_events WHERE id = :i"), {"i": ids[0]}).scalar_one()
    assert first is not None
    db.execute(text("SELECT set_config('assizio.audit_erasure', 'on', true)"))  # a later transaction
    db.execute(text("UPDATE audit_events SET summary = 'two', erased_at = NULL WHERE id = :i"), {"i": ids[0]})
    db.commit()
    assert db.execute(text("SELECT erased_at FROM audit_events WHERE id = :i"), {"i": ids[0]}).scalar_one() == first


# ------------------------------------------------------------------ the sealer
def test_sealing_numbers_rows_from_one_and_links_each_to_the_last(db):
    _log(db, 5)
    sealed = audit_chain.seal(db)
    assert sealed >= 5 and audit_chain.pending(db) == 0
    rows = _rows(db)
    assert [r.seal_seq for r in rows] == list(range(1, len(rows) + 1))
    assert [r.id for r in rows] == sorted(r.id for r in rows)  # oldest id first
    assert rows[0].prev_hash == "0" * 64
    for before, after in zip(rows, rows[1:]):
        assert after.prev_hash == before.row_hash
    assert audit_chain.seal(db) == 0  # nothing waiting: nothing changes


def test_the_hash_covers_every_content_column_the_sequence_and_the_link(db):
    ids = _log(db, 1)
    audit_chain.seal(db)
    row = db.query(AuditEvent).filter_by(id=ids[0]).one()
    payload = {"id": row.id, "at": row.at.isoformat(), "actor": row.actor, "action": row.action,
               "entity_type": row.entity_type, "entity_id": row.entity_id, "summary": row.summary, "changes": row.changes,
               "seal_seq": row.seal_seq, "prev_hash": row.prev_hash}
    expected = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert row.row_hash == expected
    for name in audit_chain.CONTENT_COLUMNS:  # changing any one of them (or the sequence, or the link) changes the hash
        other = {**payload, name: "different" if name not in ("id", "entity_id") else 123456}
        assert hashlib.sha256(json.dumps(other, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != expected
    for seq, prev in ((row.seal_seq + 1, row.prev_hash), (row.seal_seq, "f" * 64)):
        assert audit_chain.row_hash(row, seq, prev) != row.row_hash


def test_every_column_of_the_log_is_in_the_hash_or_is_chain_bookkeeping(app):
    columns = {c["name"] for c in inspect(app.state.engine).get_columns("audit_events")}
    assert columns == set(audit_chain.CONTENT_COLUMNS) | set(audit_chain.CHAIN_COLUMNS)


def test_rows_that_commit_late_are_sealed_later_and_the_chain_goes_on(db):
    _log(db, 3)
    audit_chain.seal(db)
    head = audit_chain.verify(db, seal_first=False).head_seq
    _log(db, 2, prefix="late")
    assert audit_chain.pending(db) == 2
    assert audit_chain.seal(db) == 2
    assert audit_chain.verify(db, seal_first=False).head_seq == head + 2 and _verify(db, seal_first=False).ok


def test_the_sealer_seals_in_batches(db):
    _log(db, 7)
    total = audit_chain.pending(db)
    assert audit_chain.seal(db, batch=3) == total and _verify(db).ok
    _log(db, 5)
    assert audit_chain.seal(db, batch=2, max_rows=3) == 4  # stops after the batch that reaches the limit
    assert audit_chain.pending(db) == 1


def test_audit_seal_wrapper_in_the_audit_helpers(db):
    _log(db, 2)
    assert audit.seal(db) >= 2 and audit_chain.pending(db) == 0


# ------------------------------------------------------------------ verification
def test_a_clean_log_verifies(db):
    _log(db, 6)
    report = _verify(db)
    assert report.ok and report.pending == 0 and report.sealed >= 6 and report.erased == 0
    assert report.lines()[0].startswith("audit-verify: ok - ")


def test_an_empty_log_verifies(db):
    db.execute(text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_truncate"))
    db.execute(text(_TRUNCATE_AUDIT))
    db.execute(text("ALTER TABLE audit_events ENABLE TRIGGER audit_events_no_truncate"))
    db.commit()
    assert _verify(db).ok


def test_pending_rows_are_counted_not_failed(db):
    _log(db, 2)
    report = _verify(db, seal_first=False)
    assert report.ok and report.pending >= 2


def test_an_edited_row_is_found(db):
    ids = _log(db, 4)
    audit_chain.seal(db)
    _tamper(db, "UPDATE audit_events SET summary = 'nothing happened' WHERE id = :i", i=ids[1])
    report = _verify(db)
    assert not report.ok and f"row {ids[1]}" in report.problems[0] and "edited" in report.problems[0]


@pytest.mark.parametrize("column, value", [("actor", "'someone@else.test'"), ("at", "now()"), ("action", "'delete'"),
                                           ("entity_type", "'user'"), ("entity_id", "999"), ("changes", "'{}'"),
                                           ("changes", "NULL")])
def test_an_edit_to_any_content_column_is_found(db, column, value):
    ids = _log(db, 2)
    audit_chain.seal(db)
    _tamper(db, f"UPDATE audit_events SET {column} = {value} WHERE id = :i", i=ids[0])
    assert not _verify(db).ok


def test_an_edited_link_or_hash_is_found(db):
    ids = _log(db, 3)
    audit_chain.seal(db)
    _tamper(db, "UPDATE audit_events SET prev_hash = repeat('1', 64) WHERE id = :i", i=ids[1])
    report = _verify(db)
    assert not report.ok and any("does not follow" in p for p in report.problems)


def test_a_deleted_row_is_found(db):
    ids = _log(db, 5)
    audit_chain.seal(db)
    _tamper(db, "DELETE FROM audit_events WHERE id = :i", i=ids[2])
    report = _verify(db)
    assert not report.ok and any("sequence jumps" in p for p in report.problems) and any("does not follow" in p for p in report.problems)


def test_a_deleted_first_row_is_found(db):
    _log(db, 3)
    audit_chain.seal(db)
    _tamper(db, "DELETE FROM audit_events WHERE seal_seq = 1")
    assert not _verify(db).ok


def test_a_reordered_pair_is_found(db):
    ids = _log(db, 4)
    audit_chain.seal(db)
    rows = {r.id: r.seal_seq for r in _rows(db)}
    a, b = ids[1], ids[2]
    _tamper(db, ["UPDATE audit_events SET seal_seq = 900000 WHERE id = :a",
                 "UPDATE audit_events SET seal_seq = :sa WHERE id = :b",
                 "UPDATE audit_events SET seal_seq = :sb WHERE id = :a"], a=a, b=b, sa=rows[a], sb=rows[b])
    report = _verify(db)
    assert not report.ok and any("does not follow" in p for p in report.problems)


def test_an_inserted_row_with_a_forged_seal_is_found(db):
    ids = _log(db, 3)
    audit_chain.seal(db)
    _tamper(db, "INSERT INTO audit_events (at, actor, action, entity_type, entity_id, summary, seal_seq, prev_hash, row_hash) "
                "VALUES (now(), 'x', 'update', 'asset', 1, 'forged', 900000, repeat('2', 64), repeat('3', 64))")
    report = _verify(db)
    assert not report.ok and ids  # a jump in the sequence, a broken link and a hash that does not match


def test_rows_removed_from_the_end_are_found_with_the_recorded_head(db):
    _log(db, 3)
    head = _verify(db).head_hash
    assert _verify(db, expect_head=head).ok
    _tamper(db, "DELETE FROM audit_events WHERE row_hash = :h", h=head)
    assert _verify(db).ok  # the links alone cannot show it
    assert not _verify(db, expect_head=head).ok


def test_a_hash_without_a_sequence_number_is_found(db):
    ids = _log(db, 1)
    _tamper(db, "UPDATE audit_events SET row_hash = repeat('4', 64) WHERE id = :i", i=ids[0])
    assert not _verify(db, seal_first=False).ok


def test_verification_seals_what_is_waiting_first(db):
    _log(db, 3)
    assert _verify(db).pending == 0
    _log(db, 1)
    assert _verify(db, seal_first=False).pending == 1


def test_problems_are_capped_in_the_report(db):
    ids = _log(db, audit_chain.MAX_PROBLEMS + 6)
    audit_chain.seal(db)
    _tamper(db, "UPDATE audit_events SET summary = 'x' WHERE id = ANY(:ids)", ids=ids)
    report = _verify(db)
    assert len(report.problems) == audit_chain.MAX_PROBLEMS and report.more_problems >= 6
    assert report.lines()[-2].startswith("and ")


def test_ranges_of_the_ids_an_erasure_rewrote():
    assert audit_chain.ranges_of([9, 3, 4, 5, 3]) == [[3, 5], [9, 9]] and audit_chain.ranges_of([]) == []


# ------------------------------------------------------------------ person erasure keeps its place in the chain
def _world(db):
    admin = User(email="chain-admin@example.test", display_name="Chain Admin", role="admin", is_active=True)
    person = User(email="mona.vale@example.test", display_name="Mona Vale", role="viewer", is_active=True)
    db.add_all([admin, person])
    db.commit()
    mine = [audit.record(db, person.email, "update", "asset", n, f"Mona Vale (mona.vale@example.test) changed asset {n}",
                         {"owner": ["mona.vale@example.test", "x"]}).id for n in range(3)]
    other = [audit.record(db, "someone@example.test", "update", "asset", 50, "Someone else's change", {"a": [1, 2]}).id]
    db.commit()
    return admin, person, mine, other


@pytest.mark.parametrize("sealed_first", [True, False])
def test_an_erased_row_keeps_its_hash_and_is_checked_by_position(db, sealed_first):
    admin, person, mine, other = _world(db)
    if sealed_first:
        audit_chain.seal(db)
    before = {r.id: r for r in _rows(db)}
    person_erasure.erase(db, person, admin)
    db.commit()
    rows = {r.id: r for r in _rows(db)}
    for i in mine:
        assert rows[i].erased_at is not None
        if sealed_first:
            assert (rows[i].seal_seq, rows[i].prev_hash, rows[i].row_hash) == (before[i].seal_seq, before[i].prev_hash, before[i].row_hash)
    assert all(rows[i].erased_at is None for i in other)
    assert "mona.vale" not in " ".join(r.actor + r.summary for r in db.query(AuditEvent).filter(AuditEvent.id.in_(mine)))
    report = _verify(db)
    assert report.ok, report.problems
    assert report.erased == len(mine)
    event = db.query(AuditEvent).filter_by(action="erase").one()
    assert audit_chain.ranges_of(mine) == event.changes[audit_chain.ERASED_IDS_KEY]
    assert event.erased_at is None and event.id > max(mine)


def test_erased_rows_that_are_not_next_to_each_other_are_listed_as_separate_ranges(db):
    admin = User(email="chain-admin2@example.test", display_name="Chain Admin", role="admin", is_active=True)
    person = User(email="rhys.penn@example.test", display_name="Rhys Penn", role="viewer", is_active=True)
    db.add_all([admin, person])
    db.commit()
    first = audit.record(db, person.email, "update", "asset", 1, "Rhys Penn (rhys.penn@example.test) first").id
    between = audit.record(db, "x@example.test", "update", "asset", 2, "between").id
    last = audit.record(db, person.email, "update", "asset", 3, "Rhys Penn (rhys.penn@example.test) last").id
    db.commit()
    audit_chain.seal(db)
    person_erasure.erase(db, person, admin)
    db.commit()
    event = db.query(AuditEvent).filter_by(action="erase").one()
    assert event.changes[audit_chain.ERASED_IDS_KEY] == [[first, first], [last, last]] and between
    report = _verify(db)
    assert report.ok and report.erased == 2, report.problems


def test_the_erasure_setting_is_off_again_when_erasure_returns(db):
    admin, person, mine, _other = _world(db)
    person_erasure.erase(db, person, admin)  # not committed yet: the same transaction
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("UPDATE audit_events SET summary = 'edited after the erasure' WHERE id = :i"), {"i": mine[0]})
    db.rollback()


def test_erasing_two_people_in_turn_still_verifies(db):
    admin, person, mine, _other = _world(db)
    second = User(email="ivor.hale@example.test", display_name="Ivor Hale", role="viewer", is_active=True)
    db.add(second)
    db.commit()
    audit.record(db, second.email, "update", "asset", 7, "Ivor Hale (ivor.hale@example.test) did a thing")
    db.commit()
    audit_chain.seal(db)
    person_erasure.erase(db, person, admin)
    db.commit()
    audit_chain.seal(db)
    person_erasure.erase(db, second, admin)
    db.commit()
    report = _verify(db)
    assert report.ok, report.problems
    assert report.erased >= len(mine) + 1


def test_an_edit_that_claims_to_be_an_erasure_is_found(db):
    """Someone who can switch the guard off marks a row erased and rewrites it: no erasure event lists it."""
    ids = _log(db, 3)
    audit_chain.seal(db)
    _tamper(db, "UPDATE audit_events SET summary = 'nothing', erased_at = now() WHERE id = :i", i=ids[1])
    report = _verify(db)
    assert not report.ok and "no erasure event lists it" in report.problems[0]


def test_an_erased_row_newer_than_the_event_that_lists_it_is_found(db):
    admin, person, mine, _other = _world(db)
    person_erasure.erase(db, person, admin)
    db.commit()
    event = db.query(AuditEvent).filter_by(action="erase").one()
    late = _log(db, 1)[0]  # a row newer than the event
    assert late > event.id
    audit_chain.seal(db)
    _tamper(db, ["UPDATE audit_events SET summary = 'x', erased_at = now() WHERE id = :i",
                 "UPDATE audit_events SET changes = jsonb_set(changes::jsonb, '{audit_rows_erased}', "
                 "(changes::jsonb -> 'audit_rows_erased') || jsonb_build_array(jsonb_build_array(CAST(:i AS int), CAST(:i AS int))))::json "
                 "WHERE id = :e"],
            i=late, e=event.id)
    report = _verify(db)
    assert any(f"row {late}" in p and "no erasure event lists it" in p for p in report.problems), report.problems


def test_tampered_or_erased_erasure_event_cannot_justify_an_erased_row(db):
    """#1064 / F068: An erasure event whose own hash fails or that is itself marked erased cannot justify erased rows."""
    admin, person, mine, other = _world(db)
    person_erasure.erase(db, person, admin)
    db.commit()
    event = db.query(AuditEvent).filter_by(action="erase").one()
    victim = other[0]
    audit_chain.seal(db)
    # Tamper with victim row (marking it erased) AND tamper with the erasure event to claim it covered victim
    _tamper(
        db,
        [
            "UPDATE audit_events SET summary = 'hidden', erased_at = now() WHERE id = :v",
            "UPDATE audit_events SET erased_at = now(), changes = jsonb_set(changes::jsonb, '{audit_rows_erased}', "
            "(changes::jsonb -> 'audit_rows_erased') || jsonb_build_array(jsonb_build_array(CAST(:v AS int), CAST(:v AS int))))::json "
            "WHERE id = :e",
        ],
        v=victim,
        e=event.id,
    )
    report = _verify(db)
    assert not report.ok
    assert any(f"row {victim}" in p and "no erasure event lists it" in p for p in report.problems), report.problems


def test_erasing_a_former_admin_who_erased_someone_preserves_chain_validity(db):
    """#1064: When former admin A (who erased person P) is demoted and later erased by admin B,
    E2 carries forward E1's audit_rows_erased so audit_chain.verify() stays valid."""
    admin_a, person, _mine, _other = _world(db)
    admin_b = User(email="admin-b@example.test", display_name="Admin B", role="admin", is_active=True)
    db.add(admin_b)
    db.commit()
    person_erasure.erase(db, person, admin_a)
    db.commit()
    audit_chain.seal(db)
    admin_a.role = "viewer"
    admin_a.is_owner = False
    db.commit()
    person_erasure.erase(db, admin_a, admin_b)
    db.commit()
    report = _verify(db)
    assert report.ok, report.problems


def test_a_failed_erasure_leaves_the_log_and_the_chain_as_they_were(db, monkeypatch):
    admin, person, mine, _other = _world(db)
    audit_chain.seal(db)
    before = _rows(db)

    def boom(session, ident):
        raise RuntimeError("fails after the audit log was rewritten")

    from dataclasses import replace as dc_replace
    kinds = list(person_erasure.ALL_KINDS)
    kinds[-1] = dc_replace(kinds[-1], scrub=boom)
    monkeypatch.setattr(person_erasure, "ALL_KINDS", tuple(kinds))
    with pytest.raises(RuntimeError):
        person_erasure.erase(db, person, admin)
    db.rollback()
    assert _rows(db) == before and _verify(db).ok


# ------------------------------------------------------------------ the commands
def test_audit_verify_exits_0_on_a_clean_log_and_prints_a_short_report(app, db, capsys):
    _log(db, 3)
    assert cli.main(["audit-verify"], app=app) == 0
    out = capsys.readouterr().out
    assert out.startswith("audit-verify: ok - ") and "pending sealing" in out and "chain head: seal " in out


def test_audit_verify_exits_1_when_the_log_was_changed(app, db, capsys):
    ids = _log(db, 3)
    audit_chain.seal(db)
    _tamper(db, "UPDATE audit_events SET summary = 'changed' WHERE id = :i", i=ids[0])
    assert cli.main(["audit-verify"], app=app) == 1
    out = capsys.readouterr().out
    assert "PROBLEM" in out and f"first problem: row {ids[0]}" in out


def test_audit_verify_expect_head(app, db, capsys):
    _log(db, 2)
    cli.main(["audit-verify"], app=app)
    head = capsys.readouterr().out.split("hash ")[-1].strip()
    assert cli.main(["audit-verify", "--expect-head", head], app=app) == 0
    assert cli.main(["audit-verify", "--expect-head", "9" * 64], app=app) == 1


def test_audit_seal_command_seals_and_exits_0(app, db, capsys):
    _log(db, 2)
    assert cli.main(["audit-seal"], app=app) == 0
    assert "audit-seal: ok" in capsys.readouterr().out and audit_chain.pending(db) == 0


def test_the_worker_runs_the_sealer_every_five_minutes():
    from app.platform.services import job_runs, job_schedule

    schedule = job_schedule.by_name("audit-seal")
    assert schedule.argv == ("audit-seal",) and schedule.minutes == frozenset(range(0, 60, 5))
    assert "audit-seal" in job_runs.JOBS and "audit-seal" in cli.JOB_COMMANDS
