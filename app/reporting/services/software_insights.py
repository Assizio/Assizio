"""Installed software usage by product and device, retaining each source window (#233)."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from app.register.services import saas_catalogue
from app.reporting.services.coverage_dates import stamp


@dataclass(frozen=True)
class Candidate:
    product: str
    asset_id: int
    source: str
    integration_id: int
    record_id: str
    metric: str
    unit: str
    window_start: datetime
    window_end: datetime


def installations(items):
    """Never collapse telemetry across devices or infer activity from inventory."""
    for product in items:
        devices = {}
        activity = defaultdict(list)
        for row in product.rows:
            if isinstance(row, saas_catalogue.ActivityRow):
                if row.detail.kind == "activity":
                    activity[row.asset_id].append(row.detail)
            else:
                devices[row.asset_id] = row.tag
        for ident, tag in sorted(devices.items()):
            measurements = sorted(activity[ident], key=lambda m: (m.window_end, m.integration_id, m.record_id))
            yield product, ident, tag, measurements


def candidates(db, scope):
    """08A owns registration. Only explicit zeroes on a device without contrary evidence."""
    result = []
    for product, ident, _, periods in installations(saas_catalogue.products(db, scope, {})):
        if any(m.value != 0 or m.last_activity is not None for m in periods):
            continue
        for m in periods:
            result.append(Candidate(product.key, ident, m.source, m.integration_id, m.record_id,
                                    m.metric, m.unit, m.window_start, m.window_end))
    return tuple(result)


def results(items, params):
    for product, ident, tag, periods in installations(items):
        href = "/software/" + product.key + "?" + urlencode({**params, "asset_id": ident})
        for m in periods or [None]:
            yield dict(title=product.title, device=tag, asset_id=ident, product=product.key, href=href,
                       status=("Usage unknown" if not m else "Measured usage" if m.measured else "Zero reported"),
                       source=m.source if m else "", metric=m.metric if m else "", unit=m.unit if m else "",
                       value=m.value if m else "", start=stamp(m.window_start) if m else "",
                       end=stamp(m.window_end) if m else "", last=stamp(m.last_activity) if m else "")
