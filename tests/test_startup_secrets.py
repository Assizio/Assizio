"""Start-up refuses placeholders and guessable first passwords (#1005, Task 2.5): app/config.py and bootstrap.py."""
from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app import migrate, security
from app.config import get_settings, placeholder_names, secret_problems
from app.main import create_app
from app.models import User
from app.platform.services.bootstrap import ensure_bootstrap_admin

EXAMPLE = Path(__file__).resolve().parents[1] / "env.example"
GOOD_PASSWORD = "seven lanterns over the quay"


def _example() -> dict[str, str]:
    """env.example as Docker Compose would read it, its commented-out settings included."""
    values = {}
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        name, found, value = line.removeprefix("# ").partition("=")
        if found and name.isupper() and " " not in name:
            values[name] = value
    return values


@pytest.fixture()
def new_register(make_empty_engine, settings):
    """Settings for a register whose database is empty, and its engine."""
    engine = make_empty_engine()
    return replace(settings, database_url=engine.url.render_as_string(hide_password=False)), engine


def _accounts(engine) -> int:
    with Session(engine) as db:
        return db.query(User).count()


def _refused(settings) -> str:
    with pytest.raises(RuntimeError, match="The register cannot start") as refused:
        create_app(settings)
    return str(refused.value)


@pytest.mark.parametrize("name", sorted(n for n, v in _example().items() if "REPLACE_WITH_" in v))
def test_each_placeholder_in_env_example_stops_the_start(name, new_register, monkeypatch, caplog):
    settings, engine = new_register
    monkeypatch.setenv(name, _example()[name])
    with caplog.at_level(logging.ERROR):
        message = _refused(settings)
    assert name in message and name in caplog.text
    assert _example()[name] not in message + caplog.text  # the setting is named, its value is not
    assert migrate.current_revision(engine) is None  # refused before the database was touched


def test_env_example_with_only_its_secret_key_replaced_creates_no_owner(new_register, monkeypatch):
    """The copied file a person is most likely to start: the first setting changed, the rest left."""
    settings, engine = new_register
    for name, value in _example().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SECRET_KEY", "k" * 64)
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.delenv("ASSIZIO_LICENCE", raising=False)
    message = _refused(get_settings())
    assert "BOOTSTRAP_ADMIN_PASSWORD" in message and "ENCRYPTION_KEY" in message
    assert migrate.current_revision(engine) is None


def test_the_database_password_placeholder_is_found_inside_the_address(settings, monkeypatch):
    url = "postgresql://asset_register:REPLACE_WITH_40_ALNUM_CHARS@db:5432/asset_register"
    monkeypatch.setenv("DATABASE_URL", url)
    message = _refused(replace(settings, database_url=url))
    assert "DATABASE_URL" in message and "APP_DB_PASSWORD" in message and "@db" not in message


@pytest.mark.parametrize("field", ["secret_key", "encryption_key", "bootstrap_admin_password", "problem_intake_key"])
def test_a_placeholder_given_to_the_settings_directly_is_refused(settings, field):
    assert field.upper() in _refused(replace(settings, **{field: "replace_with_" + "x" * 40}))


def test_a_placeholder_is_named_once(settings):
    value = "REPLACE_WITH_FERNET_KEY"
    assert placeholder_names(replace(settings, encryption_key=value), {"ENCRYPTION_KEY": value}) == ["ENCRYPTION_KEY"]
    assert placeholder_names(settings, {"PATH": "/usr/bin"}) == []


@pytest.mark.parametrize("password", ["password1234", "PassWord1234", " 123456789012 ", "qwertyuiopas"])
def test_a_common_first_password_stops_the_start(new_register, password):
    settings, engine = new_register
    message = _refused(replace(settings, bootstrap_admin_password=password))
    assert "BOOTSTRAP_ADMIN_PASSWORD is too common" in message and password.strip() not in message
    assert migrate.current_revision(engine) is None


def test_a_common_password_left_in_the_settings_stops_a_register_that_has_people(app, settings):
    assert "too common" in _refused(replace(settings, bootstrap_admin_password="password1234"))


@pytest.mark.parametrize("password", ["password1234", "REPLACE_WITH_20_CHAR_PASSWORD", "too short", ""])
def test_the_first_owner_is_never_made_with_a_sample_common_or_short_password(new_register, password):
    """Called directly, past the start-up check."""
    settings, engine = new_register
    migrate.upgrade(engine)
    with Session(engine) as db:
        ensure_bootstrap_admin(db, replace(settings, bootstrap_admin_password=password))
    assert _accounts(engine) == 0


def test_a_good_first_password_makes_the_owner(new_register):
    settings, engine = new_register
    settings = replace(settings, bootstrap_admin_password=GOOD_PASSWORD)
    assert secret_problems(settings, {}) == []
    application = create_app(settings)
    application.state.engine.dispose()
    with Session(engine) as db:
        owner = db.query(User).one()
        assert owner.is_owner and security.verify_password(GOOD_PASSWORD, owner.password_hash)


def test_no_first_password_is_fine_once_the_register_has_people(settings):
    assert secret_problems(replace(settings, bootstrap_admin_password=""), {}) == []
