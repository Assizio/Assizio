"""Search indexes in 0001_initial: pg_trgm and one trigram index per searched table."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import command
from sqlalchemy import text

from app import migrate
from app.register.services import search

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("m0001", ROOT / "app/migrations/versions/0001_initial.py")
m0001 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m0001)
spec_0004 = importlib.util.spec_from_file_location("m0004", ROOT / "app/migrations/versions/0004_jsonb_columns.py")
m0004 = importlib.util.module_from_spec(spec_0004)
spec_0004.loader.exec_module(m0004)
SEARCH_INDEXES = {**m0001.SEARCH_INDEXES, **m0004.UPDATED_SEARCH_INDEXES}


def _indexes(conn) -> set[str]:
    return set(conn.execute(text("SELECT indexname FROM pg_indexes WHERE indexname LIKE 'ix_search_%'")).scalars())


def _has_trgm(conn) -> bool:
    return conn.execute(text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'")).scalar_one() == 1


DROPPED_TABLES = frozenset({"software_requests"})


def test_the_migration_indexes_exactly_what_the_service_searches():
    active = {
        k: v
        for k, v in SEARCH_INDEXES.items()
        if v[0] not in migrate.RETIRED_TABLES_PENDING_DROP and v[0] not in DROPPED_TABLES
    }
    assert {table: expr for table, expr in active.values()} == \
        {search.TABLES[kind]: expr for kind, expr in search.INDEXED_TEXT.items()}
    assert set(active) == {f"ix_search_{t}" for t in search.TABLES.values()}


def test_upgrade_installs_pg_trgm_and_search_indexes_and_downgrade_removes_them(empty_engine):
    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "head")
    with empty_engine.begin() as conn:
        assert _has_trgm(conn)
        expected = {k for k, v in SEARCH_INDEXES.items() if v[0] not in DROPPED_TABLES}
        assert _indexes(conn) == expected
        conn.execute(text("INSERT INTO assets (asset_tag, name, category, lifecycle_stage, currency, "
                          "contains_personal_data, source, discovered, created_at, updated_at, tags, attributes) "
                          "VALUES ('HW-1', 'Old laptop', 'hardware', 'in_use', 'GBP', false, 'manual', false, now(), "
                          "now(), '[\"a\"]', '{\"custom\": {\"room\": \"A1\"}, \"details\": {\"cpu\": 4}}')"))
        found = conn.execute(text(f"SELECT asset_tag FROM assets WHERE {search.INDEXED_TEXT['asset']} ILIKE '%a1%'"))
        assert found.scalars().all() == ["HW-1"]
    with empty_engine.begin() as conn:
        command.downgrade(migrate._config(conn), "base")
    with empty_engine.begin() as conn:
        assert not _indexes(conn) and not _has_trgm(conn)


def test_down_keeps_pg_trgm_when_something_else_uses_it(empty_engine):
    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "head")
    with empty_engine.begin() as conn:
        conn.execute(text("CREATE TABLE external_search_hold (label text)"))
        conn.execute(text("CREATE INDEX ix_someone_elses ON external_search_hold USING gin (label gin_trgm_ops)"))
    with empty_engine.begin() as conn:
        command.downgrade(migrate._config(conn), "base")
    with empty_engine.begin() as conn:
        assert not _indexes(conn) and _has_trgm(conn)
        assert conn.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_someone_elses'")).scalar_one()
