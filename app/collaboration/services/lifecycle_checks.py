"""Lifecycle checks as Tier 1 suggestions (3.13.0, #218 Automatic handling of routine lifecycle tasks).

Each entry of ``RULES`` is an app/collaboration/services/suggestion_rules.py ``Rule``; the registry reads this module
through ``EXTRA_RULE_MODULES``, and the weekly run files them in the Suggestions inbox like every other rule. A rule
only reads: it names the one thing to do and links to the record; nothing is changed on its own ("no silent changes").
Each reads in a fixed number of statements per company (a query for each condition, never one per record). A
suggestion goes away by itself (auto-resolved) when the condition clears, because the inbox evaluator turns an open
suggestion whose candidate is no longer found into ``auto_resolved``.

Rules and their candidates (the record is the asset unless it says otherwise):
- ``repair_overdue``: an open repair (``AssetRepair.closed_at`` null; only while the Repairs module is on) out longer
  than ``repair_days`` (counted from ``sent_on``, else the day it was opened), or an asset In repair longer than
  ``repair_days`` with no open repair record (counted from ``stage_changed_at``).
- ``transit_overdue``: a move in transit (``AssetMove``) for longer than ``transit_days``, or an asset In transit longer
  than that with no move in transit.
- ``disposal_without_evidence``: a Disposed asset with no evidence item of its own or of its disposal batch, or an
  asset Pending disposal for longer than ``disposal_days``.
- ``loan_overdue`` and ``loan_due`` (only while the Check-outs module is on): an open check-out whose expected return
  date has passed, or falls within the next ``loan_due_days``.
- ``stock_below_minimum`` (only while the Stockrooms module is on; the record is the stockroom location): a stockroom
  that holds fewer In stock assets than a stock level's minimum. Filed in the company with most assets there.

There is no rule for a leaver who still holds a loan: the legacy ``leaver`` check
(app/collaboration/services/suggestions.py) already covers owner, custodian, assigned user and an open check-out.

The day counts are admin settings (``suggestions.lifecycle`` in app_settings, on the Suggestion thresholds page).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import Date, and_, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from app.collaboration.services.suggestion_rules import Candidate, Rule, Run
from app.models import AppSetting, Asset, AssetCheckout, AssetMove, AssetRepair, DisposalEvidence, utcnow
from app.platform.services import audit, entity_registry, modules

SETTINGS_KEY = "suggestions.lifecycle"
# key -> (label, default, minimum, maximum), in the order the settings form shows them
THRESHOLDS: dict[str, tuple[str, int, int, int]] = {
    "repair_days": ("Repair out for more than (days)", 14, 1, 365),
    "transit_days": ("In transit for more than (days)", 7, 1, 365),
    "disposal_days": ("Pending disposal for more than (days)", 30, 1, 730),
    "loan_due_days": ("Warn of a loan due within (days)", 7, 1, 90),
}
LOAN_LATE_HIGH_DAYS = 14  # a loan this long overdue is high, not medium


# ------------------------------------------------------------------ settings
def thresholds(db: Session) -> dict[str, int]:
    row = db.get(AppSetting, SETTINGS_KEY)
    stored = row.value if row is not None and isinstance(row.value, dict) else {}
    out = {}
    for key, (_label, default, low, high) in THRESHOLDS.items():
        value = stored.get(key)
        out[key] = value if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high else default
    return out


def threshold_fields() -> list[tuple[str, str, int, int]]:
    """(key, label, minimum, maximum) for the settings form, in order."""
    return [(k, label, low, high) for k, (label, _default, low, high) in THRESHOLDS.items()]


def save_thresholds(db: Session, form: dict, actor: str) -> dict[str, str]:
    """Saves every number or none; returns field errors by key. Audited; flushes."""
    errors, values = {}, {}
    for key, label, low, high in threshold_fields():
        raw = str(form.get(key, "")).strip()
        if not raw.isascii() or not raw.isdigit() or not low <= int(raw) <= high:
            errors[key] = f"{label}: enter a whole number from {low} to {high}."
            continue
        values[key] = int(raw)
    if errors:
        return errors
    row = db.get(AppSetting, SETTINGS_KEY) or AppSetting(key=SETTINGS_KEY)
    row.value, row.updated_at, row.updated_by = values, utcnow(), actor[:254]
    db.add(row)
    db.flush()
    audit.record(db, actor, "update", "setting", None, "Changed the lifecycle check thresholds")
    return {}


def _limits(run: Run) -> dict[str, int]:
    return run.cached("lifecycle_thresholds", lambda: thresholds(run.db))


# ------------------------------------------------------------------ helpers
def _asset_name(tag: str | None, name: str | None) -> str:
    return f"{tag or ''} {name or ''}".strip() or "Asset"


def _asset_where(company_id: int) -> list:
    return entity_registry.get("asset").criteria(company_id)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _days_since(moment: datetime | None, now: datetime) -> int:
    return max((now - moment).days, 0) if moment is not None else 0


def _candidate(rule: str, company_id: int, severity: str, asset_id: int, title: str, why: str, step: str,
               evidence: dict) -> Candidate:
    evidence = {**evidence, "step": step, "service_desk_template": "review", "signal_keys": []}
    return Candidate(rule, company_id, severity, title, f"{why} {step}", "asset", asset_id, evidence=evidence)


def _worse_when_double(days: int, limit: int) -> str:
    return "high" if days >= 2 * limit else "medium"


# ------------------------------------------------------------------ repair_overdue
def _repair_overdue(run: Run, company_id: int) -> list[Candidate]:
    db, limit = run.db, _limits(run)["repair_days"]
    out: list[Candidate] = []
    records_on = modules.enabled(db, "repairs")
    if records_on:
        started = func.coalesce(AssetRepair.sent_on, cast(AssetRepair.opened_at, Date))
        rows = db.execute(select(AssetRepair.id, AssetRepair.asset_id, started, AssetRepair.repaired_by,
                                 AssetRepair.rma_reference, Asset.asset_tag, Asset.name)
                          .join(Asset, Asset.id == AssetRepair.asset_id)
                          .where(AssetRepair.closed_at.is_(None), started < run.today - timedelta(days=limit),
                                 Asset.lifecycle_stage != "disposed", *_asset_where(company_id))).all()
        for repair_id, asset_id, since, vendor, rma, tag, name in rows:
            days = (run.today - since).days
            who = f" with {vendor}" if vendor else ""
            out.append(_candidate(
                "repair_overdue", company_id, _worse_when_double(days, limit), asset_id,
                f"Repair overdue: {_asset_name(tag, name)}",
                f"Out for repair{who} since {since:%d %b %Y}, {_plural(days, 'day')} (the limit is {limit}).",
                "Ask the repairer for a date, then record the return or the outcome on the repair.",
                {"repair_id": repair_id, "since": since.isoformat(), "days": days, "limit_days": limit,
                 "repaired_by": vendor or None, "rma_reference": rma or None}))
    stuck = select(Asset.id, Asset.stage_changed_at, Asset.asset_tag, Asset.name).where(
        Asset.lifecycle_stage == "in_repair", Asset.stage_changed_at.isnot(None),
        Asset.stage_changed_at < run.now - timedelta(days=limit), *_asset_where(company_id))
    if records_on:
        stuck = stuck.where(~exists().where(AssetRepair.asset_id == Asset.id, AssetRepair.closed_at.is_(None)))
    for asset_id, changed, tag, name in db.execute(stuck).all():
        days = _days_since(changed, run.now)
        out.append(_candidate(
            "repair_overdue", company_id, _worse_when_double(days, limit), asset_id,
            f"Repair overdue: {_asset_name(tag, name)}",
            f"In repair since {changed:%d %b %Y}, {_plural(days, 'day')} (the limit is {limit}), with no repair "
            "record.",
            "Find out where it is, then move it on from In repair or record the repair.",
            {"since": changed.date().isoformat(), "days": days, "limit_days": limit, "stage": "in_repair"}))
    return out


# ------------------------------------------------------------------ transit_overdue
def _transit_overdue(run: Run, company_id: int) -> list[Candidate]:
    db, limit = run.db, _limits(run)["transit_days"]
    out: list[Candidate] = []
    rows = db.execute(select(AssetMove.id, AssetMove.asset_id, AssetMove.moved_on, AssetMove.from_location_name,
                             AssetMove.to_location_name, AssetMove.to_user_name, Asset.asset_tag, Asset.name)
                      .join(Asset, Asset.id == AssetMove.asset_id)
                      .where(AssetMove.status == "in_transit", AssetMove.moved_on < run.today - timedelta(days=limit),
                             Asset.lifecycle_stage != "disposed", *_asset_where(company_id))).all()
    for move_id, asset_id, moved_on, origin, target, to_user, tag, name in rows:
        days = (run.today - moved_on).days
        where = f" to {target or to_user}" if (target or to_user) else ""
        out.append(_candidate(
            "transit_overdue", company_id, _worse_when_double(days, limit), asset_id,
            f"Not received: {_asset_name(tag, name)}",
            f"Sent{where} on {moved_on:%d %b %Y} and still in transit after {_plural(days, 'day')} "
            f"(the limit is {limit}).",
            "Check with the sender and the recipient, then confirm receipt or record it as lost.",
            {"move_id": move_id, "since": moved_on.isoformat(), "days": days, "limit_days": limit,
             "from": origin or None, "to": target or to_user or None}))
    stuck = select(Asset.id, Asset.stage_changed_at, Asset.asset_tag, Asset.name).where(
        Asset.lifecycle_stage == "in_transit", Asset.stage_changed_at.isnot(None),
        Asset.stage_changed_at < run.now - timedelta(days=limit), *_asset_where(company_id),
        ~exists().where(AssetMove.asset_id == Asset.id, AssetMove.status == "in_transit"))
    for asset_id, changed, tag, name in db.execute(stuck).all():
        days = _days_since(changed, run.now)
        out.append(_candidate(
            "transit_overdue", company_id, _worse_when_double(days, limit), asset_id,
            f"Not received: {_asset_name(tag, name)}",
            f"In transit since {changed:%d %b %Y}, {_plural(days, 'day')} (the limit is {limit}), with no move "
            "recorded.",
            "Find out where it is, then move it on from In transit.",
            {"since": changed.date().isoformat(), "days": days, "limit_days": limit, "stage": "in_transit"}))
    return out


# ------------------------------------------------------------------ disposal_without_evidence
def _disposal_without_evidence(run: Run, company_id: int) -> list[Candidate]:
    db, limit = run.db, _limits(run)["disposal_days"]
    out: list[Candidate] = []
    has_evidence = exists().where(or_(DisposalEvidence.asset_id == Asset.id,
                                      and_(Asset.disposal_batch_id.isnot(None),
                                           DisposalEvidence.batch_id == Asset.disposal_batch_id)))
    for asset_id, disposed_on, tag, name in db.execute(
            select(Asset.id, Asset.disposal_date, Asset.asset_tag, Asset.name)
            .where(Asset.lifecycle_stage == "disposed", ~has_evidence, *_asset_where(company_id))).all():
        when = f" on {disposed_on:%d %b %Y}" if disposed_on else ""
        out.append(_candidate(
            "disposal_without_evidence", company_id, "high", asset_id,
            f"Disposed without evidence: {_asset_name(tag, name)}",
            f"Disposed of{when} with no disposal evidence (a certificate, a waste transfer note or a link to the "
            "recycler's record), on the asset or its batch.",
            "Get the certificate from the recycler and add it as evidence on the asset.",
            {"disposal_date": disposed_on.isoformat() if disposed_on else None, "stage": "disposed"}))
    for asset_id, changed, tag, name in db.execute(
            select(Asset.id, Asset.stage_changed_at, Asset.asset_tag, Asset.name)
            .where(Asset.lifecycle_stage == "pending_disposal", Asset.stage_changed_at.isnot(None),
                   Asset.stage_changed_at < run.now - timedelta(days=limit), *_asset_where(company_id))).all():
        days = _days_since(changed, run.now)
        out.append(_candidate(
            "disposal_without_evidence", company_id, "medium", asset_id,
            f"Disposal not finished: {_asset_name(tag, name)}",
            f"Pending disposal since {changed:%d %b %Y}, {_plural(days, 'day')} (the limit is {limit}).",
            "Arrange the collection or sanitisation, then record the disposal with its evidence.",
            {"since": changed.date().isoformat(), "days": days, "limit_days": limit, "stage": "pending_disposal"}))
    return out


# ------------------------------------------------------------------ loans
def _open_loans(run: Run, company_id: int, *clauses) -> list:
    return run.db.execute(
        select(AssetCheckout.id, AssetCheckout.asset_id, AssetCheckout.expected_return_date,
               AssetCheckout.recipient_name, Asset.asset_tag, Asset.name)
        .join(Asset, Asset.id == AssetCheckout.asset_id)
        .where(AssetCheckout.returned_at.is_(None), AssetCheckout.expected_return_date.isnot(None), *clauses,
               *_asset_where(company_id))).all()


def _loan_overdue(run: Run, company_id: int) -> list[Candidate]:
    if not modules.enabled(run.db, "checkouts"):
        return []
    out = []
    for loan_id, asset_id, due, who, tag, name in _open_loans(
            run, company_id, AssetCheckout.expected_return_date < run.today):
        days = (run.today - due).days
        out.append(_candidate(
            "loan_overdue", company_id, "high" if days >= LOAN_LATE_HIGH_DAYS else "medium", asset_id,
            f"Loan overdue: {_asset_name(tag, name)}",
            f"Lent to {who}, due back on {due:%d %b %Y}: {_plural(days, 'day')} overdue.",
            "Ask for it back, or record the return, or agree a new date.",
            {"checkout_id": loan_id, "recipient": who, "expected_return_date": due.isoformat(), "days_overdue": days}))
    return out


def _loan_due(run: Run, company_id: int) -> list[Candidate]:
    if not modules.enabled(run.db, "checkouts"):
        return []
    window = _limits(run)["loan_due_days"]
    out = []
    for loan_id, asset_id, due, who, tag, name in _open_loans(
            run, company_id, AssetCheckout.expected_return_date >= run.today,
            AssetCheckout.expected_return_date <= run.today + timedelta(days=window)):
        days = (due - run.today).days
        when = "today" if days == 0 else f"in {_plural(days, 'day')}"
        out.append(_candidate(
            "loan_due", company_id, "low", asset_id,
            f"Loan due back {when}: {_asset_name(tag, name)}",
            f"Lent to {who}, due back on {due:%d %b %Y}.",
            "Remind the borrower, or agree a new date if they still need it.",
            {"checkout_id": loan_id, "recipient": who, "expected_return_date": due.isoformat(),
             "days_until_due": days}))
    return out


# ------------------------------------------------------------------ stock_below_minimum
def _stock_below_minimum(run: Run, company_id: int) -> list[Candidate]:
    from app.register.services import categories, stockrooms

    db = run.db
    if not modules.enabled(db, "stockrooms"):
        return []
    rooms = run.cached("stockrooms", lambda: stockrooms.overview(db))
    default = run.cached("first_company", lambda: db.execute(select(func.first_company_id())).scalar())
    registry = run.cached("category_registry", lambda: categories.registry(db))
    out = []
    for room in rooms:
        if (room.company_id or default) != company_id or not room.below:
            continue
        lines = []
        for row in room.below:
            model = f" {row.model}" if row.model else ""
            lines.append(f"{registry.label(row.category)}{model}: {row.on_hand} in stock, minimum {row.minimum}")
        none_left = any(r.on_hand == 0 for r in room.below)
        out.append(Candidate(
            "stock_below_minimum", company_id, "high" if none_left else "medium",
            f"Stock below minimum: {room.location.name}",
            f"{room.location.name} holds fewer than its minimum: {'; '.join(lines)}. "
            "Order more, or move spares in from another stockroom.",
            "location", room.location.id,
            evidence={"lines": [{"category": r.category, "model": r.model, "in_stock": r.on_hand,
                                 "minimum": r.minimum} for r in room.below],
                      "step": "Order more, or move spares in from another stockroom.",
                      "service_desk_template": "review", "signal_keys": []}))
    return out


RULES: tuple[Rule, ...] = (
    Rule("repair_overdue", "Repair overdue", _repair_overdue),
    Rule("transit_overdue", "Not received after sending", _transit_overdue),
    Rule("disposal_without_evidence", "Disposal without evidence", _disposal_without_evidence),
    Rule("loan_overdue", "Loan overdue", _loan_overdue),
    Rule("loan_due", "Loan due back soon", _loan_due),
    Rule("stock_below_minimum", "Stock below minimum", _stock_below_minimum),
)

__all__ = ["RULES", "THRESHOLDS", "save_thresholds", "threshold_fields", "thresholds"]
