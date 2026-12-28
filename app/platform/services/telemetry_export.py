"""Telemetry export for our own analysis (2.51.0, #269): daily totals per feature, action, role, outcome and version, as
CSV or JSON. Only the identifiers and numbers the tables hold; today's raw events are added as today's totals, so an
export taken now and one taken after the nightly roll-up agree. The person ids never leave: only a count of people."""
from __future__ import annotations

import csv
import io
import json
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import TelemetryDaily, TelemetryEvent, utcnow

COLUMNS = ("day", "feature", "action", "role", "outcome", "version", "count", "total_ms", "max_ms", "people")


def rows(db: Session, days: int) -> list[dict]:
    since = utcnow().date() - timedelta(days=days)
    out = [{"day": r.day.isoformat(), "feature": r.feature, "action": r.action, "role": r.role, "outcome": r.outcome,
            "version": r.version, "count": r.count, "total_ms": int(r.total_ms), "max_ms": r.max_ms, "people": r.people}
           for r in db.query(TelemetryDaily).filter(TelemetryDaily.day >= since).order_by(TelemetryDaily.day).all()]
    day = func.date(TelemetryEvent.at)
    for d, feature, action, role, outcome, version, count, total, peak, people in (
            db.query(day, TelemetryEvent.feature, TelemetryEvent.action, TelemetryEvent.role, TelemetryEvent.outcome,
                     TelemetryEvent.version, func.count(), func.coalesce(func.sum(TelemetryEvent.duration_ms), 0),
                     func.coalesce(func.max(TelemetryEvent.duration_ms), 0),
                     func.count(func.distinct(TelemetryEvent.person)))
            .filter(day >= since)
            .group_by(day, TelemetryEvent.feature, TelemetryEvent.action, TelemetryEvent.role, TelemetryEvent.outcome,
                      TelemetryEvent.version).order_by(day).all()):
        out.append({"day": d.isoformat(), "feature": feature, "action": action, "role": role, "outcome": outcome,
                    "version": version, "count": int(count), "total_ms": int(total), "max_ms": int(peak),
                    "people": int(people)})
    return out


def export(db: Session, fmt: str, days: int) -> str:
    data = rows(db, days)
    if fmt == "json":
        return json.dumps(data, indent=1) + "\n"
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(data)  # identifiers and numbers only, so no cell can start a formula
    return buffer.getvalue()
