"""PostgreSQL behaviour (1.6.0) and the PostgreSQL-only rule (2.0.0).

Migration tests (fresh install, legacy v1.0, downgrade, drift) are in tests/test_migrations.py.
"""

from __future__ import annotations

from tests.asset_edit import edit_asset
import threading
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DataError

from app.db import DatabaseURLError, make_engine, make_session_factory, normalise_url
from app.models import Asset, Integration, IntegrationRun, TagCounter
from app.register.services.assets import next_asset_tag


def test_postgres_scheme_is_accepted():
    assert normalise_url("postgres://u:p@h/db") == "postgresql://u:p@h/db"
    assert normalise_url(" postgresql://u@h/db ") == "postgresql://u@h/db"


@pytest.mark.parametrize("url, message", [
    ("", "must be set"),
    ("   ", "must be set"),
    ("sqlite:////data/assizio.db", "not sqlite"),
    ("sqlite://", "not sqlite"),
    ("mysql://u:p@h/db", "not mysql"),
    ("not a url at all", "not a valid database address"),
])
def test_anything_but_postgresql_is_refused_without_echoing_the_url(url, message):
    with pytest.raises(DatabaseURLError, match=message) as caught:
        make_engine(url)
    if url.strip():
        assert url.strip() not in str(caught.value)


def test_the_app_refuses_to_start_on_sqlite(settings):
    from app.main import create_app

    with pytest.raises(DatabaseURLError, match="PostgreSQL only"):
        create_app(replace(settings, database_url="sqlite:////tmp/old.db"))


def test_the_suite_really_runs_on_postgresql(app):
    assert app.state.engine.dialect.name == "postgresql"


def test_values_the_database_refuses_are_a_404_or_400_not_a_server_error(app, admin_client):
    """PostgreSQL raises DataError for an id above 2,147,483,647; the app answers 404 for a read."""

    def boom():
        raise DataError("SELECT 1", {}, Exception("integer out of range"))

    app.add_api_route("/test/data-error", boom, methods=["GET", "POST"])
    app.add_api_route("/api/test/data-error", boom, methods=["GET"])
    assert admin_client.get("/test/data-error").status_code == 404
    assert admin_client.post("/test/data-error").status_code == 400
    response = admin_client.get("/api/test/data-error")
    assert response.status_code == 404 and response.json() == {"detail": "Not found"}


@pytest.mark.parametrize("path", [
    "/assets/99999999999", "/assets/99999999999/edit", "/contracts/99999999999", "/api/v1/assets/99999999999",
    "/assets?owner=99999999999", "/admin/classification/99999999999/edit",
])
def test_huge_ids_are_not_found(admin_client, path):
    response = admin_client.get(path)
    assert response.status_code in (200, 400, 404), (path, response.status_code)


def test_huge_owner_id_in_a_form_is_refused_cleanly(admin_client, make_asset):
    asset = make_asset(name="Laptop")
    response = edit_asset(admin_client, f"/assets/{asset.id}/edit", data={
        "csrf_token": admin_client.csrf_token, "name": "Laptop", "category": "hardware",
        "lifecycle_stage": "in_use", "currency": "GBP", "owner_id": "99999999999",
    })
    assert response.status_code in (200, 400)


def test_concurrent_tag_allocation_for_a_new_prefix_gives_distinct_tags(app, db):
    """Two first allocations for a prefix with no counter row: one inserts, the other must not fail."""
    from app.register.services import categories

    categories.add(db, "Lab", "LAB", "", [], "admin@example.test")
    db.commit()
    assert db.get(TagCounter, "LAB") is None
    factory = make_session_factory(app.state.engine)
    barrier = threading.Barrier(2)
    tags: list[str] = []
    errors: list[BaseException] = []

    def allocate() -> None:
        with factory() as session:
            try:
                barrier.wait()
                tag = next_asset_tag(session, "lab")
                session.add(Asset(asset_tag=tag, name=tag, category="lab"))
                session.commit()
                tags.append(tag)
            except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
                errors.append(exc)

    threads = [threading.Thread(target=allocate) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert sorted(tags) == ["LAB-000001", "LAB-000002"]


def test_second_sync_start_waits_and_is_refused(app, db):
    """The row lock taken by the first start makes the second see the running row."""
    from app.connectors.reconcile import execute_sync

    integration = Integration(kind="snow", enabled=True, settings={})
    db.add(integration)
    db.commit()
    factory = make_session_factory(app.state.engine)
    first = factory()
    # Start the first sync's transaction by hand: take the same lock and add a running row.
    first.execute(text("UPDATE integrations SET last_status = last_status WHERE id = :i"), {"i": integration.id})
    running = IntegrationRun(integration_id=integration.id, status="running")
    first.add(running)
    first.flush()
    # 2.14.0: a live sync holds its run lock from before its row is committed (reconcile._hold_run_lock).
    from app.connectors.reconcile import RUN_LOCK_CLASS

    holder = app.state.engine.connect()
    holder.execute(text("SELECT pg_advisory_lock(:c, :o)"), {"c": RUN_LOCK_CLASS, "o": running.id})
    result: list[str] = []

    def second() -> None:
        with factory() as session:
            try:
                execute_sync(session, session.get(Integration, integration.id), object(), "admin@example.test")
                result.append("started")
            except ValueError as exc:
                result.append(str(exc))

    thread = threading.Thread(target=second)
    thread.start()
    thread.join(1.0)
    assert thread.is_alive(), "the second start should be waiting on the first one's lock"
    first.commit()
    first.close()
    thread.join(30)
    holder.close()
    assert result == ["A sync for this connector is already running."]
