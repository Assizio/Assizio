"""Session-level run locks (2.50.0, #108; docs/HOSTING-READINESS-SPEC.md, design call 6).

Alert runs commit after each recipient, which would release a transaction-level advisory lock at the first commit.
``held(db, lock_id)`` takes a session-level PostgreSQL advisory lock on a connection of its own, kept for the whole
run and released at the end (or when that connection closes, if the process dies), so a second run started meanwhile
still finds the lock taken and does nothing. Session-level and transaction-level advisory locks with the same id
conflict, so older code that takes the transaction-level lock with the same id still waits for a run.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session


@contextmanager
def held(db: Session, lock_id: int) -> Iterator[bool]:
    """Yield True while this process holds ``lock_id``, or False at once when another process holds it."""
    engine = db.get_bind()
    if isinstance(engine, Connection):
        engine = engine.engine
    conn = engine.connect()
    got = False
    try:
        got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:id)"), {"id": lock_id}).scalar())
        conn.commit()  # end the implicit transaction; the session-level lock stays with the connection
        yield got
    finally:
        try:
            if got:
                conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": lock_id})
                conn.commit()
        except Exception:  # noqa: BLE001 - never hand a connection that may still hold the lock back to the pool
            conn.invalidate()
        finally:
            conn.close()
