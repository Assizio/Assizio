"""Schema migrations: fresh install, idempotency, downgrade/re-upgrade, rollback, and model/migration drift."""

from __future__ import annotations

import json

import pytest
from alembic import command
from sqlalchemy import inspect, text

from app import migrate
from app.db import Base

HEAD = "0015"  # 0015_guided_setup_and_discovery: 7-stage setup states, finding triage decisions & first-discovery snapshots


def test_fresh_database_reaches_head_with_no_drift(empty_engine):
    engine = empty_engine
    migrate.upgrade(engine)
    tables = set(inspect(engine).get_table_names())
    assert {"assets", "suppliers", "software_decisions", "software_decision_history", "api_tokens", "alembic_version",
            "categories", "custom_fields", "classification_levels", "app_settings",
            "setup_stage_states", "finding_triage_decisions", "first_discovery_snapshots"} <= tables
    assert "licence_subscriptions" not in tables
    # The reclaim trend is retired. An upgrade must leave its evidence in place this release.
    assert "licence_daily_facts" in tables
    assert "licence_daily_facts" not in Base.metadata.tables
    assert "software_requests" not in tables
    assert "software_reviews" not in tables
    assert "coverage_alerts" not in tables
    assert "coverage_gaps" not in tables
    assert "coverage_alert_exclusions" not in tables
    assert "coverage_alert_people" not in tables
    assert "coverage_alert_teams" not in tables
    assert "suggestion_dismissals" not in tables
    assert migrate.current_revision(engine) == HEAD
    # The ORM models and the migration scripts must describe the same schema.
    assert migrate.pending_model_changes(engine) == []


def test_autogenerate_for_core_leaves_an_extensions_tables_alone(empty_engine):
    """The next Core revision must neither drop nor create what a paid package owns (#1007), present or absent."""
    from alembic.autogenerate import produce_migrations
    from alembic.runtime.migration import MigrationContext

    migrate.upgrade(empty_engine)
    with empty_engine.connect() as conn:
        def proposed():
            context = MigrationContext.configure(conn, opts={"compare_type": True, "include_object": migrate._include_core})
            return produce_migrations(context, Base.metadata).upgrade_ops.as_diffs()

        assert proposed() == []
        conn.execute(text("CREATE TABLE assistant_grants (id integer PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE alembic_version_ee_intelligence (version_num varchar(32))"))
        assert proposed() == []
        conn.execute(text("CREATE TABLE core_leftover (id integer PRIMARY KEY)"))
        assert [(kind, table.name) for kind, table in proposed()] == [("remove_table", "core_leftover")]
    assert "include_object=_include_core" in (migrate.MIGRATIONS_DIR / "env.py").read_text(encoding="utf-8")


def test_upgrade_is_idempotent(empty_engine):
    migrate.upgrade(empty_engine)
    migrate.upgrade(empty_engine)
    assert migrate.current_revision(empty_engine) == HEAD


def test_downgrade_and_upgrade_again(empty_engine):
    migrate.upgrade(empty_engine)
    migrate.downgrade(empty_engine, "base")
    assert migrate.current_revision(empty_engine) is None
    migrate.upgrade(empty_engine)
    assert migrate.current_revision(empty_engine) == HEAD
    assert migrate.pending_model_changes(empty_engine) == []


def test_a_failed_migration_leaves_the_schema_unchanged(empty_engine):
    """PostgreSQL DDL is transactional: an upgrade that fails part-way rolls back completely."""
    def boom(conn):
        command.upgrade(migrate._config(conn), "head")
        raise RuntimeError("stop after the last revision")

    with pytest.raises(RuntimeError, match="stop after"):
        migrate._run_guarded(empty_engine, boom)
    assert migrate.current_revision(empty_engine) is None
    assert inspect(empty_engine).get_table_names() == []


def test_cli_version(make_empty_engine, capsys):
    from app.cli import run_version
    from app.config import Settings

    engine = make_empty_engine()
    settings = Settings(database_url=engine.url.render_as_string(hide_password=False), secret_key="x" * 40)
    assert run_version(settings) == 1  # empty database: not migrated yet
    migrate.upgrade(engine)
    from app.platform import extensions

    for spec in extensions.load().migrations():
        migrate.upgrade_package(engine, spec.migrations_dir, spec.version_table)
    assert run_version(settings) == 0
    assert f"database schema {HEAD}; this build expects {HEAD}" in capsys.readouterr().out


def _stock_takes_at_0001(engine, *, second: bool) -> None:
    """A register at 0001 with stock-takes of every kind the upgrade has to place."""
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0001")
        first = conn.execute(text("SELECT id FROM companies")).scalar_one()
        theirs = first
        if second:
            theirs = conn.execute(text("INSERT INTO companies (name, name_key, created_at) "
                                       "VALUES ('Second', 'second', now()) RETURNING id")).scalar_one()
        for email, company in (("ann@first.test", first), ("bob@second.test", theirs)):
            conn.execute(text("INSERT INTO users (email, display_name, is_active, created_at, company_id) "
                              "VALUES (:email, :email, true, now(), :company)"), {"email": email, "company": company})
        assets = {}
        for name, company in (("ours", first), ("theirs", theirs)):
            assets[name] = conn.execute(text(
                "INSERT INTO assets (asset_tag, name, category, contains_personal_data, lifecycle_stage, currency, "
                "source, discovered, created_at, updated_at, company_id) VALUES (:name, :name, 'hardware', false, "
                "'active', 'GBP', 'manual', false, now(), now(), :company) RETURNING id"),
                {"name": name, "company": company}).scalar_one()
        for name, started, finished, seen in (
            ("own", "Ann@First.test", "", ("ours",)),
            ("empty", "bob@second.test", "bob@second.test", ()),
            ("starter gone", "gone@first.test", "", ("theirs",)),
            ("two finishers", "ann@first.test", "bob@second.test", ("ours",)),
            ("starter moved", "ann@first.test", "", ("theirs",)),
            ("mixed with starter", "ann@first.test", "ann@first.test", ("ours", "theirs")),
            ("nobody knows", "gone@first.test", "", ("ours", "theirs")),
        ):
            ident = conn.execute(text(
                "INSERT INTO stock_takes (location_name, status, started_by, started_at, finished_by) "
                "VALUES (:name, 'open', :started, now(), :finished) RETURNING id"),
                {"name": name, "started": started, "finished": finished}).scalar_one()
            for which in seen:
                conn.execute(text("INSERT INTO stock_take_items (stock_take_id, asset_id, asset_tag, seen_at, seen_by, how) "
                                  "VALUES (:take, :asset, :tag, now(), 'x', 'typed')"),
                             {"take": ident, "asset": assets[which], "tag": which})

        for name, words, owned in (("their notes", "x", "theirs"), ("shared", "x", None), ("empty", "", "ours"),
                                   ("nobody", "x", None)):
            team = conn.execute(text("INSERT INTO teams (name, name_key, source, created_at, notes) "
                                     "VALUES (:name, :name, 'manual', now(), :words) RETURNING id"),
                                {"name": name, "words": words}).scalar_one()
            if owned:
                conn.execute(text("UPDATE assets SET owner_group = :group WHERE name = :name"),
                             {"group": f" {name.upper()} ", "name": owned})
            if name == "shared":
                conn.execute(text("INSERT INTO team_members (team_id, user_id, source, added_at) "
                                  "SELECT :team, id, 'manual', now() FROM users"), {"team": team})
                conn.execute(text("INSERT INTO comments (team_id, author_id, body, created_at, pinned) "
                                  "SELECT :team, id, email, now(), false FROM users "
                                  "UNION ALL SELECT :team, NULL, 'gone', now(), false"), {"team": team})


def _written(engine) -> dict[str, str | None]:
    """Whose each team's notes and each comment became."""
    with engine.connect() as conn:
        return dict(conn.execute(text(
            "SELECT t.name, c.name FROM teams t LEFT JOIN companies c ON c.id = t.notes_company_id "
            "UNION ALL SELECT m.body, c.name FROM comments m LEFT JOIN companies c ON c.id = m.company_id")).all())


def _placed(engine) -> dict[str, str | None]:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT t.location_name, c.name FROM stock_takes t "
                                      "LEFT JOIN companies c ON c.id = t.company_id")).all())


def test_what_is_already_there_joins_a_company_only_when_it_is_certain(empty_engine):
    _stock_takes_at_0001(empty_engine, second=True)
    migrate.upgrade(empty_engine)
    placed = _placed(empty_engine)
    first = placed["own"]
    assert first is not None and first != "Second"
    assert placed == {"own": first, "empty": "Second", "starter gone": "Second", "two finishers": None,
                      "starter moved": None, "mixed with starter": None, "nobody knows": None}
    assert _written(empty_engine) == {"their notes": "Second", "shared": None, "empty": None, "nobody": None,
                                      "ann@first.test": first, "bob@second.test": "Second", "gone": None}


def test_a_register_with_one_company_places_everything(empty_engine):
    _stock_takes_at_0001(empty_engine, second=False)
    migrate.upgrade(empty_engine)
    assert len(_placed(empty_engine)) == 7 and None not in _placed(empty_engine).values()
    written = _written(empty_engine)
    assert written.pop("empty") is None and len(written) == 6 and None not in written.values()


# ------------------------------------------------------------------ 4.0.0 to this build (#1005, Task 2.2)
def _as_400(engine) -> None:
    """The schema 4.0.0 created: today's 0001 without the one default that was added to the file afterwards."""
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0001")
        conn.execute(text("ALTER TABLE api_tokens ALTER COLUMN scopes DROP DEFAULT"))


def _schema(engine) -> dict[str, list[tuple]]:
    """Everything the catalogue says about the schema, defaults included, which the drift check does not compare."""
    queries = {
        "columns": "SELECT table_name, column_name, ordinal_position, column_default, is_nullable, data_type, "
                   "character_maximum_length, numeric_precision, numeric_scale, is_identity "
                   "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 3",
        "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) FROM pg_constraint "
                       "WHERE connamespace = 'public'::regnamespace ORDER BY 1, 2",
        "indexes": "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1, 2",
        "triggers": "SELECT tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) FROM pg_trigger "
                    "WHERE NOT tgisinternal ORDER BY 1, 2",
        "functions": "SELECT proname, prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace "
                     "AND prolang <> (SELECT oid FROM pg_language WHERE lanname = 'c') ORDER BY 1, 2",
        "tables": "SELECT relname, relpersistence FROM pg_class WHERE relnamespace = 'public'::regnamespace "
                  "AND relkind = 'r' ORDER BY 1",
    }
    with engine.connect() as conn:
        return {name: [tuple(row) for row in conn.execute(text(sql))] for name, sql in queries.items()}


_NEW_TOKEN = ("INSERT INTO api_tokens (name, token_sha256, created_by, created_at, is_active, expires_at{column}) "
              "VALUES (:name, :sha, (SELECT min(id) FROM users), now(), true, now() + interval '90 days'{value})")


def _token_scopes(engine) -> dict[str, object]:
    with engine.connect() as conn:
        return {name: scopes for name, scopes in conn.execute(text("SELECT name, scopes FROM api_tokens"))}


def test_a_400_register_ends_with_the_same_schema_as_a_new_one(make_empty_engine):
    new, old = make_empty_engine(), make_empty_engine()
    migrate.upgrade(new)
    _as_400(old)
    assert _schema(old) != _schema(new)  # the comparison notices the missing default
    migrate.upgrade(old)
    assert migrate.current_revision(old) == migrate.current_revision(new) == HEAD
    assert _schema(old) == _schema(new)


def test_the_upgrade_from_400_keeps_every_tokens_permissions(empty_engine):
    _as_400(empty_engine)
    held = {"reads": ["read"], "writes": ["read", "assets:write"], "nothing": []}
    with empty_engine.begin() as conn:
        conn.execute(text("INSERT INTO users (email, display_name, is_active, created_at) "
                          "VALUES ('a@example.test', 'A', true, now())"))
        for name, scopes in held.items():
            conn.execute(text(_NEW_TOKEN.format(column=", scopes", value=", CAST(:scopes AS json)")),
                         {"name": name, "sha": name * 8, "scopes": json.dumps(scopes)})
    migrate.upgrade(empty_engine)
    assert _token_scopes(empty_engine) == held
    with empty_engine.begin() as conn:  # and a row written without scopes may read, no more
        conn.execute(text(_NEW_TOKEN.format(column="", value="")), {"name": "bare", "sha": "b" * 64})
    assert _token_scopes(empty_engine) == {**held, "bare": ["read"]}


# ------------------------------------------------------------------ databases from before 4.0 (#1005, Task 2.3)
def _statements(*statements: str):
    def run(conn) -> None:
        for statement in statements:
            conn.execute(text(statement))
    return run


def _at(revision: str) -> tuple[str, str]:
    return ("CREATE TABLE alembic_version (version_num varchar(32) NOT NULL PRIMARY KEY)",
            f"INSERT INTO alembic_version VALUES ('{revision}')")


_ASSETS = "CREATE TABLE assets (id serial PRIMARY KEY, name text)"
OLD_DATABASES = {
    "v1.0, no revision": _statements(_ASSETS),
    "1.x at its own 0001": _statements(_ASSETS, *_at("0001")),
    "1.x at its own 0002": _statements(_ASSETS, *_at("0002")),  # the same number as this build's newest revision
    "2.38 at 0028": _statements(_ASSETS, "CREATE TABLE licence_subscriptions (id int)", *_at("0028")),
    "3.19 at 0080": _statements(_ASSETS, "CREATE TABLE sign_in_accounts (id int)",
                                "CREATE TABLE licence_subscriptions (id int)", *_at("0080")),
}


@pytest.mark.parametrize("make", OLD_DATABASES.values(), ids=OLD_DATABASES.keys())
def test_a_database_from_before_40_is_refused_and_left_as_it_was(empty_engine, make):
    with empty_engine.begin() as conn:
        make(conn)
        conn.execute(text("INSERT INTO assets (name) VALUES ('Laptop')"))
    before = _schema(empty_engine)
    with pytest.raises(migrate.MigrationError, match="before 4.0") as refused:
        migrate.upgrade(empty_engine)
    assert "nothing was changed" in str(refused.value)
    assert _schema(empty_engine) == before
    with empty_engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM assets")).scalar_one() == "Laptop"


def test_a_database_from_a_newer_version_is_refused_for_what_it_is(empty_engine):
    migrate.upgrade(empty_engine)
    with empty_engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = '0099'"))
    with pytest.raises(migrate.MigrationError, match="newer version") as refused:
        migrate.upgrade(empty_engine)
    assert "0099" in str(refused.value) and "before 4.0" not in str(refused.value)


def test_the_app_does_not_start_on_a_database_from_before_40(make_empty_engine, settings):
    from dataclasses import replace

    from app.main import create_app

    engine = make_empty_engine()
    with engine.begin() as conn:
        OLD_DATABASES["3.19 at 0080"](conn)
    with pytest.raises(migrate.MigrationError, match="before 4.0"):
        create_app(replace(settings, database_url=engine.url.render_as_string(hide_password=False)))


def test_cli_version_does_not_call_an_old_0002_up_to_date(make_empty_engine, capsys):
    from app.cli import run_version
    from app.config import Settings

    engine = make_empty_engine()
    with engine.begin() as conn:
        OLD_DATABASES["1.x at its own 0002"](conn)
    assert run_version(Settings(database_url=engine.url.render_as_string(hide_password=False), secret_key="x" * 40)) == 1
    assert "before 4.0" in capsys.readouterr().out
