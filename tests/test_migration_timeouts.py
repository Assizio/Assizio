"""Migration timeouts (2.50.0; docs/HOSTING-READINESS-SPEC.md, design calls 9 and 10): app/migrate.py.

A migration waits at most ``lock_timeout`` for any lock (the migration lock included) and lets no statement run longer
than ``statement_timeout``, then fails with a message that says what to do. Other database errors are not dressed up.
"""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DataError

from app import migrate
from app.db import make_engine
from app.main import create_app

LOCK_SENTENCE = ("The database upgrade could not get a lock within 1 s, so nothing was changed. Another connection is "
                 "holding a table the upgrade needs (often an open transaction, or another start running the upgrade). "
                 "Find it in pg_stat_activity, end it, and start the register again.")
STATEMENT_SENTENCE = ("A database upgrade step ran for more than 1 s and was stopped, so nothing was changed. Start the "
                      "register again with a longer MIGRATION_STATEMENT_TIMEOUT if the database is large.")


def _unlock(conn, lock_id: int) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": lock_id})
    conn.commit()


def test_a_held_migration_lock_fails_the_upgrade_after_the_lock_timeout_and_changes_nothing(make_empty_engine):
    engine = make_empty_engine()
    with engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(:id)"), {"id": migrate.MIGRATION_LOCK_ID})
        holder.commit()
        started = time.monotonic()
        try:
            with pytest.raises(migrate.MigrationError) as refused:
                migrate.upgrade(engine, lock_timeout=1, statement_timeout=60)
        finally:
            elapsed = time.monotonic() - started
            _unlock(holder, migrate.MIGRATION_LOCK_ID)
    assert elapsed < 3
    assert str(refused.value) == LOCK_SENTENCE
    assert migrate.current_revision(engine) is None


def test_a_statement_past_its_limit_fails_with_the_statement_sentence(make_empty_engine):
    engine = make_empty_engine()

    def slow(conn):
        conn.execute(text("SELECT pg_sleep(3)"))

    started = time.monotonic()
    with pytest.raises(migrate.MigrationError) as stopped:
        migrate._run_guarded(engine, slow, 30, 1)
    assert time.monotonic() - started < 3  # cut at one second, not after the three the statement would take
    assert str(stopped.value) == STATEMENT_SENTENCE
    assert migrate.current_revision(engine) is None


def test_the_timeouts_last_for_the_migration_transaction_only(make_empty_engine):
    engine = make_empty_engine()
    seen: dict[str, str] = {}

    def inside(conn):
        seen["lock_timeout"] = conn.execute(text("SHOW lock_timeout")).scalar()
        seen["statement_timeout"] = conn.execute(text("SHOW statement_timeout")).scalar()
        command.upgrade(migrate._config(conn), "head")

    migrate._run_guarded(engine, inside, 1, 90)
    assert seen == {"lock_timeout": "1s", "statement_timeout": "90s"}
    with engine.connect() as fresh:
        assert fresh.execute(text("SHOW lock_timeout")).scalar() == "0"
        assert fresh.execute(text("SHOW statement_timeout")).scalar() == "0"


def test_other_database_errors_are_not_dressed_up(make_empty_engine):
    engine = make_empty_engine()
    with pytest.raises(DataError) as failed:
        migrate._run_guarded(engine, lambda conn: conn.execute(text("SELECT 1/0")))
    assert not isinstance(failed.value, migrate.MigrationError)
    assert failed.value.orig.sqlstate == "22012"  # division_by_zero, passed on as it was


def test_create_app_with_the_migration_lock_held_elsewhere_fails_instead_of_hanging(settings):
    holder_engine = make_engine(settings.database_url)
    try:
        with holder_engine.connect() as holder:
            holder.execute(text("SELECT pg_advisory_lock(:id)"), {"id": migrate.MIGRATION_LOCK_ID})
            holder.commit()
            started = time.monotonic()
            try:
                with pytest.raises(migrate.MigrationError) as refused:
                    create_app(replace(settings, migration_lock_timeout=1))
            finally:
                elapsed = time.monotonic() - started
                _unlock(holder, migrate.MIGRATION_LOCK_ID)
        assert elapsed < 10
        assert str(refused.value) == LOCK_SENTENCE
    finally:
        holder_engine.dispose()
