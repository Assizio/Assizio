"""Regression tests for the test-suite speed changes (2.16.1).

- Every app built in a process can be freed: nothing at module level keeps an app alive (FastAPI keeps
  endpoint functions in module-level caches, so an endpoint closing over ``app`` kept each one).
- migrate.upgrade does nothing through Alembic when the database is already at head, and still upgrades
  a fresh database.
- The Jinja bytecode cache is shared by every app in the process, and an edited template is compiled
  again.
"""
from __future__ import annotations

import gc
import weakref

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader

from app import migrate, templating
from app.main import create_app


def _build_and_use(settings) -> weakref.ref:
    """Build an app, serve a few requests through it, dispose it and return only a weak reference."""
    application = create_app(settings)
    client = TestClient(application, follow_redirects=False)
    assert client.get("/healthz").text == "ok"
    assert client.get("/login").status_code == 200
    assert client.get("/assets").status_code == 303  # an authenticated route, through the dependencies
    client.close()
    application.state.engine.dispose()
    return weakref.ref(application)


def test_apps_built_in_a_process_can_be_freed(settings):
    refs = [_build_and_use(settings) for _ in range(3)]
    gc.collect()
    alive = [r for r in refs if r() is not None]
    assert not alive, f"{len(alive)} of 3 apps are still alive after gc.collect()"


def test_upgrade_at_head_runs_no_alembic_command(app, monkeypatch):
    engine = app.state.engine
    assert migrate.current_revision(engine) == migrate._head()

    def refuse(*args, **kwargs):
        raise AssertionError("an Alembic command ran on a database already at head")

    monkeypatch.setattr(migrate.command, "upgrade", refuse)
    monkeypatch.setattr(migrate.command, "stamp", refuse)
    migrate.upgrade(engine)  # must return without touching Alembic
    assert migrate.current_revision(engine) == migrate._head()


def test_upgrade_still_migrates_a_fresh_database(empty_engine, monkeypatch):
    calls: list[str] = []
    real_upgrade = migrate.command.upgrade

    def spy(config, revision, *args, **kwargs):
        calls.append(revision)
        return real_upgrade(config, revision, *args, **kwargs)

    monkeypatch.setattr(migrate.command, "upgrade", spy)
    assert migrate.current_revision(empty_engine) is None
    migrate.upgrade(empty_engine)
    assert calls == ["head"]
    assert migrate.current_revision(empty_engine) == migrate._head()
    assert migrate._head() is not None


def test_every_app_shares_one_bytecode_cache():
    first = templating.build_templates("One").env.bytecode_cache
    second = templating.build_templates("Two").env.bytecode_cache
    assert first is not None
    assert first is second is templating._BYTECODE_CACHE


def test_a_compiled_template_is_reused_by_the_next_app(tmp_path):
    (tmp_path / "page.html").write_text("first {{ value }}")
    cache = templating._BYTECODE_CACHE
    env = Environment(loader=FileSystemLoader(str(tmp_path)), bytecode_cache=cache)
    assert env.get_template("page.html").render(value=1) == "first 1"
    assert cache._store, "rendering did not store compiled bytecode"
    # A second environment (the next app) loads the stored code instead of compiling again.
    compiled: list[str] = []
    env2 = Environment(loader=FileSystemLoader(str(tmp_path)), bytecode_cache=cache)
    original = env2.compile

    def counting(*args, **kwargs):
        compiled.append(args[1] if len(args) > 1 else kwargs.get("name"))
        return original(*args, **kwargs)

    env2.compile = counting  # type: ignore[method-assign]
    assert env2.get_template("page.html").render(value=2) == "first 2"
    assert compiled == []


@pytest.mark.parametrize("edit", ["same length", "longer text"])
def test_an_edited_template_is_compiled_again(tmp_path, edit):
    page = tmp_path / "page.html"
    page.write_text("before {{ value }}")
    cache = templating._BYTECODE_CACHE
    env = Environment(loader=FileSystemLoader(str(tmp_path)), bytecode_cache=cache)
    assert env.get_template("page.html").render(value=1) == "before 1"
    page.write_text("change {{ value }}" if edit == "same length" else "after the edit {{ value }}")
    env2 = Environment(loader=FileSystemLoader(str(tmp_path)), bytecode_cache=cache)
    expected = "change 2" if edit == "same length" else "after the edit 2"
    assert env2.get_template("page.html").render(value=2) == expected
