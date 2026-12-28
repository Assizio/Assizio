"""A connector that replays records a test hands it, for Core's tests of what ``execute_sync`` does with them (#1010).

The paid on-site collector pushes its records through a connector like this one. Core's tests of reconciliation and the
software catalogue need only the replay.
"""
from __future__ import annotations

from app.connectors.base import Connector


class PushConnector(Connector):
    def __init__(self, kind, devices, software, provides_software, scope=None):
        super().__init__({}, {})
        self.kind = kind
        self.provides_software = provides_software
        self.inventory_feed = provides_software
        self.inventory_complete = provides_software
        self._devices, self._software, self._scope = devices, software, scope

    def scope_seen(self):
        return self._scope

    def test(self):
        return "Records replayed by a test."

    def fetch_devices(self):
        yield from self._devices

    def fetch_software(self):
        yield from self._software
