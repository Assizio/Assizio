"""Guard an opted-in connector's secondary evidence inside the existing sync transaction.

The registry names an attribute on one connector instance. Read it immediately after
materialising devices. Only the typed evidence crosses the optional extension boundary.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.connectors import registry
from app.connectors.base import Connector, ConnectorError, DiscoveredDevice
from app.models import Integration, IntegrationRun, utcnow
from app.platform import extensions
from app.platform.services import entitlements


@dataclass(frozen=True, slots=True)
class Pending:
    attr: str
    integration_id: int
    company_id: int
    kind: str
    run_id: int
    settings: dict
    sealed: str = field(repr=False)

    def capture(self, connector: Connector) -> object:
        batch = getattr(connector, self.attr, None)
        notes = getattr(batch, "notes", None)
        if (not isinstance(getattr(batch, "partial", None), bool)
                or not isinstance(notes, tuple) or not all(isinstance(note, str) for note in notes)):
            raise ConnectorError("The connector did not finish its evidence snapshot.")
        return batch


def _require_writer(kind: str) -> None:
    if not entitlements.active_can_write(entitlements.connector_entitlement(kind)):
        raise ConnectorError("This connector is unavailable for writes.")


def begin(integration: Integration, connector: Connector, run_id: int | None) -> Pending | None:
    attr = registry.snapshot_attr(integration.kind)
    if not attr:
        return None
    _require_writer(integration.kind)
    if (not run_id or not integration.id or not integration.company_id or not integration.secrets_encrypted
            or integration.collector_id is not None or connector.kind != integration.kind
            or connector.settings != (integration.settings or {})
            or not registry.is_active(integration.kind, integration.settings, integration.enabled,
                                      bool(integration.secrets_encrypted))):
        raise ConnectorError("A current run and an enabled, configured connection are required.")
    # Reused adapters must publish a fresh instance attribute on every completed fetch.
    setattr(connector, attr, None)
    return Pending(attr, integration.id, integration.company_id, integration.kind, run_id,
                   deepcopy(integration.settings or {}), integration.secrets_encrypted)


def _lock_connection(db: Session, ident: int, company_id: int, kind: str) -> Integration | None:
    return (db.query(Integration)
            .filter_by(id=ident, company_id=company_id, kind=kind)
            .with_for_update().populate_existing().one_or_none())


def _latest(db: Session, integration_id: int) -> IntegrationRun | None:
    return (db.query(IntegrationRun).filter_by(integration_id=integration_id)
            .order_by(IntegrationRun.id.desc()).with_for_update().populate_existing().first())


def apply_locked(db: Session, pending: Pending, batch: object, devices: list[DiscoveredDevice], actor: str) -> None:
    """Called after the transaction advisory lock. No network, commits or independent sessions here."""
    _require_writer(pending.kind)
    row = _lock_connection(db, pending.integration_id, pending.company_id, pending.kind)
    if (row is None or not row.enabled or row.collector_id is not None
            or (row.settings or {}) != pending.settings or row.secrets_encrypted != pending.sealed):
        raise ConnectorError("The connection changed during this sync. Start a new sync.")
    run = _latest(db, row.id)
    if run is None or run.id != pending.run_id or run.status != "running" or run.finished_at is not None:
        raise ConnectorError("A newer run or a completed run prevents this sync from applying.")
    apply = extensions.load().capability("connectors.apply_snapshot")
    if not callable(apply):
        raise ConnectorError("The connector's evidence service is unavailable.")
    apply(db, row, batch, devices=devices, run_id=run.id, actor=actor)


def current_failure(db: Session, ident: int, company_id: int, kind: str, run_id: int) -> bool:
    """A stale exception must never overwrite another company's or a newer run's status."""
    if _lock_connection(db, ident, company_id, kind) is None:
        return False
    run = _latest(db, ident)
    if run and run.id == run_id:
        return run.status == "running" and run.finished_at is None
    # Close only the superseded row without changing the connection or notifying on its successor.
    old = (db.query(IntegrationRun).filter_by(id=run_id, integration_id=ident,
                                               status="running", finished_at=None)
           .with_for_update().populate_existing().one_or_none())
    if old is not None:
        old.status, old.finished_at, old.error = "error", utcnow(), "Superseded by another sync."
    return False
