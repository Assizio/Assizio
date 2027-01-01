"""Schema migrations (Alembic), run automatically at start-up.

- Empty database: upgrade to head (creates every table).
- Database created before 4.0 (v1.0, or any 1.x to 3.x revision): refused with a MigrationError and left as it was.
  4.0.0 replaced revisions 0001 to 0080 with one new 0001, so there is no path from the old ones (#959, #1005).
- Database at a revision this build does not have: refused, because a newer version made it.
- Otherwise: upgrade to head. Migrations are additive; take a backup before upgrading.
"""

from __future__ import annotations

import functools
import logging
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Table, inspect, text
from sqlalchemy.engine import Engine

log = logging.getLogger("assizio")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
# Held for the whole migration transaction (2.12.0 review fix): the web app and every cron run of
# app.cli build the app, and each upgrades the schema at start, so two starts during an upgrade
# must not run the same migration side by side. pg_advisory_xact_lock waits for the other start
# and is released with the transaction; the second start then finds nothing left to do.
from app.platform.services.lock_ids import MIGRATION_LOCK_ID  # noqa: E402,F401  (the registry, #411)
# 2.50.0 (#109, docs/HOSTING-READINESS-SPEC.md design calls 9 and 10): the migration transaction waits at most this long
# for any lock (the migration lock above included) and lets no statement run longer than this, then fails clearly
# instead of hanging behind an open transaction. Settings MIGRATION_LOCK_TIMEOUT and MIGRATION_STATEMENT_TIMEOUT.
LOCK_TIMEOUT_SECONDS = 15
STATEMENT_TIMEOUT_SECONDS = 600
LOCK_NOT_AVAILABLE = "55P03"
QUERY_CANCELED = "57014"


class MigrationError(RuntimeError):
    """A migration that could not run; the message says what to do and nothing was changed."""


def _explain(exc: Exception, lock_timeout: int, statement_timeout: int) -> MigrationError | None:
    code = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if code == LOCK_NOT_AVAILABLE:
        return MigrationError(
            f"The database upgrade could not get a lock within {lock_timeout} s, so nothing was changed. Another "
            "connection is holding a table the upgrade needs (often an open transaction, or another start running the "
            "upgrade). Find it in pg_stat_activity, end it, and start the register again.")
    if code == QUERY_CANCELED:
        return MigrationError(
            f"A database upgrade step ran for more than {statement_timeout} s and was stopped, so nothing was changed. "
            "Start the register again with a longer MIGRATION_STATEMENT_TIMEOUT if the database is large.")
    return None


def _config(connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["connection"] = connection
    return cfg


@functools.cache
def _head() -> str | None:
    """The newest revision in this build (read once per process: the files do not change while it runs)."""
    return ScriptDirectory(str(MIGRATIONS_DIR)).get_current_head()


@functools.cache
def _revisions() -> frozenset[str]:
    """Every revision in this build."""
    return frozenset(script.revision for script in ScriptDirectory(str(MIGRATIONS_DIR)).walk_revisions())


def current_revision(engine: Engine) -> str | None:
    """The database's Alembic revision, or None if it has never been migrated."""
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _refusal(conn) -> str | None:
    """Why this build cannot upgrade the database, or None when it can. Reads only.

    The revision number alone cannot tell: 1.x to 3.x also used 0001 to 0080, so an old database at the old 0002 would
    look up to date. The schema can. Every 4.x database has ``sign_in_accounts``, which 3.x added at its revision 0039,
    and none has ``licence_subscriptions``, which 3.x carried from its revision 0028 until 4.0.0 left it out."""
    revision = MigrationContext.configure(conn).get_current_revision()
    has_assets, has_accounts, has_old_licences = conn.execute(text(
        "SELECT to_regclass('assets') IS NOT NULL, to_regclass('sign_in_accounts') IS NOT NULL, "
        "to_regclass('licence_subscriptions') IS NOT NULL")).one()
    if revision is None and not has_assets:
        return None  # an empty database: a new register
    if revision is None or not has_accounts or has_old_licences:
        found = f"schema revision {revision}" if revision is not None else "no schema revision, as version 1.0 left it"
        return (f"This database was created by a version of the register before 4.0 ({found}). This version cannot upgrade "
                "it, so nothing was changed. Start the register with an empty database, or go back to the version that "
                "created this one.")
    if revision not in _revisions():
        return (f"This database is at schema revision {revision}, which this version of the register does not have, so a "
                "newer version upgraded it. Nothing was changed. Start the register with that version or a later one.")
    return None


def refusal(engine: Engine) -> str | None:
    """Why this build cannot upgrade the database, or None when it can."""
    with engine.connect() as conn:
        return _refusal(conn)


def _run_guarded(engine: Engine, action, lock_timeout: int = LOCK_TIMEOUT_SECONDS,
                 statement_timeout: int = STATEMENT_TIMEOUT_SECONDS) -> None:
    """Run ``action(connection)`` as one transaction under the migration lock: PostgreSQL DDL is
    transactional, so a migration that fails part-way leaves the schema exactly as it was.

    The timeouts are SET LOCAL (set_config with is_local true), so they last for this transaction only."""
    from sqlalchemy.exc import DBAPIError

    try:
        with engine.connect() as conn, conn.begin():
            conn.execute(text("SELECT set_config('lock_timeout', :v, true)"), {"v": f"{int(lock_timeout)}s"})
            conn.execute(text("SELECT set_config('statement_timeout', :v, true)"), {"v": f"{int(statement_timeout)}s"})
            conn.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID})
            action(conn)
    except DBAPIError as exc:
        explained = _explain(exc, lock_timeout, statement_timeout)
        if explained is not None:
            log.error("%s", explained)
            raise explained from None
        raise


def upgrade(engine: Engine, lock_timeout: int = LOCK_TIMEOUT_SECONDS,
            statement_timeout: int = STATEMENT_TIMEOUT_SECONDS) -> None:
    """Bring the database schema to the latest revision and refuse one this build cannot upgrade (see _refusal)."""

    def action(conn) -> None:
        problem = _refusal(conn)  # before the fast path: an old 0002 is not this build's 0002
        if problem is not None:
            log.error("%s", problem)
            raise MigrationError(problem)
        # Fast path: a database already at head needs no Alembic command, which would load and
        # execute every revision file again (about 45 ms on each start, and on every test app).
        if MigrationContext.configure(conn).get_current_revision() == _head():
            return
        command.upgrade(_config(conn), "head")

    _run_guarded(engine, action, lock_timeout, statement_timeout)


def _package_config(connection, migrations_dir: Path, version_table: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir))
    cfg.attributes["connection"] = connection
    cfg.attributes["version_table"] = version_table
    return cfg


@functools.cache
def package_head(migrations_dir: Path) -> str | None:
    """The installed package's expected revision, cached like Core's head."""
    return ScriptDirectory(str(migrations_dir)).get_current_head()


def package_revision(engine: Engine, version_table: str) -> str | None:
    """The current revision stored in an extension's dedicated Alembic version table, or None."""
    with engine.connect() as conn:
        return MigrationContext.configure(conn, opts={"version_table": version_table}).get_current_revision()


def upgrade_package(
    engine: Engine,
    migrations_dir: Path,
    version_table: str,
    lock_timeout: int = LOCK_TIMEOUT_SECONDS,
    statement_timeout: int = STATEMENT_TIMEOUT_SECONDS,
) -> None:
    """Upgrade an optional extension package's independent migration history using ``version_table``.

    No-op when ``migrations_dir`` has no revisions yet (e.g. a freshly scaffolded package).
    Core's ``alembic_version`` table is never modified, so returning to a Core image never encounters
    unknown commercial revision IDs.
    """
    if not migrations_dir.is_dir():
        return
    head = package_head(migrations_dir)
    if head is None:
        return

    def action(conn) -> None:
        tables = set(inspect(conn).get_table_names())
        if version_table in tables:
            current = MigrationContext.configure(conn, opts={"version_table": version_table}).get_current_revision()
            if current == head:
                return
        command.upgrade(_package_config(conn, migrations_dir, version_table), "head")

    _run_guarded(engine, action, lock_timeout, statement_timeout)


def downgrade(engine: Engine, revision: str) -> None:
    """Take the schema back to ``revision`` in one transaction, like upgrade().

    Prefer restoring the pre-upgrade backup (docs/DEPLOY.md, "Rolling back"): a downgrade
    drops the columns and tables a release added, and the data in them with it.

    When taking a database all the way back to ``"base"``, registered extension histories
    that have already been applied are downgraded (and their version tables dropped) first
    so extension-owned triggers/FKs on Core functions or tables never block Core's ``base``
    downgrade.
    """
    def action(conn) -> None:
        if revision == "base":
            from app.platform import extensions

            existing = set(inspect(conn).get_table_names())
            for spec in reversed(extensions.load().migrations()):
                if spec.version_table not in existing or not spec.migrations_dir.is_dir():
                    continue
                if package_head(spec.migrations_dir) is None:
                    continue
                if not spec.version_table.isidentifier():
                    raise MigrationError(f"Invalid extension version table name: {spec.version_table!r}")
                command.downgrade(_package_config(conn, spec.migrations_dir, spec.version_table), "base")
                quoted = conn.dialect.identifier_preparer.quote(spec.version_table)
                conn.execute(text(f"DROP TABLE IF EXISTS {quoted}"))
        command.downgrade(_config(conn), revision)

    _run_guarded(engine, action)


def _include(obj, name, type_, reflected, compare_to) -> bool:
    """Leave the search indexes (migration 0027) out of the comparison: they are trigram indexes on expressions that
    app/register/services/search.py owns (INDEXED_TEXT), and tests/test_search_migration.py checks them against it.
    Each history's own version table is left out as well: no model describes it."""
    if type_ == "table" and (str(name).startswith("alembic_version") or name in RETIRED_TABLES_PENDING_DROP):
        return False
    if type_ == "column" and (getattr(getattr(obj, "table", None), "name", None), str(name)) in RETIRED_COLUMNS_PENDING_DROP:
        return False
    return not (type_ == "index" and reflected and compare_to is None and str(name or "").startswith("ix_search_"))


def _include_core(obj, name, type_, reflected, compare_to) -> bool:
    """What Core's own history describes: never a table that an extension's history owns, whether or not ``ee`` is loaded."""
    if type_ == "table" and name in extension_tables():
        return False
    return _include(obj, name, type_, reflected, compare_to)


# Tables and columns retired whose ORM models have been removed; dropped one release later
# per docs/WORKFLOW.md and dev/check_migrations.py.
# Wave 16's 5 legacy coverage-alert tables were dropped in Core 0013 (v4.17.0);
# Wave 17's suggestion_dismissals table was dropped in Core 0014 (v4.18.0).
# Wave 34 removes the model for the retired licence reclaim trend (#418), preserving its stored rows.
RETIRED_TABLES_PENDING_DROP: frozenset[str] = frozenset({"licence_daily_facts"})

RETIRED_COLUMNS_PENDING_DROP: frozenset[tuple[str, str]] = frozenset()


# Tables that Core's 0001 created until #1007, now owned by the migration history of Assizio Intelligence. A register
# installed before then keeps them when it runs without ``ee``: unread by Core, and holding rows if Assizio Intelligence
# was ever used. Nothing drops them yet (docs/WORKFLOW.md: a release later).
MOVED_TO_EXTENSIONS = frozenset({
    "assistant_clients", "assistant_codes", "assistant_grants", "assistant_previews", "assistant_calls",
})


def extension_tables() -> frozenset[str]:
    from app.db import Base

    return MOVED_TO_EXTENSIONS | {
        table.name for mapper in Base.registry.mappers if not mapper.class_.__module__.startswith("app.")
        for table in mapper.tables if isinstance(table, Table)
    }


def pending_model_changes(engine: Engine, *, with_extensions: bool = False) -> list:
    """Differences between the ORM models and the migrated schema (empty when they agree).

    Core's own history is checked against Core's own models, whether or not ``ee`` is installed. ``with_extensions``
    also compares the tables of the installed extensions, once ``upgrade_package`` has run their histories."""
    from app import models  # noqa: F401
    from app.db import Base

    include = _include if with_extensions else _include_core
    with engine.connect() as conn:
        return compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True,
                                                                       "include_object": include}), Base.metadata)


def autogenerate(engine: Engine, message: str, rev_id: str) -> None:
    """Developer helper: write a new revision from the model changes (review it before committing)."""
    with engine.begin() as conn:
        command.revision(_config(conn), message=message, autogenerate=True, rev_id=rev_id)
