"""Core helpers for tests, shared with ee/tests/test_collector_foundation.py."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from app.connectors.base import DiscoveredDevice
from app.models import Company, Integration


# ------------------------------------------------------------------ helpers
def _company(db, name=None) -> Company:
    if name is None:
        return db.execute(select(Company).order_by(Company.id)).scalars().first()
    row = Company(name=name, name_key=name.lower())
    db.add(row)
    db.flush()
    return row


def _connection(db, kind="vcenter", company=None, collector=None, name=None) -> Integration:
    row = Integration(kind=kind, enabled=True, settings={"retire_missing": "no"},
                      name=name or f"{kind} {db.query(Integration).count() + 1}")
    if company is not None:
        row.company_id = company.id
    if collector is not None:
        row.collector_id = collector.id
    db.add(row)
    db.flush()
    return row


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _device(n, **change) -> DiscoveredDevice:
    values = dict(source="vcenter", external_id=f"vm-{n}", hostname=f"host{n}", serial_number=f"SER{n}",
                  mac_addresses=[f"00:50:56:00:00:{n:02x}"], ip_addresses=[f"10.0.0.{n}"],
                  manufacturer="VMware, Inc.", model="VMware Virtual Platform", os_name="Windows Server",
                  os_version="2022", last_seen=dt.datetime(2026, 12, 4, 9, 30), is_virtual=True,
                  extra={"host": "esx-1", "power": "on"})
    values.update(change)
    return DiscoveredDevice(**values)
