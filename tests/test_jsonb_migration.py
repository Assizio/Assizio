"""Tests for PostgreSQL JSON -> JSONB migration and GIN indexes (#158)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic import command
from sqlalchemy import JSON, text
from sqlalchemy.dialects.postgresql import JSONB

import app.models  # noqa: F401
from app import migrate
from app.db import Base

ROOT = Path(__file__).resolve().parents[1]
_spec_0004 = importlib.util.spec_from_file_location("m0004", ROOT / "app/migrations/versions/0004_jsonb_columns.py")
assert _spec_0004 is not None and _spec_0004.loader is not None
_m0004 = importlib.util.module_from_spec(_spec_0004)
_spec_0004.loader.exec_module(_m0004)


def test_every_core_flexible_model_column_is_jsonb_except_audit_events_changes():
    remaining_json = []
    for tname, table in sorted(Base.metadata.tables.items()):
        if tname in migrate.MOVED_TO_EXTENSIONS:
            continue
        for col in table.columns:
            if isinstance(col.type, JSON) and not isinstance(col.type, JSONB):
                remaining_json.append((tname, col.name))
    assert remaining_json == [("audit_events", "changes")]


def test_jsonb_migration_preserves_live_rows_adds_gin_indexes_and_downgrades_cleanly(empty_engine):
    # Upgrade to 0003 first and seed SQL NULL, JSON 'null', populated objects/arrays, and api_tokens rows.
    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0003")
    with empty_engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO assets (asset_tag, name, category, lifecycle_stage, currency, contains_personal_data, "
            "source, discovered, created_at, updated_at, tags, attributes) VALUES "
            "('J-1', 'Populated', 'hardware', 'in_use', 'GBP', false, 'manual', false, now(), now(), "
            "'[\"alpha\", \"beta\"]', '{\"custom\": {\"room\": \"A1\"}}'), "
            "('J-2', 'Nulls', 'hardware', 'in_use', 'GBP', false, 'manual', false, now(), now(), NULL, 'null'::json)"
        ))
        conn.execute(text(
            "INSERT INTO users (email, display_name, is_active, created_at) "
            "VALUES ('tok@example.test', 'Token User', true, now())"
        ))
        uid = conn.execute(text("SELECT id FROM users WHERE email = 'tok@example.test'")).scalar_one()
        conn.execute(text(
            "INSERT INTO api_tokens (name, token_sha256, created_by, created_at, is_active, expires_at) "
            "VALUES ('pre-upgrade', :h, :uid, now(), true, now() + interval '30 days')"
        ), {"h": "a" * 64, "uid": uid})

    # Upgrade to 0004 first to verify every column 0004 converts, then to head (which drops Wave 10 tables in 0008).
    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0004")
        types_0004 = {
            (row[0], row[1]): row[2]
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            ).all()
        }
        for table, column, _nullable in _m0004.JSONB_COLUMNS:
            assert types_0004[(table, column)] == "jsonb", f"{table}.{column} expected jsonb at 0004"

    with empty_engine.begin() as conn:
        command.upgrade(migrate._config(conn), "head")

    assert migrate.pending_model_changes(empty_engine) == []

    with empty_engine.begin() as conn:
        types = {
            (row[0], row[1]): row[2]
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            ).all()
        }
        present_tables = {tbl for tbl, _col in types}
        for table, column, _nullable in _m0004.JSONB_COLUMNS:
            if table in present_tables:
                assert types[(table, column)] == "jsonb", f"{table}.{column} expected jsonb, got {types[(table, column)]}"
        assert types[("audit_events", "changes")] == "json"

        # Verify api_tokens.scopes server_default works when inserting a row omitting scopes.
        default_up = conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'api_tokens' AND column_name = 'scopes'"
            )
        ).scalar_one()
        assert "::jsonb" in default_up
        uid = conn.execute(text("SELECT id FROM users WHERE email = 'tok@example.test'")).scalar_one()
        conn.execute(text(
            "INSERT INTO api_tokens (name, token_sha256, created_by, created_at, is_active, expires_at) "
            "VALUES ('post-upgrade', :h, :uid, now(), true, now() + interval '30 days')"
        ), {"h": "b" * 64, "uid": uid})
        scopes = dict(conn.execute(text("SELECT name, scopes FROM api_tokens")).all())
        assert scopes == {"pre-upgrade": ["read"], "post-upgrade": ["read"]}

        # Verify live asset rows survived conversion intact.
        rows = dict(conn.execute(text("SELECT asset_tag, attributes FROM assets")).all())
        assert rows["J-1"] == {"custom": {"room": "A1"}}
        assert rows["J-2"] is None

        gin_indexes = {
            row[0]
            for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND indexdef LIKE '%USING gin%'")
            ).all()
        }
        for idx_name, _table, _column, _opclass in _m0004.GIN_INDEXES:
            assert idx_name in gin_indexes, f"missing GIN index {idx_name}"

        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            conn.execute(
                text("EXPLAIN SELECT id FROM assets WHERE attributes @> '{\"custom\": {\"room\": \"A1\"}}'::jsonb")
            ).scalars().all()
        )
        assert "ix_assets_attributes_gin" in plan

    # Downgrade to 0003 restores json columns, json default on api_tokens.scopes, and 0001 search indexes cleanly.
    with empty_engine.begin() as conn:
        command.downgrade(migrate._config(conn), "0003")
    with empty_engine.begin() as conn:
        types_down = {
            (row[0], row[1]): row[2]
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public'"
                )
            ).all()
        }
        for table, column, _nullable in _m0004.JSONB_COLUMNS:
            assert types_down[(table, column)] == "json", f"{table}.{column} did not revert to json"
        default_down = conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'api_tokens' AND column_name = 'scopes'"
            )
        ).scalar_one()
        assert "::json" in default_down and "::jsonb" not in default_down
