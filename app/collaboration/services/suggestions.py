"""Suggestions (#97, docs/RECS-LABELS-SPEC.md calls 1 to 7): one set of checks that says what to do before something
becomes a problem, why, and the one step to take. Worked out when asked for; only dismissals are stored. 3.12.0 (#522
Slice 3B): the weekly run also files every check, and the Tier 1 compound rules, in the governance inbox
(app/collaboration/services/suggestion_inbox.py); this page still works them out live.

Access (call 5): an asset suggestion needs view on assets and, for someone limited by tag, the asset inside the limit; a
licence suggestion needs view on licences. Staff see none. 3.6.0 (#422, docs/IDENTITY-SPEC.md calls 17 to 21): four
identity checks (record kind ``identity``, worked out in app/m365/services/identity_review.py) for readers who pass
identity.can_view, each kept to the apps, mailboxes and sites the reader may see. Everything here reads with no session limit and applies the
person's limit itself, so the weekly digest answers for each person and a page answers for its reader.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_
from sqlalchemy.orm import Session, load_only

from app import constants
from app.ids import parse_id
from app.models import AppSetting, Asset, AssetCheckout, SignInAccount, SuggestionDismissal, User, today_utc, utcnow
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
    kind: str            # the record kind: asset or licence_product


CHECKS: dict[str, Check] = {
    "leaver": Check("leaver", "Held by a leaver", "", 0, 0, 0, "Recover the device.", "leaver", "asset"),
    "warranty": Check("warranty", "Warranty ending", "Warranty ends within (days)", 90, 7, 730,
                      "Renew the warranty or plan the replacement.", "review", "asset"),
    "unseen": Check("unseen", "Not seen by any tool", "Not seen for (days)", 30, 7, 365,
                    "Find it, or retire it if it has gone.", "review", "asset"),
    "end_of_support": Check("end_of_support", "End of support", "Support ends within (days)", 180, 30, 730,
                            "Upgrade, replace or retire it.", "review", "asset"),
}
# #418 (3.6.0): the "Unused licences before renewal" check ("licence", with its second threshold "licence_unused")
# was removed with licence renewal dates; a stored threshold or dismissal for it is ignored (migration 0050 cleans them).
# 3.6.0 (#422): the permission review checks. Their record is a subject ("person:<id>", "account:<tenant>:<object id>"
# or "app:<id>"), not an asset or a licence; only dormant_admin has a threshold.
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
MANY_ASSETS = 500  # beyond this many assets, every dismissal is read rather than looked up by asset
WARRANTY_ENDED_DAYS = 30  # a warranty that ended within this many days still shows


class SuggestionError(Exception):
    """A refused dismissal or restore; the message is safe to show."""


@dataclass
class Suggestion:
    check: str
    kind: str                 # asset or licence_product
    record_id: int
    record: Any
    name: str
    why: str
    due: date | None
    fingerprint: str
    company_id: int | None = None
    owner_id: int | None = None
    team: str | None = None
    dismissal: SuggestionDismissal | None = None
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        if self.kind == IDENTITY_KIND:
            return f"{self.check}:{self.kind}:{self.extra.get('subject', '')}"
        return f"{self.check}:{self.kind}:{self.record_id}"

    @property
    def label(self) -> str:
        return CHECKS[self.check].label

    @property
    def step(self) -> str:
        return CHECKS[self.check].step

    @property
    def template(self) -> str:
        return CHECKS[self.check].template

    @property
    def link(self) -> str:
        if self.kind == IDENTITY_KIND:
            return self.extra.get("link", "/directory")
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


def _visible_assets(db: Session, user: User, asset_ids) -> set[int]:
    ids = {int(i) for i in asset_ids}
    if not ids:
        return set()
    ids = {i for i, in db.query(Asset.id).filter(Asset.company_id == user.company_id, Asset.id.in_(ids))}
    limit = access.limit_for(db, user)
    return ids if limit is None else access.visible_among(db, limit, ids)


# ------------------------------------------------------------------ the checks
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
        Asset.last_seen)).filter(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES))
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
    """The leaver check for given assets only: their holders, the leavers among them (one statement), no report."""
    if not ids:
        return []
    assets = _active(db.query(Asset), ids).all()
    held: dict[int, dict[int, list[str]]] = {}  # asset id -> user id -> role labels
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


def _all(db: Session, today: date, now: datetime, limits: dict[str, int], ids=None,
         identity: bool = True, company_id: int | None = None) -> list[Suggestion]:
    """Every suggestion; for given asset ids, only those assets' (no identity checks, no query of every asset).
    ``company_id`` leaves out other companies' assets where that saves loading them; ``compute`` decides who sees what."""
    with access.unlimited(db):
        found = (_leaver(db, today, ids) + _warranty(db, today, limits["warranty"], ids, company_id)
                 + _unseen(db, now, limits["unseen"], ids, company_id)
                 + _end_of_support(db, today, limits["end_of_support"], ids, company_id))
        if ids is None and identity:
            found += _identity(db, now, limits["dormant_admin"])
    return found


def _identity(db: Session, now: datetime, dormant_days: int) -> list[Suggestion]:
    """The four identity checks (3.6.0, #422), estate-wide; ``_identity_for`` keeps them to one reader."""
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


def _identity_for(db: Session, user: User, found: list[Suggestion]) -> list[Suggestion]:
    """Identity suggestions as ``user`` may see them: each item behind an asset only when that asset is inside the
    reader's limit, and the suggestion left out when nothing of it is (docs/IDENTITY-SPEC.md call 17)."""
    from dataclasses import replace

    mine = [s for s in found if s.kind == IDENTITY_KIND]
    if not mine:
        return found
    limit = access.limit_for(db, user)
    visible = None
    if limit is not None:
        ids = set().union(*(s.record.asset_ids() for s in mine))
        visible = access.visible_among(db, limit, ids) if ids else set()
    out = []
    for s in found:
        if s.kind != IDENTITY_KIND:
            out.append(s)
            continue
        why = s.record.why(visible)
        if why:
            out.append(replace(s, why=why, dismissal=None))
    return out


def _dismissals(db: Session, found: list[Suggestion]) -> None:
    if not found:
        return
    asset_ids = sorted({s.record_id for s in found if s.kind == "asset"})
    licence_ids = sorted({s.record_id for s in found if s.kind == "licence_product"})
    subjects = sorted({s.extra.get("subject", "") for s in found if s.kind == IDENTITY_KIND})  # 3.6.0
    # A long list of ids costs more to send than the few dismissals it leaves out, and the lookup below matches by id.
    on_assets = (SuggestionDismissal.asset_id.in_(asset_ids) if len(asset_ids) <= MANY_ASSETS
                 else SuggestionDismissal.asset_id.isnot(None))
    with access.unlimited(db):
        rows = db.query(SuggestionDismissal).filter(or_(on_assets,
                                                        SuggestionDismissal.licence_product_id.in_(licence_ids),
                                                        SuggestionDismissal.subject_key.in_(subjects)))\
            .order_by(SuggestionDismissal.dismissed_at.desc(),
                                                      SuggestionDismissal.id.desc()).all()
    latest: dict[tuple[str, str, int | str], SuggestionDismissal] = {}
    for row in rows:
        row_rid: int | str
        if row.subject_key is not None:
            kind, row_rid = IDENTITY_KIND, row.subject_key
        elif row.asset_id is not None:
            kind, row_rid = "asset", row.asset_id
        elif row.licence_product_id is not None:
            kind, row_rid = "licence_product", row.licence_product_id
        else:
            continue
        latest.setdefault((row.check_key, kind, row_rid), row)
    for s in found:
        item_rid: int | str = s.extra.get("subject", "") if s.kind == IDENTITY_KIND else s.record_id
        s.dismissal = latest.get((s.check, s.kind, item_rid))


def is_dismissed(s: Suggestion, today: date) -> bool:
    d = s.dismissal
    if d is None:
        return False
    if d.until is not None:
        return d.until > today
    return d.fingerprint == s.fingerprint


_RANK = {key: rank for rank, key in enumerate(CHECKS)}


def _order(s: Suggestion) -> tuple:
    return (s.due is None, s.due or date.max, _RANK[s.check], s.name.lower())


def compute(db: Session, user: User | None, today: date | None = None, now: datetime | None = None, *,
            dismissed: bool = False, check: str | None = None, owner_id: int | None = None, team: str | None = None,
            company_id: int | None = None, asset_ids=None, _base: list[Suggestion] | None = None) -> list[Suggestion]:
    """The suggestions ``user`` may see, most urgent first. ``dismissed`` lists the dismissed ones instead of the
    current ones. Owner, team and company filters keep asset suggestions only. ``_base`` is for ``weekly``: the
    estate-wide checks, worked out once for every person."""
    today, now = today or today_utc(), now or utcnow()
    if user is None:
        return []
    kinds = {k for k in ("asset", "licence_product", IDENTITY_KIND) if can_view(db, user, k)}
    if not kinds:
        return []
    wanted = None if asset_ids is None else {int(i) for i in asset_ids}
    if wanted is not None and "asset" not in kinds:
        return []
    base = (_base if _base is not None and wanted is None
            else _all(db, today, now, thresholds(db), wanted, identity=IDENTITY_KIND in kinds,
                      company_id=user.company_id))
    found = narrow([s for s in base if s.kind in kinds], check, owner_id, team, company_id)
    # The checks read the company from the asset itself, so only a tag limit needs a query (the rule of _visible_assets).
    found = [s for s in found if s.kind != "asset" or s.company_id == user.company_id]
    limit = access.limit_for(db, user)
    if limit is not None:
        visible = access.visible_among(db, limit, {s.record_id for s in found if s.kind == "asset"})
        found = [s for s in found if s.kind != "asset" or s.record_id in visible]
    found = _identity_for(db, user, found)
    _dismissals(db, found)
    found = [s for s in found if is_dismissed(s, today) == dismissed]
    return sorted(found, key=_order)


def narrow(found: list[Suggestion], check: str | None = None, owner_id: int | None = None, team: str | None = None,
           company_id: int | None = None) -> list[Suggestion]:
    """The suggestions of one check and/or one owner, team or company. Owner, team and company keep asset suggestions
    only. The same rule ``compute`` applies, so a page can narrow a list it already holds (#402)."""
    found = [s for s in found if check is None or s.check == check]
    if owner_id is not None or team or company_id is not None:
        found = [s for s in found if s.kind == "asset" and (owner_id is None or s.owner_id == owner_id)
                 and (not team or s.team == team) and (company_id is None or s.company_id == company_id)]
    return found


def for_asset(db: Session, user: User | None, asset: Asset, today: date | None = None) -> list[Suggestion]:
    """The current suggestions on one asset, for its page's verdict (call 6)."""
    return compute(db, user, today, asset_ids=[asset.id])


def counts(found: list[Suggestion]) -> dict[str, int]:
    out = {k: 0 for k in CHECKS}
    for s in found:
        out[s.check] += 1
    return out


def asset_marks(db: Session, user: User | None, asset_ids, today: date | None = None) -> dict[int, int]:
    """Asset id -> number of current suggestions, for the list's Health column (call 6)."""
    marks: dict[int, int] = {}
    for s in compute(db, user, today, asset_ids=list(asset_ids)):
        marks[s.record_id] = marks.get(s.record_id, 0) + 1
    return marks


# ------------------------------------------------------------------ dismissing
def dismiss(db: Session, user: User, check: str, kind: str, record_id: int, reason: str, mode: str,
            today: date | None = None, subject: str | None = None) -> SuggestionDismissal:
    """Dismiss a current suggestion for everyone (call 3). ``mode`` is "change" or a snooze ("30", "90"). Audited on
    the record; flushes. Raises SuggestionError."""
    today = today or today_utc()
    if check not in CHECKS or CHECKS[check].kind != kind:
        raise SuggestionError("That suggestion does not exist.")
    if not can_dismiss(db, user, kind):
        raise SuggestionError("You cannot dismiss suggestions.")
    reason = (reason or "").strip()
    if not reason:
        raise SuggestionError("Say why you are dismissing it.")
    if len(reason) > MAX_REASON or any(ord(c) < 32 for c in reason):
        raise SuggestionError(f"The reason must be one line of at most {MAX_REASON} characters.")
    if mode not in ("change",) + tuple(str(d) for d in SNOOZE_DAYS):
        raise SuggestionError("Choose until something changes, or snooze for 30 or 90 days.")
    if kind == IDENTITY_KIND:
        return _dismiss_identity(db, user, check, subject, reason, mode, today)
    current = next((s for s in compute(db, user, today, check=check,
                                       asset_ids=[record_id] if kind == "asset" else None)
                    if s.kind == kind and s.record_id == int(record_id)), None)
    if current is None:
        raise SuggestionError("That suggestion is no longer current.")
    row = SuggestionDismissal(check_key=check, fingerprint=current.fingerprint, reason=reason,
                              until=None if mode == "change" else today + timedelta(days=int(mode)),
                              dismissed_by=user.email[:254], dismissed_at=utcnow())
    if kind == "asset":
        row.asset_id = current.record_id
    else:
        row.licence_product_id = current.record_id
    db.add(row)
    db.flush()
    until = "until something changes" if row.until is None else f"until {_fmt(row.until)}"
    audit.record(db, user.email, "update", "asset" if kind == "asset" else "licence", current.record_id,
                 f"Dismissed the suggestion {CHECKS[check].label.lower()} {until}: {reason}"[:500])
    return row


def _audit_target(subject: str) -> tuple[str, int | None]:
    """Where an identity dismissal is audited: the person, the app's asset, or the directory."""
    kind, _, rest = subject.partition(":")
    target_id = parse_id(rest)
    if kind == "person" and target_id is not None:
        return "user", target_id
    if kind == "app" and target_id is not None:
        return "directory_app", target_id
    return "directory", None


def _dismiss_identity(db: Session, user: User, check: str, subject: str | None, reason: str, mode: str,
                      today: date) -> SuggestionDismissal:
    """dismiss() for an identity suggestion: its record is the subject key (3.6.0, #422)."""
    subject = (subject or "").strip()
    current = next((s for s in compute(db, user, today, check=check)
                    if s.kind == IDENTITY_KIND and s.extra.get("subject") == subject), None) if subject else None
    if current is None:
        raise SuggestionError("That suggestion is no longer current.")
    row = SuggestionDismissal(check_key=check, fingerprint=current.fingerprint, reason=reason, subject_key=subject,
                              until=None if mode == "change" else today + timedelta(days=int(mode)),
                              dismissed_by=user.email[:254], dismissed_at=utcnow())
    db.add(row)
    db.flush()
    until = "until something changes" if row.until is None else f"until {_fmt(row.until)}"
    entity, entity_id = _audit_target(subject)
    audit.record(db, user.email, "update", entity, entity_id,
                 f"Dismissed the suggestion {CHECKS[check].label.lower()} for {current.name} {until}: {reason}"[:500])
    return row


def _can_restore_identity(db: Session, user: User, row: SuggestionDismissal) -> bool:
    """Tag-limited readers may restore an identity dismissal only when its subject is within their scope (#1063)."""
    if not can_dismiss(db, user, IDENTITY_KIND):
        return False
    if access.limit_for(db, user) is None:
        return True
    subject = row.subject_key or ""
    kind, _, rest = subject.partition(":")
    if kind == "app":
        app_id = parse_id(rest)
        if app_id is None:
            return False
        from app.models import DirectoryApp

        with access.unlimited(db):
            app_row = db.get(DirectoryApp, app_id)
        if app_row is None or app_row.asset_id is None:
            return False
        return bool(_visible_assets(db, user, [app_row.asset_id]))
    with access.unlimited(db):
        found = [s for s in _identity(db, utcnow(), thresholds(db)["dormant_admin"]) if s.check == row.check_key]
    return any(s.extra.get("subject") == subject for s in _identity_for(db, user, found))


def restore(db: Session, user: User, dismissal_id: int) -> None:
    """Bring a dismissed suggestion back by removing its dismissal. Audited; flushes."""
    with access.unlimited(db):
        row = db.get(SuggestionDismissal, int(dismissal_id))
    if row is not None and row.subject_key is not None:  # 3.6.0: an identity suggestion
        if not _can_restore_identity(db, user, row):
            raise SuggestionError("That dismissal does not exist.")
        db.execute(delete(SuggestionDismissal).where(SuggestionDismissal.id == row.id))
        db.flush()
        entity, entity_id = _audit_target(row.subject_key)
        audit.record(db, user.email, "update", entity, entity_id,
                     f"Brought back the suggestion {CHECKS.get(row.check_key, CHECKS['leaver']).label.lower()}")
        return
    kind = "asset" if row is not None and row.asset_id is not None else "licence_product"
    rid = (row.asset_id if kind == "asset" else row.licence_product_id) if row is not None else None
    if row is None or rid is None or not can_dismiss(db, user, kind) or (kind == "asset" and not _visible_assets(db, user, [rid])):
        raise SuggestionError("That dismissal does not exist.")
    db.execute(delete(SuggestionDismissal).where(SuggestionDismissal.id == row.id))
    db.flush()
    audit.record(db, user.email, "update", "asset" if kind == "asset" else "licence", rid,
                 f"Brought back the suggestion {CHECKS.get(row.check_key, CHECKS['leaver']).label.lower()}")


# ------------------------------------------------------------------ weekly digest
def weekly(db: Session, today: date | None = None, now: datetime | None = None) -> int:
    """One notification of kind "suggestions" to each active person (not Staff) with at least one current
    suggestion they may see (call 6). Companies in Setup Mode (#697) are skipped. Returns how many were made."""
    from app.platform.services import implementation_mode

    today, now = today or today_utc(), now or utcnow()
    paused_companies = implementation_mode.active_company_ids(db)
    # The estate-wide checks are the same for everyone; only the access rules differ per person (#402). The inbox
    # evaluation (3.12.0) files the same list, so it is worked out once.
    base = _all(db, today, now, thresholds(db), None)
    _evaluate_inbox(db, today, now, base)
    with access.unlimited(db):
        people = (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
                  .filter(User.is_active.is_(True), SignInAccount.role.notin_(["staff"])).all())
    ids = [
        p.id
        for p in people
        if p.company_id not in paused_companies and compute(db, p, today, now, _base=base)
    ]
    return len(notifications.emit(db, ids, "suggestions", "weekly", None, None, now=now,
                                       queue_emails=True)) if ids else 0


def _evaluate_inbox(db: Session, today: date, now: datetime, base: list[Suggestion]) -> None:
    """3.12.0 (#522 Slice 3B): bring the governance inbox (the ``suggestions`` table) up to date before the digest.
    In a savepoint, so a failing rule is logged and never stops the digest."""
    import logging

    from app.collaboration.services import suggestion_inbox

    try:
        with db.begin_nested():
            suggestion_inbox.evaluate(db, today=today, now=now, legacy_base=base)
    except Exception:  # noqa: BLE001 - the digest still goes out; the error is in the log
        logging.getLogger(__name__).exception("suggestions: the inbox evaluation failed")


def list_suggestions(db: Session, company_id, **filters) -> dict:
    """The stored governance suggestions (3.12.0, #522 Slice 3B): app/collaboration/services/suggestion_inbox.py
    ``list_suggestions``, here so callers (the Slice 3A MCP tool) find it beside the checks."""
    from app.collaboration.services import suggestion_inbox

    return suggestion_inbox.list_suggestions(db, company_id, **filters)


def accept_suggestion(db: Session, suggestion_id: int, actor, overrides: dict | None = None, **kw):
    """Apply a stored proposal to its record (3.12.0, #522 Slice 3C): app/collaboration/services/suggestion_actions.py."""
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.accept_suggestion(db, suggestion_id, actor, overrides, **kw)


def dismiss_suggestion(db: Session, suggestion_id: int, actor, reason: str | None = None, **kw):
    """Dismiss a stored suggestion (3.12.0, #522 Slice 3C): app/collaboration/services/suggestion_actions.py."""
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.dismiss_suggestion(db, suggestion_id, actor, reason, **kw)


def snooze_suggestion(db: Session, suggestion_id: int, actor, days: int = 30, **kw):
    """Snooze a stored suggestion (3.12.0, #522 Slice 3C): app/collaboration/services/suggestion_actions.py."""
    from app.collaboration.services import suggestion_actions

    return suggestion_actions.snooze_suggestion(db, suggestion_id, actor, days, **kw)


__all__ = ["CHECKS", "Check", "Suggestion", "SuggestionError", "SNOOZE_DAYS", "MAX_REASON", "thresholds",
           "threshold_fields", "save_thresholds", "can_view", "can_dismiss", "compute", "for_asset", "counts",
           "narrow", "asset_marks", "is_dismissed", "dismiss", "restore", "weekly", "list_suggestions",
           "accept_suggestion", "dismiss_suggestion", "snooze_suggestion"]
