"""Check the installed HTTP libraries and isolated incompatible doubles without making requests."""
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from app.connectors.base import ConnectorError, GuardedBackend, HttpClient


@pytest.mark.parametrize("public_only", [True, False])
def test_guard_reaches_new_connections_in_every_pool(public_only):
    with HttpClient() as client:
        mounted = httpx.HTTPTransport()
        client._client._mounts = {"test": mounted, "fallback": None}
        assert client.guard_addresses(public_only) is client
        assert client.guarded
        for transport in (client._client._transport, mounted):
            pool = transport._pool
            backend = pool._network_backend
            assert isinstance(backend, GuardedBackend)
            assert backend.public_only is public_only
            # Building a connection does no I/O. Check that the library uses the
            # installed backend, even if the old attribute still exists.
            connection = pool.create_connection(httpcore.Origin(b"https", b"example.test", 443))
            assert connection._network_backend is backend


class IgnoredWrite:
    @property
    def _network_backend(self):
        return None

    @_network_backend.setter
    def _network_backend(self, value):
        pass


@pytest.mark.parametrize("transport", [SimpleNamespace(), SimpleNamespace(_pool=SimpleNamespace()),
                                       SimpleNamespace(_pool=IgnoredWrite())])
def test_guard_rejects_incompatible_mount_and_closes_client(transport):
    client = HttpClient().guard_addresses()
    transport.close = lambda: None
    client._client._mounts = {"incompatible": transport}
    with pytest.raises(ConnectorError, match="network guard"):
        client.guard_addresses(public_only=True)
    assert not client.guarded
    assert client._client.is_closed


def test_missing_primary_transport_pool_is_a_configuration_error(monkeypatch):
    with HttpClient() as client:
        monkeypatch.setattr(client._client, "_transport", SimpleNamespace(close=lambda: None))
        with pytest.raises(ConnectorError, match="network guard"):
            client.guard_addresses()
        assert not client.guarded


def test_explicit_offline_transport_is_supported():
    with HttpClient() as client:
        client._client.close()
        client._client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
        client.guard_addresses()
