"""Early warning of problems from telemetry (2.51.0, #269; docs/HOSTED-SERVICE-SPEC.md, design calls 25 to 27).

``python -m app.cli telemetry-warnings`` (daily) checks the rules below. A rule that fires is stored once per rule,
subject and ISO week (``telemetry_warnings``) and sent to the problem-report intake (``PROBLEM_INTAKE_URL``,
``PROBLEM_INTAKE_KEY``, 2.36.0), which opens an issue labelled triage in our inbox. The notice holds only the rule's
id, the subject (a feature id from the catalogue or a connector kind), the app version, the week and numbers (counts,
rates and milliseconds): never customer data. At most one notice per rule and subject per week, whatever happens.

Rules:
- ``error_rate_doubled``: a feature's share of requests ending in an error under this version is at least twice its
  share under the previous version, with at least 5 errors and 50 requests under this version.
- ``sync_slower``: a connector kind's median successful sync in the last day is at least 10% slower than its median
  over the 14 days before, with at least 5 runs in those 14 days.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import __version__
from app.models import IntegrationRun, Integration, TelemetryEvent, TelemetryWarning, utcnow

SEND_TIMEOUT = 10.0
MIN_ERRORS = 5
MIN_REQUESTS = 50
SLOWER = 1.10
MIN_BASELINE_RUNS = 5
NUMBER_KEYS = frozenset({"errors", "requests", "rate", "previous_errors", "previous_requests", "previous_rate",
                         "median_ms", "baseline_median_ms", "runs", "baseline_runs", "ratio"})


@dataclass(frozen=True)
class Finding:
    rule: str
    subject: str
    numbers: dict[str, float | int]

    @property
    def key(self) -> str:
        return f"{self.rule}:{self.subject}"


def week_of(now: datetime) -> str:
    year, week, _ = now.isocalendar()
    return f"{year}-W{week:02d}"


def _rates(db: Session, version: str) -> dict[str, tuple[int, int]]:
    errors = func.sum(case((TelemetryEvent.outcome == "error", 1), else_=0))
    return {feature: (int(total), int(err or 0)) for feature, total, err in
            db.query(TelemetryEvent.feature, func.count(), errors).filter(TelemetryEvent.version == version)
            .group_by(TelemetryEvent.feature).all()}


def error_rate_findings(db: Session, version: str = __version__) -> list[Finding]:
    previous = (db.query(TelemetryEvent.version).filter(TelemetryEvent.version != version)
                .group_by(TelemetryEvent.version).order_by(func.max(TelemetryEvent.at).desc()).limit(1).scalar())
    if previous is None:
        return []
    now_rates, old_rates = _rates(db, version), _rates(db, previous)
    found = []
    for feature, (total, errors) in sorted(now_rates.items()):
        old_total, old_errors = old_rates.get(feature, (0, 0))
        if total < MIN_REQUESTS or errors < MIN_ERRORS or old_total == 0:
            continue
        rate, old_rate = errors / total, old_errors / old_total
        if old_rate == 0 or rate >= 2 * old_rate:
            found.append(Finding("error_rate_doubled", feature, {
                "errors": errors, "requests": total, "rate": round(rate, 4), "previous_errors": old_errors,
                "previous_requests": old_total, "previous_rate": round(old_rate, 4)}))
    return found


def sync_findings(db: Session, now: datetime | None = None) -> list[Finding]:
    now = now or utcnow()
    rows = (db.query(Integration.kind, IntegrationRun.started_at, IntegrationRun.finished_at)
            .join(Integration, Integration.id == IntegrationRun.integration_id)
            .filter(IntegrationRun.status == "ok", IntegrationRun.finished_at.isnot(None),
                    IntegrationRun.started_at >= now - timedelta(days=15)).all())
    recent: dict[str, list[float]] = {}
    baseline: dict[str, list[float]] = {}
    for kind, started, finished in rows:
        if finished is None or started is None:
            continue
        ms = (finished - started).total_seconds() * 1000
        (recent if started >= now - timedelta(days=1) else baseline).setdefault(kind, []).append(ms)
    found = []
    for kind in sorted(recent):
        base = baseline.get(kind, [])
        if len(base) < MIN_BASELINE_RUNS:
            continue
        median, base_median = statistics.median(recent[kind]), statistics.median(base)
        if base_median > 0 and median >= SLOWER * base_median:
            found.append(Finding("sync_slower", kind, {
                "median_ms": int(median), "baseline_median_ms": int(base_median), "runs": len(recent[kind]),
                "baseline_runs": len(base), "ratio": round(median / base_median, 3)}))
    return found


def notice(finding: Finding, week: str, version: str = __version__) -> dict[str, Any]:
    """The only fields sent to the intake. Numbers only, under fixed keys; ids from fixed vocabularies."""
    numbers = {k: v for k, v in finding.numbers.items() if k in NUMBER_KEYS and isinstance(v, (int, float))
               and not isinstance(v, bool)}
    return {"rule": finding.rule, "subject": finding.subject, "version": version, "week": week, "numbers": numbers}


@dataclass
class WarningRun:
    ok: bool
    raised: int
    sent: int
    message: str


def run(db: Session, settings: Any, now: datetime | None = None, client: httpx.Client | None = None) -> WarningRun:
    """Check every rule; store each new finding once per week and send what is not yet sent. Commits."""
    now = now or utcnow()
    week = week_of(now)
    raised = 0
    for finding in error_rate_findings(db) + sync_findings(db, now):
        try:
            with db.begin_nested():
                db.add(TelemetryWarning(rule=finding.key[:80], week=week, raised_at=now,
                                        numbers=notice(finding, week)))
                db.flush()
            raised += 1
        except IntegrityError:
            pass  # this rule and subject already fired this week
    db.commit()
    unsent = db.query(TelemetryWarning).filter(TelemetryWarning.sent_at.is_(None)).order_by(TelemetryWarning.id).all()
    url, key = (settings.problem_intake_url or "").rstrip("/"), settings.problem_intake_key or ""
    if not unsent:
        return WarningRun(True, raised, 0, f"{raised} new warnings; nothing to send.")
    if not (url and key):
        return WarningRun(True, raised, 0, f"{raised} new warnings; no intake is set, so they stay here.")
    own = client is None
    client = client or httpx.Client(timeout=SEND_TIMEOUT, follow_redirects=False, trust_env=False)
    sent = 0
    try:
        for row in unsent:
            try:
                response = client.post(url + "/v1/warnings", json=row.numbers,
                                       headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
                accepted = response.status_code in (200, 201)
            except httpx.HTTPError:
                accepted = False
            if accepted:
                row.sent_at = now
                sent += 1
                db.commit()
    finally:
        if own:
            client.close()
    return WarningRun(sent == len(unsent), raised, sent, f"{raised} new warnings; {sent} of {len(unsent)} sent.")
