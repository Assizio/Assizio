"""tests/conftest.py drops the template database it allocated, whatever goes wrong while preparing it (#737)."""
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from app import migrate
from app.platform.services import bootstrap
from tests import conftest


@pytest.fixture
def server():
    """Names on the test server that belong to this process. Other runs share the server and come and go."""
    engine = create_engine(make_url(conftest.TEST_DATABASE_URL), isolation_level="AUTOCOMMIT")

    def names() -> set[str]:
        with engine.connect() as conn:
            return set(conn.scalars(text("SELECT datname FROM pg_database WHERE datname LIKE :mine"),
                                    dict(mine=f"areg_test_template_{conftest.os.getpid()}%")))

    yield engine, names
    engine.dispose()


class Broken(Exception):
    pass


def fail(*args, **kwargs):
    raise Broken("preparation failed")


def unreachable(self):
    raise OSError("server gone")


@pytest.mark.parametrize("module,step", [(migrate, "upgrade"), (bootstrap, "ensure_bootstrap_admin")])
def test_a_failed_preparation_leaves_no_database_and_keeps_its_error(server, monkeypatch, module, step):
    _, names = server
    before = names()
    during = []
    monkeypatch.setattr(module, step, lambda *a, **kw: (during.append(names()), fail()))
    if step == "ensure_bootstrap_admin":
        for earlier in ("upgrade", "upgrade_package"):  # the steps before it are not what fails here
            monkeypatch.setattr(migrate, earlier, lambda *a, **kw: None)
    with pytest.raises(Broken, match="preparation failed"):
        with conftest.template_database():
            pytest.fail("the template must not be handed out")
    assert len(during[0] - before) == 1, "the database was allocated before the failure"
    assert names() == before


def test_normal_use_and_a_failure_while_in_use_both_drop_the_database(server):
    _, names = server
    before = names()
    with conftest.template_database(prepare=lambda engine: None) as made:
        assert names() - before == {made["template"]}
    assert names() == before
    with pytest.raises(Broken), conftest.template_database(prepare=lambda engine: None):
        fail()
    assert names() == before


def test_an_older_database_named_after_this_process_is_left_alone(server):
    engine, names = server
    older = f"areg_test_template_{conftest.os.getpid()}"
    with engine.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{older}"'))
    try:
        with pytest.raises(Broken), conftest.template_database(prepare=fail):
            pass
        assert older in names()
    finally:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE "{older}"'))


def test_a_failed_cleanup_does_not_replace_the_original_error(server, monkeypatch):
    engine, names = server
    before = names()

    def prepare(_engine):
        # Every later connection fails, the one that would drop the database included.
        monkeypatch.setattr(Engine, "connect", unreachable)
        fail()

    try:
        with pytest.raises(Broken) as caught, conftest.template_database(prepare=prepare):
            pass
        assert "could not be dropped: OSError" in caught.value.__notes__[0]
    finally:
        monkeypatch.undo()
        for name in names() - before:
            with engine.connect() as conn:
                conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    assert names() == before
