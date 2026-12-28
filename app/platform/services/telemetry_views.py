"""Read-only queries behind the support telemetry page (2.51.0, #269; docs/HOSTED-SERVICE-SPEC.md, design call 23).

Each function returns plain values the template prints; nothing here writes. Person codes never leave this module:
the use table counts distinct codes, and no function returns one. Daily totals and today's raw events are combined by
``telemetry_export.rows`` (the same rows the CSV export gives), so the page and the export agree.

- ``use_by_feature``: requests, people (a count), share denied and share error per feature over the period.
- ``errors_by_feature``: unhandled errors per feature and version, newest first, with the stack lines of the newest.
- ``slowest_actions``: median and 95th percentile duration per action, from the raw events of the last 7 days (at
  most ``SLOW_ROW_CAP`` rows are read).
- ``sync_durations``: successful connector runs in the last 30 days, median minutes and the last run per kind.
- ``release_comparison``: error share per feature under the two newest versions present in the data.
- ``warnings``: early warnings raised, newest first, with their numbers and whether the intake has them.
"""
from __future__ import annotations

import math
import re
import statistics
from datetime import datetime, time, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Integration, IntegrationRun, TelemetryError, TelemetryEvent, TelemetryWarning, utcnow
from app.platform.services import telemetry_export
from app.platform.services.telemetry import DAILY_DAYS

PERIODS = (7, 30, 90)
DEFAULT_DAYS = 30
SLOW_DAYS = 7
SLOW_ROW_CAP = 50_000
ERROR_ROW_CAP = 5_000
SYNC_DAYS = 30
WARNING_ROWS = 50
RULE_LABELS = {"error_rate_doubled": "Error rate doubled", "sync_slower": "Sync slower"}


def days_from(raw: str | None) -> int:
    """The period in the query string: 7, 30 or 90; anything else means 30."""
    text = (raw or "").strip()
    return int(text) if text.isdigit() and int(text) in PERIODS else DEFAULT_DAYS


def share(part: int, whole: int) -> str:
    """A share as a percentage with one decimal place; empty when there is nothing to share."""
    return f"{100 * part / whole:.1f}%" if whole else ""


def _since(days: int) -> datetime:
    """Midnight UTC of the first day of the period, the same cut-off the export uses for daily rows."""
    return datetime.combine(utcnow().date() - timedelta(days=days), time.min)


def use_by_feature(db: Session, days: int) -> list[dict]:
    """Per feature over the period: requests, people (distinct person codes, counted), denied and error shares."""
    totals: dict[str, dict[str, int]] = {}
    for row in telemetry_export.rows(db, days):
        item = totals.setdefault(row["feature"], {"requests": 0, "denied": 0, "error": 0})
        item["requests"] += row["count"]
        if row["outcome"] in ("denied", "error"):
            item[row["outcome"]] += row["count"]
    # Raw events hold the whole of a period of 90 days or less (RAW_DAYS), so the distinct count is exact here.
    people = dict(db.query(TelemetryEvent.feature, func.count(func.distinct(TelemetryEvent.person)))
                  .filter(TelemetryEvent.at >= _since(days), TelemetryEvent.person.isnot(None))
                  .group_by(TelemetryEvent.feature).all())
    out: list[dict[str, Any]] = [
        {"feature": feature, "requests": item["requests"], "people": int(people.get(feature, 0)),
         "share_denied": share(item["denied"], item["requests"]),
         "share_error": share(item["error"], item["requests"])}
        for feature, item in totals.items() if item["requests"]]
    out.sort(key=lambda r: (-r["requests"], r["feature"]))
    return out


def errors_by_feature(db: Session, days: int) -> list[dict]:
    """Unhandled errors grouped by feature, version and exception type, newest first, with the newest stack."""
    rows = (db.query(TelemetryError).filter(TelemetryError.at >= _since(days))
            .order_by(TelemetryError.at.desc(), TelemetryError.id.desc()).limit(ERROR_ROW_CAP).all())
    groups: dict[tuple[str, str, str], dict] = {}
    for row in rows:  # newest first, so the first row of a group is its newest
        key = (row.feature, row.version, row.error_type)
        if key not in groups:
            groups[key] = {"feature": row.feature, "version": row.version, "error_type": row.error_type,
                           "count": 0, "newest": row.at, "stack": [str(line) for line in (row.stack or [])]}
        groups[key]["count"] += 1
    return list(groups.values())


def percentile(values: list[int], fraction: float) -> int:
    """The nearest-rank percentile of a list of numbers (0 for an empty list)."""
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def slowest_actions(db: Session) -> list[dict]:
    """Per action over the last 7 days: count, median and 95th percentile duration in milliseconds, slowest first."""
    since = utcnow() - timedelta(days=SLOW_DAYS)
    rows = (db.query(TelemetryEvent.action, TelemetryEvent.duration_ms).filter(TelemetryEvent.at >= since)
            .order_by(TelemetryEvent.at.desc()).limit(SLOW_ROW_CAP).all())
    durations: dict[str, list[int]] = {}
    for action, ms in rows:
        durations.setdefault(action, []).append(int(ms or 0))
    out: list[dict[str, Any]] = [
        {"action": action, "count": len(values), "median_ms": int(round(statistics.median(values))),
         "p95_ms": percentile(values, 0.95)} for action, values in durations.items()]
    out.sort(key=lambda r: (-r["p95_ms"], r["action"]))
    return out


def sync_durations(db: Session) -> list[dict]:
    """Per connector kind: successful runs in the last 30 days, median minutes and the last run."""
    since = utcnow() - timedelta(days=SYNC_DAYS)
    rows = (db.query(Integration.kind, IntegrationRun.started_at, IntegrationRun.finished_at)
            .join(Integration, Integration.id == IntegrationRun.integration_id)
            .filter(IntegrationRun.status == "ok", IntegrationRun.finished_at.isnot(None),
                    IntegrationRun.started_at >= since).all())
    minutes: dict[str, list[float]] = {}
    last: dict[str, datetime] = {}
    for kind, started, finished in rows:
        if finished is None or started is None:
            continue
        minutes.setdefault(kind, []).append((finished - started).total_seconds() / 60)
        if kind not in last or started > last[kind]:
            last[kind] = started
    out: list[dict[str, Any]] = [
        {"kind": kind, "runs": len(values), "median_minutes": f"{statistics.median(values):.1f}",
         "last_run": last[kind]} for kind, values in minutes.items()]
    out.sort(key=lambda r: r["kind"])
    return out


def version_key(version: str) -> tuple[int, ...]:
    """Release numbers compare part by part, so 2.51.0 is newer than 2.9.0."""
    return tuple(int(part) if part.isdigit() else 0 for part in re.split(r"[.+\-]", version))


def release_comparison(db: Session) -> dict:
    """Error share per feature under the two newest versions in the data (all the data kept, daily and raw)."""
    rows = telemetry_export.rows(db, DAILY_DAYS)
    versions = sorted({row["version"] for row in rows}, key=version_key, reverse=True)
    newest = versions[0] if versions else None
    previous = versions[1] if len(versions) > 1 else None
    tally: dict[tuple[str, str], dict[str, int]] = {}
    for row in rows:
        item = tally.setdefault((row["feature"], row["version"]), {"requests": 0, "errors": 0})
        item["requests"] += row["count"]
        if row["outcome"] == "error":
            item["errors"] += row["count"]
    features = sorted({feature for feature, _version in tally})
    table = []
    for feature in features:
        now_item = tally.get((feature, newest), {"requests": 0, "errors": 0}) if newest else {"requests": 0, "errors": 0}
        old_item = tally.get((feature, previous), {"requests": 0, "errors": 0}) if previous else {"requests": 0, "errors": 0}
        if not now_item["requests"] and not old_item["requests"]:
            continue
        table.append({"feature": feature,
                      "new_share": share(now_item["errors"], now_item["requests"]),
                      "new_requests": now_item["requests"],
                      "old_share": share(old_item["errors"], old_item["requests"]),
                      "old_requests": old_item["requests"]})
    return {"newest": newest, "previous": previous, "rows": table}


def warnings(db: Session) -> list[dict]:
    """The latest early warnings, newest first: rule, subject, week, numbers as key and value pairs, and sent or not."""
    out = []
    rows = (db.query(TelemetryWarning).order_by(TelemetryWarning.raised_at.desc(), TelemetryWarning.id.desc())
            .limit(WARNING_ROWS).all())
    for row in rows:
        rule, _, subject = (row.rule or "").partition(":")
        notice = row.numbers if isinstance(row.numbers, dict) else {}
        raw_numbers = notice.get("numbers")
        numbers: dict[str, Any] = raw_numbers if isinstance(raw_numbers, dict) else {}
        out.append({"rule": RULE_LABELS.get(rule, rule), "subject": subject, "week": row.week,
                    "numbers": [f"{key}: {numbers[key]}" for key in sorted(numbers)],
                    "sent": row.sent_at is not None})
    return out
