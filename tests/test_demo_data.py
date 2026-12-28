"""``python -m app.cli demo-data load`` (3.11.0; app/platform/services/demo_data.py, demo_org.py, demo_backend.py).

The demo organisation loads into an empty register through the register's own imports and syncs; it refuses a register
that already holds anything; its story reaches the governance inbox, saved lenses, trends and the Explorer (across
on-prem, Azure cloud, observed connections and business services); every major page renders cleanly; and its
connections replay the demo on "Sync now" and "Import now" instead of calling a vendor, while a real register's client
is untouched.

Core's tests. Those that need ee/ are in ee/tests/test_demo_data.py.
"""

from __future__ import annotations

import pytest

from app import cli
from app.connectors.base import HttpClient
from app.models import User
from app.platform.services import demo_data, demo_org


@pytest.fixture()
def loaded(app, db, capsys):
    assert cli.main(["demo-data", "load"], app=app) == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert out.startswith("demo-data: loaded ")
    return out


def test_a_register_that_holds_anything_is_refused(app, db, make_asset, capsys):
    make_asset(name="Somebody's laptop")
    assert cli.main(["demo-data", "load"], app=app) == 1
    assert "not empty" in capsys.readouterr().out
    assert db.query(User).filter(User.email.like(f"%@{demo_org.DOMAIN}")).count() == 0
    with pytest.raises(demo_data.DemoError, match="assets"):
        demo_data.load(app)


def test_import_now_reads_the_demo_tenant_and_a_real_register_gets_a_real_client(app, db, loaded):
    from app.m365.services import licences

    factory = app.state.entra_client_factory
    result = licences.import_licences(db, app.state.settings.encryption_key, "test", client_factory=factory)
    db.commit()
    assert result.ok, result.message
    from app.register.services import teams

    teams.save_directory(db, app.state.settings.encryption_key, {"tenant_id": "11111111-2222-3333-4444-555555555555",
                                                                 "client_id": demo_org.CLIENT_ID,
                                                                 "client_secret": "x"}, "test")
    db.commit()
    client = factory()
    try:
        assert type(client) is HttpClient and not isinstance(client._client._transport, __import__("httpx").MockTransport)
    finally:
        client.close()


def test_the_demo_is_the_same_every_time():
    first, second = demo_org.build(demo_org.date(2026, 12, 10)), demo_org.build(demo_org.date(2026, 12, 10))
    assert [(d.key, d.serial, d.hostname) for d in first.devices] == [(d.key, d.serial, d.hostname)
                                                                     for d in second.devices]
    assert len({d.serial for d in first.devices}) == len(first.devices)  # serials are unique
    assert all(p.email.endswith(f"@{demo_org.DOMAIN}") or p.guest for p in first.people)
