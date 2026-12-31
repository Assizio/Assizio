"""Suggestions (#97, unified in 4.17.0 Wave 17, Item 15): rule definitions, thresholds, stored reads, and weekly digest.

All eight checks (four asset checks: ``leaver``, ``warranty``, ``unseen``, ``end_of_support``; four Microsoft 365
identity checks: ``dormant_admin``, ``leaver_access``, ``risky_app``, ``guest_privilege``) now live as first-class
stored cases in the ``suggestions`` table alongside security, coverage, compound risk, and lifecycle findings.
The ``suggestion_dismissals`` table is retired in v4.17.0 (dropped in Wave 18 Core 0014).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, load_only

from app import constants
from app.models import AppSetting, Asset, AssetCheckout, SignInAccount, Suggestion as StoredSuggestion, User, today_utc, utcnow
from app.platform.services import access, audit, permissions
from app.register.services import entra_states as leavers
from app.collaboration.services import notifications

SETTINGS_KEY = "suggestions.thresholds"
MAX_REASON = 300
SNOOZE_DAYS = (30, 90)


@dataclass(frozen=True)
class Check:
    key: str
    label: str           # the check's name on the page and in filters
    threshold_label: str  # the setting's label
    default: int
    minimum: int
    maximum: int
    step: str            # the one step proposed
    template: str        # the service desk template it opens with (services/service_desk.BUILT_IN)
    kind: str            # the record kind: asset or identity


CHECKS: dict[str, Check] = {
    "leaver": Check("leaver", "Held by a leaver", "", 0, 0, 0, "Recover the device.", "leaver", "asset"),
    "warranty": Check("warranty", "Warranty ending", "Warranty ends within (days)", 90, 7, 730,
                      "Renew the warranty or plan the replacement.", "review", "asset"),
    "unseen": Check("unseen", "Not seen by any tool", "Not seen for (days)", 30, 7, 365,
                    "Find it, or retire it if it has gone.", "review", "asset"),
    "end_of_support": Check("end_of_support", "End of support", "Support ends within (days)", 180, 30, 730,
                            "Upgrade, replace or retire it.", "review", "asset"),
}
IDENTITY_KIND = "identity"
CHECKS.update({
    "dormant_admin": Check("dormant_admin", "Admin account not used", "Admin account not signed in for (days)", 90,
                           30, 730, "Confirm the account is still needed; remove its admin roles or switch it off in "
                           "Microsoft Entra.", "review", IDENTITY_KIND),
    "leaver_access": Check("leaver_access", "Leaver still has access", "", 0, 0, 0,
                           "Remove the access in Microsoft 365, or record why it stays.", "review", IDENTITY_KIND),
    "risky_app": Check("risky_app", "App with high-risk permissions", "", 0, 0, 0,
                       "Check the app still needs these permissions and remove those it does not in Microsoft Entra.",
                       "review", IDENTITY_KIND),
    "guest_privilege": Check("guest_privilege", "Guest with privileged access", "", 0, 0, 0,
                             "Confirm the guest still needs this access, and remove it in Microsoft Entra if not.",
                             "review", IDENTITY_KIND),
})
WARRANTY_ENDED_DAYS = 30  # a warranty that ended within this many days still shows


class SuggestionError(Exception):
    """A refused suggestion action; the message is safe to show."""


@dataclass
class Suggestion:
    """In-memory candidate emitted by the eight register/identity rule evaluators (or a stored summary for Asset views)."""
    check: str
    kind: str                 # asset or identity
    record_id: int
    record: Any
    name: str
    why: str
    due: date | None
    fingerprint: str
    company_id: int | None = None
    owner_id: int | None = None
    team: str | None = None
    suggestion_id: int | None = None
    severity: str = "medium"
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        if self.kind == IDENTITY_KIND:
            return f"{self.check}:{self.kind}:{self.extra.get('subject', '')}"
        return f"{self.check}:{self.kind}:{self.record_id}"

    @property
    def label(self) -> str:
        from app.collaboration.services import suggestion_rules

        if self.check in CHECKS:
            return CHECKS[self.check].label
        return suggestion_rules.rule_label(self.check)

    @property
    def step(self) -> str:
        raw = CHECKS[self.check].step if self.check in CHECKS else str(self.extra.get("step") or "")
        return "" if (raw and self.why.rstrip().endswith(raw)) else raw

    @property
    def template(self) -> str:
        if self.check in CHECKS:
            return CHECKS[self.check].template
        return str(self.extra.get("service_desk_template") or "review")

    @property
    def link(self) -> str:
        if self.extra.get("link"):
            return str(self.extra["link"])
        if self.kind == IDENTITY_KIND:
            return "/directory"
        return f"/assets/{self.record_id}" if self.kind == "asset" else f"/licences/{self.record_id}"


# ------------------------------------------------------------------ thresholds
def thresholds(db: Session) -> dict[str, int]:
    raw = db.get(AppSetting, SETTINGS_KEY)
    stored = raw.value if raw is not None and isinstance(raw.value, dict) else {}
    out = {}
    for key, check in CHECKS.items():
        if check.threshold_label:
            value = stored.get(key)
            out[key] = (
                value
                if isinstance(value, int) and not isinstance(value, bool) and check.minimum <= value <= check.maximum
                else check.default
            )
    return out


def threshold_fields() -> list[tuple[str, str, int, int]]:
    """(key, label, minimum, maximum) for the settings form, in order."""
    return [(k, c.threshold_label, c.minimum, c.maximum) for k, c in CHECKS.items() if c.threshold_label]


def save_thresholds(db: Session, form: dict[str, Any], actor: str) -> dict[str, str]:
    """Saves every threshold or none; returns field errors by key. Audited; flushes."""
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
    audit.record(db, actor, "update", "setting", None, "Changed the suggestion thresholds")
    return {}


# ------------------------------------------------------------------ who sees what
def can_view(db: Session, user: User | None, kind: str) -> bool:
    if user is None or not getattr(user, "is_active", False) or getattr(user, "role", None) in (None, "staff"):
        return False
    if kind == IDENTITY_KIND:
        from app.platform import extensions
        from app.platform.services import entitlements

        if not entitlements.active_can_read(entitlements.IDENTITY):
            return False
        can_view_identity = extensions.load().capability("identity.can_view")
        return bool(can_view_identity and can_view_identity(db, user))
    return permissions.can(db, user, "assets" if kind == "asset" else "licences", "view")


def can_dismiss(db: Session, user: User | None, kind: str) -> bool:
    if kind == IDENTITY_KIND:
        from app.platform.services import entitlements

        if not entitlements.active_can_write(entitlements.IDENTITY):
            return False
        return can_view(db, user, kind) and permissions.can(db, user, "apps", "edit")
    return can_view(db, user, kind) and permissions.can(db, user, "assets" if kind == "asset" else "licences", "edit")


# ------------------------------------------------------------------ rule evaluators (feed suggestion_rules.py)
def _asset_name(asset: Asset) -> str:
    return f"{asset.asset_tag} {asset.name}".strip()


def _fmt(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _asset_suggestion(check: str, asset: Asset, why: str, due: date | None, fingerprint: str) -> Suggestion:
    return Suggestion(check, "asset", asset.id, asset, _asset_name(asset), why, due, fingerprint,
                      company_id=asset.company_id, owner_id=asset.owner_id, team=asset.owner_group)


def _active(query, ids=None, company_id: int | None = None):
    """The assets in use, of one company when given. Only the columns the checks read are loaded."""
    query = query.options(load_only(
        Asset.asset_tag, Asset.name, Asset.category, Asset.company_id, Asset.owner_id, Asset.custodian_id,
        Asset.assigned_user_id, Asset.owner_group, Asset.warranty_end, Asset.support_end, Asset.end_of_life,
        Asset.last_seen)).filter(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES),
                                 Asset.merged_into_asset_id.is_(None))
    if company_id is not None:
        query = query.filter(Asset.company_id == company_id)
    return query if ids is None else query.filter(Asset.id.in_(sorted(ids)))


def _warranty(db: Session, today: date, days: int, ids=None, company_id=None) -> list[Suggestion]:
    rows = _active(db.query(Asset), ids, company_id).filter(Asset.category == "hardware", Asset.warranty_end.isnot(None),
                                           Asset.warranty_end <= today + timedelta(days=days),
                                           Asset.warranty_end >= today - timedelta(days=WARRANTY_ENDED_DAYS)).all()
    out = []
    for a in rows:
        why = (f"Warranty ended on {_fmt(a.warranty_end)}." if a.warranty_end < today
               else f"Warranty ends on {_fmt(a.warranty_end)}, within {days} days.")
        out.append(_asset_suggestion("warranty", a, why, a.warranty_end, f"warranty_end={a.warranty_end.isoformat()}"))
    return out


def _end_of_support(db: Session, today: date, days: int, ids=None, company_id=None) -> list[Suggestion]:
    horizon = today + timedelta(days=days)
    rows = _active(db.query(Asset), ids, company_id).filter(or_(Asset.support_end <= horizon,
                                               (Asset.support_end.is_(None)) & (Asset.end_of_life <= horizon))).all()
    out = []
    for a in rows:
        name, day = ("Support", a.support_end) if a.support_end is not None else ("End of life", a.end_of_life)
        if name == "Support":
            why = (f"Support ended on {_fmt(day)}." if day < today else f"Support ends on {_fmt(day)}, within {days} days.")
        else:
            why = (f"End of life was {_fmt(day)}." if day < today else f"End of life is {_fmt(day)}, within {days} days.")
        field_name = "support_end" if name == "Support" else "end_of_life"
        out.append(_asset_suggestion("end_of_support", a, why, day, f"{field_name}={day.isoformat()}"))
    return out


def _unseen(db: Session, now: datetime, days: int, ids=None, company_id=None) -> list[Suggestion]:
    cutoff = now - timedelta(days=days)
    rows = _active(db.query(Asset), ids, company_id).filter(Asset.last_seen.isnot(None), Asset.last_seen < cutoff).all()
    return [_asset_suggestion("unseen", a, f"No tool has seen it since {_fmt(a.last_seen.date())}, more than {days} days.",
                              a.last_seen.date(), f"last_seen={a.last_seen.date().isoformat()}") for a in rows]


def _leaver_text(user: User, why: str | None, roles: list[str]) -> str:
    label = leavers.REASON_LABELS.get(why or "", "left")
    return f"{user.display_name or user.email} has left ({label}): {', '.join(r.lower() for r in roles)}."


def _leaver_for(db: Session, ids: set[int]) -> list[Suggestion]:
    if not ids:
        return []
    assets = _active(db.query(Asset), ids).all()
    held: dict[int, dict[int, list[str]]] = {}
    for a in assets:
        for role, uid in ((leavers.ROLE_OWNER, a.owner_id), (leavers.ROLE_CUSTODIAN, a.custodian_id),
                          (leavers.ROLE_ASSIGNED, a.assigned_user_id)):
            if uid is not None:
                held.setdefault(a.id, {}).setdefault(uid, []).append(leavers.ROLE_LABELS[role])
    for asset_id, uid in db.query(AssetCheckout.asset_id, AssetCheckout.user_id).filter(
            AssetCheckout.asset_id.in_(sorted(ids)), AssetCheckout.returned_at.is_(None),
            AssetCheckout.user_id.isnot(None)):
        if uid is not None:
            held.setdefault(asset_id, {}).setdefault(uid, []).append(leavers.ROLE_LABELS[leavers.ROLE_CHECKED_OUT])
    holders = sorted({uid for people in held.values() for uid in people})
    gone = {u.id: u for u in db.query(User).filter(User.id.in_(holders), leavers.leaver_clause())} if holders else {}
    out = []
    for a in sorted(assets, key=lambda x: x.asset_tag):
        lines, prints = [], []
        for uid, roles in held.get(a.id, {}).items():
            user = gone.get(uid)
            if user is None:
                continue
            why = leavers.reason(user)
            lines.append(_leaver_text(user, why, roles))
            prints.append(f"{uid}:{why}")
        if lines:
            out.append(_asset_suggestion("leaver", a, " ".join(lines), None, ("leaver=" + ";".join(sorted(prints)))[:200]))
    return out


def _leaver(db: Session, today: date, ids=None) -> list[Suggestion]:
    if ids is not None:
        return _leaver_for(db, ids)
    out = []
    by_asset: dict[int, list[tuple[str, str]]] = {}
    assets: dict[int, Asset] = {}
    since: dict[int, date | None] = {}
    for user, why, state_since, held_items in leavers.held_by_leavers(db):
        for h in held_items:
            assets[h.asset.id] = h.asset
            by_asset.setdefault(h.asset.id, []).append((_leaver_text(user, why, h.role_labels),
                                                        f"{user.id}:{why}"))
            day = state_since.date() if state_since else None
            prev = since.get(h.asset.id)
            if day is not None and (prev is None or day < prev):
                since[h.asset.id] = day
    for asset_id, parts in by_asset.items():
        prints = sorted(p for _t, p in parts)
        out.append(_asset_suggestion("leaver", assets[asset_id], " ".join(t for t, _p in parts), since.get(asset_id),
                                     ("leaver=" + ";".join(prints))[:200]))
    return out


def _identity(db: Session, now: datetime, dormant_days: int) -> list[Suggestion]:
    """The four identity checks (3.6.0, #422), estate-wide."""
    from app.platform import extensions
    from app.platform.services import entitlements

    if not entitlements.active_can_read(entitlements.IDENTITY):
        return []
    findings_fn = extensions.load().capability("identity.review_findings")
    if findings_fn is None:
        return []
    out = []
    for f in findings_fn(db, now, dormant_days):
        why = f.why(None)
        if why:
            out.append(Suggestion(f.check, IDENTITY_KIND, 0, f, f.name, why, f.due, f.fingerprint,
                                  extra={"subject": f.subject, "link": f.link}))
    return out


def _all(db: Session, today: date, now: datetime, limits: dict[str, int], ids=None,
         identity: bool = True, company_id: int | None = None) -> list[Suggestion]:
    """Raw candidates for the eight register & identity rules (called by ``suggestion_rules._legacy_all``)."""
    with access.unlimited(db):
        found = (_leaver(db, today, ids) + _warranty(db, today, limits["warranty"], ids, company_id)
                 + _unseen(db, now, limits["unseen"], ids, company_id)
                 + _end_of_support(db, today, limits["end_of_support"], ids, company_id))
        if ids is None and identity:
            found += _identity(db, now, limits["dormant_admin"])
    return found


# ------------------------------------------------------------------ unified stored reads (Asset Detail & Asset List)
def _stored_to_summary(row: StoredSuggestion, *, withheld: bool = False) -> Suggestion:
    from app.collaboration.services import inbox_view, suggestion_rules
    from app.platform.services import entitlements

    ev = row.evidence_json or {}
    due_raw = ev.get("due")
    due = None
    if isinstance(due_raw, str) and due_raw:
        try:
            due = date.fromisoformat(due_raw)
        except ValueError:
            due = None
    kind = IDENTITY_KIND if suggestion_rules.source_module(row.rule_key, row.tier) == entitlements.IDENTITY else "asset"
    link = str(ev.get("internal_url") or ev.get("page_url") or f"/suggestions#inbox-{row.id}")
    return Suggestion(
        check=row.rule_key,
        kind=kind,
        record_id=int(row.entity_id or 0),
        record=row,
        name=str(ev.get("entity_label") or ev.get("record_name") or row.title),
        why=inbox_view.WITHHELD if withheld else (row.rationale or row.title),
        due=due,
        fingerprint=row.fingerprint,
        company_id=row.company_id,
        owner_id=row.case_owner_id,
        suggestion_id=row.id,
        severity=row.severity,
        extra={
            "link": link,
            "step": "" if withheld else ev.get("step", ""),
            "service_desk_template": ev.get("service_desk_template", "review"),
            "subject": row.subject_key or "",
        },
    )


def for_asset(db: Session, user: User | None, asset: Asset, today: date | None = None) -> list[Suggestion]:
    """Open stored deterministic findings on one asset visible to ``user`` (Wave 17, Item 15)."""
    from app.collaboration.services import inbox_view
    from app.collaboration.services.suggestion_inbox import SEVERITY_ORDER

    if user is None or not getattr(user, "is_active", False) or getattr(user, "role", None) in (None, "staff"):
        return []
    today = today or today_utc()
    rows = db.scalars(
        select(StoredSuggestion)
        .where(
            StoredSuggestion.company_id == user.company_id,
            StoredSuggestion.tier == "deterministic",
            StoredSuggestion.entity_type.in_(("asset", "certificate")),
            StoredSuggestion.entity_id == asset.id,
            or_(
                StoredSuggestion.status == "pending",
                (StoredSuggestion.status == "snoozed") & (StoredSuggestion.snoozed_until <= today),
            ),
        )
        .order_by(SEVERITY_ORDER.desc(), StoredSuggestion.created_at.desc(), StoredSuggestion.id.desc())
    ).all()
    visible_rows = inbox_view._visible(db, user, list(rows))
    withheld = inbox_view.withheld_row_ids(db, user, visible_rows)
    return [_stored_to_summary(r, withheld=r.id in withheld) for r in visible_rows]


def asset_marks(db: Session, user: User | None, asset_ids, today: date | None = None) -> dict[int, int]:
    """Asset id -> number of open stored deterministic findings visible to ``user``, for the Asset list Health column."""
    from app.collaboration.services import inbox_view

    if user is None or not getattr(user, "is_active", False) or getattr(user, "role", None) in (None, "staff"):
        return {}
    ids = sorted({int(i) for i in asset_ids})
    if not ids:
        return {}
    today = today or today_utc()
    rows = db.scalars(
        select(StoredSuggestion).where(
            StoredSuggestion.company_id == user.company_id,
            StoredSuggestion.tier == "deterministic",
            StoredSuggestion.entity_type.in_(("asset", "certificate")),
            StoredSuggestion.entity_id.in_(ids),
            or_(
                StoredSuggestion.status == "pending",
                (StoredSuggestion.status == "snoozed") & (StoredSuggestion.snoozed_until <= today),
            ),
        )
    ).all()
    marks: dict[int, int] = {}
    for row in inbox_view._visible(db, user, list(rows)):
        if row.entity_id is not None:
            marks[int(row.entity_id)] = marks.get(int(row.entity_id), 0) + 1
    return marks


def counts(found: list[Suggestion]) -> dict[str, int]:
    out = {k: 0 for k in CHECKS}
    for s in found:
        out[s.check] = out.get(s.check, 0) + 1
    return out


# ------------------------------------------------------------------ scheduled evaluation & weekly digest
def evaluate_all(db: Session, today: date | None = None, now: datetime | None = None):
    """Run one full locked evaluation of every active Governance Inbox rule (daily CLI & manual refresh)."""
    from app.collaboration.services import suggestion_inbox

    today, now = today or today_utc(), now or utcnow()
    return suggestion_inbox.evaluate_locked(db, today=today, now=now)


def weekly(db: Session, today: date | None = None, now: datetime | None = None) -> int:
    """Refresh stored findings and notify each active non-staff user with at least one visible open finding.

    Companies in Setup Mode (#697) are skipped. Returns how many notifications were made.
    """
    from app.collaboration.services import inbox_view, suggestion_inbox
    from app.platform.services import implementation_mode

    today, now = today or today_utc(), now or utcnow()
    paused_companies = implementation_mode.active_company_ids(db)
    try:
        with db.begin_nested():
            suggestion_inbox.evaluate_locked(db, today=today, now=now)
    except Exception:  # noqa: BLE001 - the digest still goes out; the error is in the log
        logging.getLogger(__name__).exception("suggestions: the inbox evaluation failed")

    with access.unlimited(db):
        people = (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
                  .filter(User.is_active.is_(True), SignInAccount.role.notin_(["staff"])).all())
    ids = []
    for person in people:
        if person.company_id in paused_companies:
            continue
        has_open = next(
            iter(inbox_view.fetch(db, person, today, now, ai=False, open_only=True, stream=True)),
            None,
        ) is not None
        if has_open:
            ids.append(person.id)
    return len(notifications.emit(db, ids, "suggestions", "weekly", None, None, now=now,
                                  queue_emails=True)) if ids else 0


def list_suggestions(db: Session, company_id, **filters) -> dict:
    from app.collaboration.services import suggestion_inbox

    return suggestion_inbox.list_suggestions(db, company_id, **filters)


def accept_suggestion(db: Session, suggestion_id: int, actor, overrides: dict | None = None, **kw):
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.accept_suggestion(db, suggestion_id, actor, overrides, **kw)


def dismiss_suggestion(db: Session, suggestion_id: int, actor, reason: str | None = None, **kw):
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.dismiss_suggestion(db, suggestion_id, actor, reason, **kw)


def snooze_suggestion(db: Session, suggestion_id: int, actor, days: int = 30, **kw):
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.snooze_suggestion(db, suggestion_id, actor, days, **kw)


def recheck_suggestion(db: Session, suggestion_id: int, actor, **kw):
    from app.collaboration.services import suggestion_inbox

    return suggestion_inbox.recheck_suggestion(db, suggestion_id, actor, **kw)


__all__ = [
    "CHECKS", "Check", "IDENTITY_KIND", "MAX_REASON", "SNOOZE_DAYS", "Suggestion", "SuggestionError",
    "accept_suggestion", "asset_marks", "can_dismiss", "can_view", "counts", "dismiss_suggestion",
    "evaluate_all", "for_asset", "list_suggestions", "recheck_suggestion", "save_thresholds",
    "snooze_suggestion", "threshold_fields", "thresholds", "weekly",
]
