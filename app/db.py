"""Database engine and session plumbing (SQLAlchemy 2.x, PostgreSQL only from 2.0.0)."""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


class DatabaseURLError(RuntimeError):
    """DATABASE_URL is missing or is not a PostgreSQL address."""


def normalise_url(database_url: str) -> str:
    """Accept the older "postgres://" spelling (some hosting tools emit it) as "postgresql://"."""
    database_url = (database_url or "").strip()
    if database_url.startswith("postgres://"):
        return "postgresql://" + database_url[len("postgres://"):]
    return database_url


def make_engine(database_url: str, pool_size: int = 10, max_overflow: int = 20, pool_timeout: int = 30) -> Engine:
    """A PostgreSQL engine. A plain postgresql:// URL uses psycopg 3, SQLAlchemy 2.1's default.

    Anything else is refused with a message naming the setting, never the URL itself (it
    may hold a password).

    The pool holds ``pool_size`` connections and may open ``max_overflow`` more under load (#352), for each process;
    the app takes both from Settings (DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_TIMEOUT) and keeps the total above the
    number of request threads it runs (WEB_THREADS), so a busy moment queues on the thread pool, never on the
    database pool's 30-second wait.
    """
    database_url = normalise_url(database_url)
    if not database_url:
        raise DatabaseURLError(
            "DATABASE_URL must be set to a PostgreSQL address, for example "
            "postgresql://asset_register:<password>@db-host:5432/asset_register."
        )
    try:
        url = make_url(database_url)
    except ArgumentError:
        raise DatabaseURLError("DATABASE_URL is not a valid database address.") from None
    if url.get_backend_name() != "postgresql":
        raise DatabaseURLError(
            f"DATABASE_URL must be a PostgreSQL address (postgresql://...), not {url.get_backend_name()}. "
            "From 2.0.0 the app runs on PostgreSQL only."
        )
    # pool_pre_ping: survive a database restart without a failed request. Every connection runs in
    # UTC (2.12.0 review fix): the naive timestamps are UTC, and a server default of now() on a
    # server set to Europe/London would otherwise store local time an hour out in summer. It is set
    # with SET on connect rather than an "options" startup parameter, which connection poolers such
    # as PgBouncer refuse. connect_timeout: an unreachable server fails in seconds, not minutes.
    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        connect_args={"connect_timeout": 10},
    )
    event.listen(engine, "connect", _utc_session)
    return engine


def _utc_session(dbapi_connection, _record) -> None:
    """Connect hook: run the session in UTC (see make_engine)."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET TIME ZONE 'UTC'")
    finally:
        cursor.close()
    dbapi_connection.commit()


def worker_timeouts(settings) -> tuple[int, int]:
    """(lock timeout, idle-in-transaction timeout) in seconds for the worker's sessions (#491). The idle limit is kept
    above the connector deadline plus a margin, so no outside call a sync may legally make can outlast it."""
    from app.config import WORKER_IDLE_MARGIN_SECONDS

    idle = max(settings.worker_db_idle_in_transaction_timeout,
               settings.connector_sync_deadline_seconds + WORKER_IDLE_MARGIN_SECONDS)
    return settings.worker_db_lock_timeout, idle


def apply_worker_timeouts(engine: Engine, settings) -> tuple[int, int]:
    """Give every database connection of the worker's engine a ``lock_timeout`` and an
    ``idle_in_transaction_session_timeout`` (#491, CORE-009). Called by the worker only (app/cli.py run_worker); the
    web app's engine never gets them, because a request holds a transaction for as long as its page takes. A job whose
    session the database ends this way fails with a readable reason (``timeout_reason``). SET on connect, like the
    time zone above, so a connection pooler is no obstacle. Connections already open are discarded so none escapes."""
    lock, idle = worker_timeouts(settings)

    def _set(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"SET lock_timeout = {int(lock) * 1000}")
            cursor.execute(f"SET idle_in_transaction_session_timeout = {int(idle) * 1000}")
        finally:
            cursor.close()
        dbapi_connection.commit()

    event.listen(engine, "connect", _set)
    engine.dispose()  # the connections made before this call carry no timeouts
    return lock, idle


def timeout_reason(exc: BaseException) -> str | None:
    """A plain sentence when the database ended a job's session on a timeout (``apply_worker_timeouts``), else None."""
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            break
        orig = getattr(current, "orig", None) or current
        state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        text_ = str(orig).lower()
        if state == "25P03" or "idle-in-transaction" in text_ or "idle_in_transaction" in text_:
            return ("The database ended this job's connection because it sat idle inside a transaction for too long "
                    "(the worker's idle-in-transaction limit). Work not yet saved was rolled back.")
        if state == "55P03" or "lock timeout" in text_:
            return ("The job gave up waiting for a database lock that another job held "
                    "(the worker's lock limit). Work not yet saved was rolled back.")
        current = current.__cause__ or current.__context__
    return None


def make_session_factory(engine: Engine, info: dict | None = None) -> sessionmaker[Session]:
    """``info`` is copied into every session's ``Session.info`` (3.11.0: app/connectors/services/graph_refresh.py ON)."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True, info=info or {})


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """FastAPI-style dependency body: one session per request, rolled back on error."""
    db = factory()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
