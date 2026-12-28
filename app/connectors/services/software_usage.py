"""Measured software activity. Keep each source window and never add distinct-user counts."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Iterable

from app.connectors.services import software_catalogue
from app.connectors.services.saas_evidence import EvidenceSet, OperatorEvidence
from app.connectors.services.saas_identity import readable


def product_evidence(db, scope, evidence: EvidenceSet, *, product, delivery, kind=None):
    """Retain installation and refresh dates as inventory context, outside all measured figures."""
    if kind not in (None, "installation", "assignment", "network", "configuration", "activity"):
        raise ValueError("Choose a supported evidence type.")
    if not readable(scope) or not product:
        return
    if delivery == "installed" and kind in (None, "installation"):
        for item in software_catalogue.evidence(db, scope):
            if item.product != product:
                continue
            obs = item.observation
            yield OperatorEvidence(company_id=scope.company, supplier_id=None, product=product, title=obs.title,
                                   tenant_id=None, workspace_id=None, asset_id=item.asset_id,
                                   source=f"Inventory connection {obs.integration_id}", kind="installation",
                                   delivery="installed", observed_at=obs.observed_at, imported_at=obs.imported_at,
                                   integration_id=obs.integration_id, record_id=str(obs.id), confidence="unknown")
    for row in evidence.evidence(db, scope, delivery=delivery):
        if row.product == product and (kind is None or row.kind == kind):
            yield row


@dataclass(frozen=True)
class Measurement:
    source: str
    integration_id: int
    record_id: str
    metric: str
    unit: str
    value: int
    window_start: datetime
    window_end: datetime
    last_activity: datetime | None
    asset_id: int | None
    overlaps: bool


@dataclass(frozen=True)
class Usage:
    status: str
    measurements: tuple[Measurement, ...]


def usage(rows: Iterable[OperatorEvidence]) -> Usage:
    """Summarise one visible product. An overlap marks both reports, even across different connections."""
    events = []
    product = None
    for row in rows:
        if row.product is None:
            continue
        if product is None:
            product = row.company_id, row.product
        if product != (row.company_id, row.product):
            raise ValueError("Select a single company and product.")
        if row.kind == "activity":
            events.append(row)
    if not events:
        return Usage("Usage unknown", ())
    events.sort(key=lambda r: (r.metric, r.unit, r.window_start, r.window_end, r.integration_id, r.record_id))
    # In start order, the furthest earlier end and the next start cover all possible intersections.
    measurements = []
    end = previous = None
    for i, event in enumerate(events):
        key = event.metric, event.unit
        if key != previous:
            end = None
        following = events[i + 1] if i + 1 < len(events) else None
        overlap = ((end is not None and event.window_start < end) or
                   (following is not None and key == (following.metric, following.unit)
                    and following.window_start < event.window_end))
        measurements.append(Measurement(event.source, event.integration_id, event.record_id, *key, event.value,
                                        event.window_start, event.window_end, event.last_activity, event.asset_id,
                                        overlap))
        end = max(end, event.window_end) if end else event.window_end
        previous = key
    status = "Measured usage" if any(r.measured for r in events) else "Zero reported in measured periods"
    return Usage(status, tuple(measurements))


@dataclass(frozen=True)
class Report:
    rows: tuple[OperatorEvidence, ...]
    usage: Usage
    assets: frozenset[int]
    overlaps: frozenset[tuple[int, str]]

    def export_rows(self):
        """Project exactly the displayed metadata. The export adapter owns file formatting."""
        for row in self.rows:
            yield {**asdict(row), "overlap": (row.integration_id, row.record_id) in self.overlaps}


def report(db, scope, evidence, *, product, delivery, kind=None, purpose=None, ai=None, search=""):
    """Build a single product view from the permitted evidence before deriving any counts."""
    needle = search.strip().casefold()
    visible = product_evidence(db, scope, evidence, product=product, delivery=delivery, kind=kind)
    rows = tuple(r for r in visible if (purpose is None or r.purpose == purpose)
                 and (ai is None or r.ai == ai)
                 and (not needle or any(needle in (v or "").casefold() for v in
                                        (r.title, r.source, r.tenant_id, r.workspace_id, r.configured_name))))
    figures = usage(rows)
    overlaps = frozenset((m.integration_id, m.record_id) for m in figures.measurements if m.overlaps)
    return Report(rows, figures, frozenset(r.asset_id for r in rows if r.asset_id is not None), overlaps)
