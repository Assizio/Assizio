"""The verdict line in a record page's header (2.26.0; proposed wording).

Plain sentences built only from facts each page already loads, most important first, each with a tone (bad, warn,
info, ok). Red (bad) is kept for real problems, as DESIGN.md section 3 asks: a device reported lost or stolen and a
critical vulnerability. Nothing here queries the database.

Asset page (``asset_verdict``):
- "Reported lost or stolen." (bad) when the lifecycle stage is lost or stolen.
- "Tenable counts N critical vulnerabilities." (bad) from the latest Tenable counts.
- "Checked out to NAME." (info) while a check-out is open.
- "TOOL has not seen it for N days." (warn) for each switched-on tool that listed the asset before but not within
  that tool's own period (services/sightings: the date that decides is the last sync that listed it).
- "Review overdue since DATE." (warn), or "Review due on DATE." (warn) within the owner confirmation's due-soon
  window (services/confirmations.DUE_SOON_DAYS), for an active asset.
- "No owner." (warn) for an active asset with neither a person nor a team.

Contract page (``contract_verdict``), only while the renewal is open (upcoming or in review):
- "Ended on DATE without a renewal decision." (warn) once the end date has passed.
- "The notice date passed on DATE." (warn) between the notice date and the end date.
- "Notice due by DATE." (warn) when the notice date is within WARNING_DAYS.
- "Ends on DATE." (warn) when the end date is within WARNING_DAYS and no notice date applies.
- "No owner." (warn) when nobody owns the contract.

Software request page (``request_verdict``):
- "Rejected at STAGE." (warn) for each review stage recorded as rejected.
- "N of M reviews not recorded." (info) for an approved request.
- "No asset is recorded for this approved request yet." (info).

Team page (``team_verdict``):
- "Owns N assets but has no members." (warn).
- "No members and no assets." (info).

My items (``my_items_verdict``, 2.30.0), from counts the page already holds:
- "N devices wait for you to accept them." (warn) for check-outs waiting for this person's acceptance.
- "N assets are due for confirmation." (warn) and "N assets are due soon." (warn) from the owner confirmation
  statuses (due soon is services/confirmations.DUE_SOON_DAYS).

Every page: "Nothing needs attention." (ok) when none of its sentences apply.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app import constants
from app.connectors.services import sightings
from app.collaboration.services.confirmations import DUE_SOON_DAYS


@dataclass(frozen=True)
class Sentence:
    text: str
    tone: str  # bad, warn, info, ok
    # Which rule wrote it (DDR-025): the asset Overview pairs each problem with one action. Not part of equality.
    key: str = field(default="", compare=False)


QUIET = Sentence("Nothing needs attention.", "ok")


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _fmt(fmt_date):
    return fmt_date or (lambda d: d.isoformat())


def asset_verdict(asset, checkout_open, tool_rows: Iterable, security_summary: Mapping, today: date,
                  fmt_date=None) -> list[Sentence]:
    """The sentences for ``asset``; see the module docstring for each rule."""
    fmt = _fmt(fmt_date)
    out: list[Sentence] = []
    active = asset.lifecycle_stage not in constants.INACTIVE_STAGES
    if asset.lifecycle_stage == "lost_stolen":
        out.append(Sentence("Reported lost or stolen.", "bad", "lost"))
    tenable = security_summary.get("tenable") if security_summary else None
    critical = int((tenable.counts.get("critical") or 0) if tenable is not None else 0)
    if critical > 0:
        if getattr(tenable, "is_verified", True):
            out.append(Sentence(f"Tenable counts {_plural(critical, 'critical vulnerability', 'critical vulnerabilities')}.", "bad", "critical"))
        else:
            label = getattr(tenable, "state_label", "Unverified").lower()
            out.append(Sentence(
                f"Tenable last counted {_plural(critical, 'critical vulnerability', 'critical vulnerabilities')} ({label}).",
                "bad",
                "critical",
            ))
    elif tenable is not None and not getattr(tenable, "is_verified", True):
        label = getattr(tenable, "state_label", "Unverified")
        out.append(Sentence(f"Tenable vulnerability evidence is unverified ({label.lower()}).", "warn", "evidence"))
    defender = security_summary.get("defender") if security_summary else None
    if defender is not None and not getattr(defender, "is_verified", True):
        label = getattr(defender, "state_label", "Unverified")
        out.append(Sentence(f"Defender software evidence is unverified ({label.lower()}).", "warn", "evidence"))
    if checkout_open is not None:
        out.append(Sentence(f"Checked out to {checkout_open.recipient_name}.", "info", "checkout"))
    for row in tool_rows:
        s = row.sighting
        if not row.enabled or not getattr(row, "expected", True) or s.state != sightings.STATE_NOT_RECENT \
                or s.listed_at is None:
            continue
        listed = s.listed_at.date() if isinstance(s.listed_at, datetime) else s.listed_at
        days = max(0, (today - listed).days)
        out.append(Sentence(f"{s.label} has not seen it for {_plural(days, 'day', 'days')}.", "warn", "unseen"))
    if active and asset.next_review is not None:
        if asset.next_review < today:
            out.append(Sentence(f"Review overdue since {fmt(asset.next_review)}.", "warn", "review"))
        elif asset.next_review <= today + timedelta(days=DUE_SOON_DAYS):
            out.append(Sentence(f"Review due on {fmt(asset.next_review)}.", "warn", "review"))
    if active and not asset.owner_id and not (asset.owner_group or "").strip():
        out.append(Sentence("No owner.", "warn", "owner"))
    return out or [QUIET]


def contract_verdict(contract, notice_date: date | None, today: date, fmt_date=None) -> list[Sentence]:
    """The sentences for a contract page; ``notice_date`` is services/reports.renewal_notice_date(contract)."""
    fmt = _fmt(fmt_date)
    if contract.status not in constants.OPEN_RENEWAL_STATUSES:
        return [QUIET]
    out: list[Sentence] = []
    end = contract.end_date
    soon = today + timedelta(days=constants.WARNING_DAYS)
    if end is not None and end < today:
        out.append(Sentence(f"Ended on {fmt(end)} without a renewal decision.", "warn"))
    elif notice_date is not None and notice_date < today:
        out.append(Sentence(f"The notice date passed on {fmt(notice_date)}.", "warn"))
    elif notice_date is not None and notice_date <= soon:
        out.append(Sentence(f"Notice due by {fmt(notice_date)}.", "warn"))
    elif end is not None and end <= soon:
        out.append(Sentence(f"Ends on {fmt(end)}.", "warn"))
    if not contract.owner_id:
        out.append(Sentence("No owner.", "warn"))
    return out or [QUIET]


def request_verdict(req, reviews_by_stage: Mapping) -> list[Sentence]:
    """The sentences for a software request page; ``reviews_by_stage`` maps a REVIEW_STAGES key to its review."""
    out: list[Sentence] = []
    for stage, label in constants.REVIEW_STAGES.items():
        review = reviews_by_stage.get(stage)
        if review is not None and review.outcome == "rejected":
            out.append(Sentence(f"Rejected at {label}.", "warn"))
    if req.decision in constants.APPROVED_DECISIONS:
        missing = sum(1 for stage in constants.REVIEW_STAGES
                      if reviews_by_stage.get(stage) is None or reviews_by_stage[stage].outcome == "not_recorded")
        if missing:
            out.append(Sentence(f"{missing} of {len(constants.REVIEW_STAGES)} reviews not recorded.", "info"))
        if not req.asset_id:
            out.append(Sentence("No asset is recorded for this approved request yet.", "info"))
    return out or [QUIET]


def team_verdict(members: int, assets: int) -> list[Sentence]:
    """The sentences for a team page from its member and asset counts."""
    if members == 0 and assets > 0:
        return [Sentence(f"Owns {_plural(assets, 'asset', 'assets')} but has no members.", "warn")]
    if members == 0:
        return [Sentence("No members and no assets.", "info")]
    return [QUIET]


def my_items_verdict(waiting: int, due: int, due_soon: int, *, pending_actions: int = 0) -> list[Sentence]:
    """The sentences at the top of My items: what the signed-in person has to do, most urgent first."""
    out: list[Sentence] = []
    if pending_actions:
        out.append(Sentence("1 request waits for your response." if pending_actions == 1
                            else f"{pending_actions} requests wait for your response.", "warn"))
    if waiting:
        out.append(Sentence("1 device waits for you to accept it." if waiting == 1
                            else f"{waiting} devices wait for you to accept them.", "warn"))
    if due:
        out.append(Sentence("1 asset is due for confirmation." if due == 1
                            else f"{due} assets are due for confirmation.", "warn"))
    if due_soon:
        out.append(Sentence("1 asset is due soon." if due_soon == 1 else f"{due_soon} assets are due soon.", "warn"))
    return out or [QUIET]
