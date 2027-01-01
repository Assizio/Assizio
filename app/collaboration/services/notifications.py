"""The notification centre (#268, docs/NOTES-NOTIFY-SPEC.md calls 11 to 15; FINAL).

``emit`` writes one notification per recipient who can see the record, on the channel their preference (or the
organisation default) names: in the register, by email, both, off, or held for the daily digest. A notification stores
the kind, the event, the actor and the record's id only. ``visible`` and ``unread_count`` check access again, so a
notification whose record the reader can no longer see is neither shown nor counted. Functions flush; callers commit.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import AppSetting, Comment, Notification, NotificationPreference, User, utcnow
from app.platform.services import app_settings, audit, companies, entitlements
from app.collaboration.services import records
from app.register.services.entra_states import LEAVER_STATES

CHANNELS = ("app", "email", "both", "off", "digest")
CHANNEL_LABELS = {"app": "In the register", "email": "Email", "both": "Both", "off": "Off", "digest": "Daily digest"}
DEFAULTS_KEY = "notifications.defaults"
KEEP_DAYS = 90
EMAIL_JOB = "notifications.emails"  # the job kind that sends the emails of notifications written in a request (#489)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class KindInfo:
    label: str
    default: str
    admins_only: bool = False
    staff: bool = False  # Staff receive this kind for their own items (call 15)


KINDS: dict[str, KindInfo] = {
    "mention": KindInfo("Mentions", "both"),
    "reply": KindInfo("Replies to your comments", "app"),
    "followed": KindInfo("Records you follow", "app"),
    "service_desk": KindInfo("Service desk requests", "app"),
    "coverage_gap": KindInfo("Coverage gaps", "email"),
    "warranty": KindInfo("Warranties ending", "email"),
    "renewal": KindInfo("Renewals due", "email"),
    "owner_confirmation": KindInfo("Owner confirmations due", "email", staff=True),
    "leaver": KindInfo("Leavers still holding assets", "email"),
    "connector_failure": KindInfo("Connector failures", "app", admins_only=True),
    "whats_new": KindInfo("What's new", "app"),
    "checkout": KindInfo("Check-outs", "app", staff=True),
    "suggestions": KindInfo("Weekly suggestions", "app"),  # #97
    "token_expiry": KindInfo("API tokens about to expire", "both", admins_only=True),  # #540
    "credential_expiry": KindInfo("Expiring identity credentials", "both"),  # #967
}
# Kinds that only the email and coverage gap alerts of Assizio Intelligence send: a register without it offers no choice
# for them (#1006).
ALERT_KINDS = frozenset({"coverage_gap", "warranty", "renewal", "owner_confirmation", "leaver"})
# Kinds that only Assizio Identity sends (#967).
IDENTITY_KINDS = frozenset({"credential_expiry"})
EVENTS = {  # event -> words shown (with the actor and the record name added by the page)
    "in_transit": "sent you an asset",
    "mentioned": "mentioned you on",
    "replied": "replied on",
    "commented": "commented on",
    "request_sent": "Your service desk request was sent for",
    "request_closed": "closed the service desk request for",
    "request_confirmed": "The next sync confirmed the change to",
    "request_present": "The next sync still lists",
    "offboarding_discrepancy": "Offboarding discrepancy — access is active for",
    "offboarding_declined": "declined an offboarding handover for",
    "due": "needs attention:",
    "return_due": "Due back soon:",  # 3.13.0 (#202): the loan reminder
    "return_overdue": "Overdue for return:",  # 3.13.0 (#202): the overdue notice
    "failed": "failed:",
    "released": "A new version is available:",
    "weekly": "Your weekly suggestions are ready.",
    "expiring": "An API token is about to expire.",
    "credential_expired": "An identity credential or SAML certificate has expired.",
    "credential_30d": "An identity credential expires within 30 days.",
    "credential_60d": "An identity credential expires within 60 days.",
    "credential_90d": "An identity credential enters the 90-day renewal horizon.",
}
# Events with no record: the whole sentence and where it leads.
STANDALONE = {
    ("checkout", "in_transit"): ("An asset is on its way to you. Confirm receipt when it arrives.",
                                 "/my-assets", "My items"),
    ("connector_failure", "failed"): ("A connector sync or Microsoft 365 import failed.", "/integrations", "Connectors"),
    ("whats_new", "released"): ("A new version is available. See what is new.", "/whats-new", "What's new"),
    ("suggestions", "weekly"): ("Your weekly suggestions are ready.", "/suggestions", "Suggestions"),
    ("token_expiry", "expiring"): ("An API token expires within 14 days. Rotate it or replace it.", "/admin/tokens",
                                   "API tokens"),
    ("credential_expiry", "credential_expired"): (
        "An identity credential or SAML certificate has expired. Review the Credential Resiliency Calendar.",
        "/directory/credentials",
        "Credentials",
    ),
    ("credential_expiry", "credential_30d"): (
        "An identity credential expires within 30 days. Rotate it to prevent an outage.",
        "/directory/credentials",
        "Credentials",
    ),
    ("credential_expiry", "credential_60d"): (
        "An identity credential expires within 60 days. Schedule rotation in the Credential Resiliency Calendar.",
        "/directory/credentials",
        "Credentials",
    ),
    ("credential_expiry", "credential_90d"): (
        "An identity credential enters the 90-day renewal horizon. Review the Credential Resiliency Calendar.",
        "/directory/credentials",
        "Credentials",
    ),
}
NO_ACTOR = ("due", "request_sent", "request_confirmed", "request_present", "offboarding_discrepancy", "return_due", "return_overdue")  # the register speaks, not a person


def sentence(event: str, actor: str, record: str) -> str:
    """One readable sentence from the parts describe() draws from the current record."""
    if event == "due":
        return f"{record} needs attention." if record else "Something needs attention."
    words = EVENTS.get(event, "")
    parts = [words, record] if event in NO_ACTOR else [actor or "Someone", words, record]
    return " ".join(p for p in parts if p).rstrip(":") + "."


def offered_kinds() -> list[str]:
    """The kinds this register can send, in the order shown."""
    alerts = entitlements.active_can_read(entitlements.INTELLIGENCE)
    ident_on = entitlements.active_can_read(entitlements.IDENTITY)
    return [
        kind
        for kind in KINDS
        if (alerts or kind not in ALERT_KINDS) and (ident_on or kind not in IDENTITY_KINDS)
    ]


def defaults(db: Session) -> dict[str, str]:
    raw = app_settings.get(db, DEFAULTS_KEY, {}) or {}
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, str] = {}
    for kind, info in KINDS.items():
        val = raw.get(kind)
        out[kind] = val if isinstance(val, str) and val in CHANNELS else info.default
    return out


def save_defaults(db: Session, values: dict[str, str], actor: str) -> list[str]:
    bad = [k for k, v in values.items() if k not in KINDS or v not in CHANNELS]
    if bad:
        return ["Choose a channel from the list for every kind."]
    row = db.get(AppSetting, DEFAULTS_KEY) or AppSetting(key=DEFAULTS_KEY)
    row.value = defaults(db) | values  # a kind the form did not offer keeps its channel
    row.updated_at, row.updated_by = utcnow(), actor[:254]
    db.add(row)
    db.flush()
    audit.record(db, actor, "update", "setting", None, "Changed the organisation's notification defaults")
    return []


def preferences(db: Session, user: User) -> dict[str, str]:
    """The person's channel per kind: their own choice, else the organisation default."""
    chosen = {p.kind: p.channel for p in db.query(NotificationPreference).filter_by(user_id=user.id)}
    base = defaults(db)
    return {kind: chosen.get(kind, base[kind]) for kind in KINDS}


def save_preferences(db: Session, user: User, values: dict[str, str]) -> list[str]:
    if any(k not in KINDS or v not in CHANNELS for k, v in values.items()):
        return ["Choose a channel from the list for every kind."]
    existing = {p.kind: p for p in db.query(NotificationPreference).filter_by(user_id=user.id)}
    for kind, channel in values.items():
        row = existing.get(kind) or NotificationPreference(user_id=user.id, kind=kind)
        row.channel = channel
        db.add(row)
    db.flush()
    return []


def _staff_owns(db: Session, user: User, kind: str, record_id: int) -> bool:
    """For Staff: the record is an asset they own (personally or through a team), hold or look after."""
    if kind != "asset":
        return False
    from app.collaboration.services import confirmations
    from app.models import Asset
    from app.platform.services import access

    with access.unlimited(db):
        asset = db.get(Asset, int(record_id))
    if asset is None:
        return False
    if user.id in (asset.owner_id, asset.assigned_user_id, asset.custodian_id):
        return True
    if not (asset.owner_group or "").strip():
        return False
    role = confirmations.owner_role(db, asset, user)
    return role is not None and role[0] == confirmations.KIND_OWNER


def _may_see(db: Session, user: User, kind: str, record_id: int) -> bool:
    target = records.KINDS.get(kind)
    if target is None:
        return False
    record = db.get(target.model, record_id)
    if record is None or getattr(record, "company_id", user.company_id) != user.company_id:
        return False
    if getattr(user, "role", None) == "staff":
        return _staff_owns(db, user, kind, record_id)
    return records.can_see(db, user, kind, record_id)


def may_receive(db: Session, user: User, kind: str) -> bool:
    info = KINDS[kind]
    role = getattr(user, "role", None)
    if not getattr(user, "is_active", False) or role is None:
        return False
    if info.admins_only and role != "admin":
        return False
    if role == "staff" and not info.staff:
        return False
    if kind in IDENTITY_KINDS:
        from app.platform.services import permissions

        if not permissions.can(db, user, "apps", "view"):
            return False
    return True


def _mail_default(db: Session):
    """The real mailer, built from the environment settings and the stored branding (#391). Only called when a
    recipient chose email, so a register that never uses the channel never loads it."""
    from app import config
    from app.platform.services import branding, site
    from app.collaboration.services import notification_mail

    settings = config.get_settings()
    return notification_mail.mailer(db, settings.encryption_key, branding.load(db, settings, check_files=False),
                                    site.register_address(db))


def emit(db: Session, user_ids: Iterable[int], kind: str, event: str, record: tuple[str, int] | None = None,
         actor: User | None = None, comment_id: int | None = None, request_id: int | None = None,
         now: datetime | None = None, mailer=None, emailed_by_caller: bool = False,
         defer_email: bool = False, queue_emails: bool = False,
         release_version: str | None = None) -> list[Notification]:
    """One notification per recipient (never the actor) who may receive the kind and, when there is a record, can see
    it. The email channel sends through ``mailer(user, notification)`` (the register's own mailer when none is given,
    #391). An email-only notification is marked read only once its email was sent; when email is off, incomplete or
    refused it stays unread in the register, so "Email" never drops a notification. ``emailed_by_caller`` is for the
    alert jobs that send their own email for the same event: nothing more is sent here and an email-only
    notification is read on arrival, as before. ``defer_email`` writes the notifications and sends nothing: the caller
    queues a job that calls ``send_emails`` later (#347), and email-only rows stay unread until then. ``queue_emails``
    is ``defer_email`` plus that job, queued here in the caller's transaction, so no email leaves before the caller
    commits and none waits on the mail server (#489). The people and their choices are read in bulk, not one by one.
    ``release_version`` is the version a What's new notification announces (#429)."""
    assert kind in KINDS and event in EVENTS
    now = now or utcnow()
    wanted = [uid for uid in dict.fromkeys(int(u) for u in user_ids) if actor is None or uid != actor.id]
    if not wanted:
        return []
    users = {u.id: u for u in db.query(User).filter(User.id.in_(wanted))}
    return _emit_records(db, users, [(uid, record, request_id) for uid in wanted], kind, event, now,
                         actor=actor, comment_id=comment_id, mailer=mailer, emailed_by_caller=emailed_by_caller,
                         defer_email=defer_email, queue_emails=queue_emails, release_version=release_version)


def emit_offboarding_discrepancies(db: Session, company_id: int, changes: Iterable[tuple[int, int, int | None]]) -> None:
    """Queue each reviewer, departing person and optional ticket together with the sync transaction."""
    from itertools import batched

    from app.models import CustomRole

    now = utcnow()
    for batch in batched(changes, 1000):
        # Re-read both sides in the case's company. Keep records and roles in the identity map for _may_see.
        ids = {i for uid, pid, _ in batch for i in (uid, pid)}
        users = {u.id: u for u in db.query(User).filter(User.id.in_(ids), User.company_id == company_id)
                 .populate_existing()}
        roles = {u.custom_role_id for u in users.values() if u.custom_role_id}
        loaded = db.query(CustomRole).filter(CustomRole.id.in_(roles)).populate_existing().all() if roles else []
        targets = [(uid, ("person", pid), request_id) for uid, pid, request_id in batch
                   if uid != pid and uid in users and pid in users and users[uid].entra_account_state not in LEAVER_STATES]
        if targets:
            _emit_records(db, users, targets, "leaver", "offboarding_discrepancy", now, queue_emails=True)
        del loaded


def _emit_records(db: Session, users: dict[int, User],
                  targets: Sequence[tuple[int, tuple[str, int] | None, int | None]], kind: str, event: str,
                  now: datetime, *, actor: User | None = None, comment_id: int | None = None, mailer=None,
                  emailed_by_caller: bool = False, defer_email: bool = False, queue_emails: bool = False,
                  release_version: str | None = None) -> list[Notification]:
    wanted = sorted({uid for uid, _, _ in targets})
    chosen = {p.user_id: p.channel for p in
              db.query(NotificationPreference).filter(NotificationPreference.kind == kind,
                                                      NotificationPreference.user_id.in_(wanted))}
    fallback = defaults(db)[kind]
    made: list[Notification] = []
    by_row: dict[int, tuple[User, str]] = {}
    for uid, record, request_id in targets:
        user = users.get(uid)
        if user is None or not may_receive(db, user, kind):
            continue
        if record is not None and not _may_see(db, user, *record):
            continue
        if record is not None and comment_id is not None and not records.same_side(db, actor, user, record[0]):
            continue  # on a shared team, another company's people never hear of the comment (#1008)
        channel = chosen.get(uid, fallback)
        if channel not in CHANNELS:
            channel = fallback
        if channel == "off":
            continue
        row = Notification(user_id=uid, kind=kind, event=event, actor_id=actor.id if actor else None,
                           comment_id=comment_id, request_id=request_id, created_at=now, digest=channel == "digest",
                           release_version=release_version,
                           read_at=now if channel == "email" and emailed_by_caller else None,
                           **(records.refs(*record) if record else {}))
        db.add(row)
        made.append(row)
        by_row[id(row)] = (user, channel)
    db.flush()
    if emailed_by_caller:
        return made
    if queue_emails:
        wanted = [row.id for row in made if by_row[id(row)][1] in ("email", "both")]
        if wanted:
            from app.platform.services import jobs

            jobs.enqueue(db, EMAIL_JOB, {"ids": wanted}, actor="notifications")
        return made
    if defer_email:
        return made
    _send_rows(db, [(by_row[id(row)][0], by_row[id(row)][1], row) for row in made], mailer, now)
    db.flush()
    return made


def _send_rows(db: Session, items: list[tuple[User, str, Notification]], mailer, now: datetime) -> int:
    """Email each (user, channel, row) whose channel is email or both; an email-only row is read once its email went
    out. A mail failure is logged, never raised. Returns how many emails were sent."""
    send = mailer
    sent_count = 0
    for user, channel, row in items:
        if channel not in ("email", "both"):
            continue
        if send is None:
            send = _mail_default(db)
        try:
            sent = send(user, row) is not False  # a mailer that returns nothing is taken to have sent
        except Exception:  # noqa: BLE001 - a mail failure must never undo the notification
            log.warning("notification email to user %s failed", user.id, exc_info=True)
            sent = False
        if sent:
            sent_count += 1
            if channel == "email":
                row.read_at = now
    return sent_count


def send_emails(db: Session, notification_ids: Iterable[int], mailer=None, now: datetime | None = None,
                *, checkpoint=None) -> int:
    """The emails for notifications written earlier with ``emit(..., defer_email=True)`` (#347), from a job. Each
    recipient's channel is read again now. An email-only notification already read was emailed before, so a repeated
    call skips it; one left unread because email was off or failed is tried again. Flushes; the caller commits."""
    now = now or utcnow()
    rows = db.query(Notification).filter(Notification.id.in_([int(i) for i in notification_ids])).all()
    if not rows:
        return 0
    users = {u.id: u for u in db.query(User).filter(User.id.in_({r.user_id for r in rows}))}
    pairs = {(p.user_id, p.kind): p.channel for p in db.query(NotificationPreference).filter(
        NotificationPreference.user_id.in_(list(users)), NotificationPreference.kind.in_({r.kind for r in rows}))}
    fallback = defaults(db)
    items = []
    for row in sorted(rows, key=lambda r: r.id):
        user = users.get(row.user_id)
        if user is None or row.kind not in KINDS or not _shown(db, user, row):
            continue
        channel = pairs.get((row.user_id, row.kind), fallback[row.kind])
        if channel not in CHANNELS:
            channel = fallback[row.kind]
        if channel == "email" and row.read_at is not None:
            continue
        if channel in ("email", "both"):
            items.append((user, channel, row))
    count = 0
    for item in items:
        accepted = _send_rows(db, [item], mailer, now)
        if checkpoint:
            checkpoint(item[2].id, bool(accepted))
        count += accepted
    db.flush()
    return count


def _shown(db: Session, user: User, row: Notification, cache: dict | None = None) -> bool:
    # #394: unknown/retired kinds are skipped and known kinds are re-checked so a demoted Admin stops seeing admin-only kinds.
    if row.kind not in KINDS or not may_receive(db, user, row.kind):
        return False
    if row.event == "offboarding_discrepancy" and user.entra_account_state in LEAVER_STATES:
        return False
    where = records.kind_of(row)
    if where is None:
        return True
    if getattr(user, "role", None) == "staff" and not KINDS.get(row.kind, KindInfo("", "app")).staff:
        return False
    if row.team_id is not None and row.comment_id is not None:  # another company's comment on a shared team (#1008)
        comment = db.get(Comment, row.comment_id)
        if comment is not None and not records.can_see_comment(db, user, comment):
            return False
    if cache is None:
        return _may_see(db, user, where[0].key, where[1])
    # Many notifications point at the same record; one answer per record for the whole scan (#402).
    key = (where[0].key, where[1])
    if key not in cache:
        cache[key] = _may_see(db, user, where[0].key, where[1])
    return cache[key]


def visible_query(db, user, kind=None, unread_only=False):
    """Resolve record permissions before paging, including Staff team ownership."""
    from sqlalchemy import func, or_, select

    from app.models import Asset, Team, TeamMember
    from app.platform.services import permissions
    from app.register.services.search_scope import scope_for

    scope = scope_for(user)
    allowed = [k for k in KINDS if may_receive(db, user, k)]
    q = db.query(Notification).filter(Notification.user_id == user.id, Notification.kind.in_(allowed))
    if user.entra_account_state in LEAVER_STATES:
        q = q.filter(Notification.event != "offboarding_discrepancy")
    if kind in KINDS:
        q = q.filter(Notification.kind == kind)
    if unread_only:
        q = q.filter(Notification.read_at.is_(None))
    for key, record in records.KINDS.items():
        col = getattr(Notification, record.column)
        if user.role == "staff" and key == "asset":
            from sqlalchemy import and_

            names = select(Team.name_key).join(TeamMember).where(TeamMember.user_id == user.id)
            permitted = select(Asset.id).where(Asset.company_id == user.company_id, or_(
                Asset.owner_id == user.id, Asset.assigned_user_id == user.id, Asset.custodian_id == user.id,
                and_(Asset.owner_id.is_(None), func.lower(func.btrim(Asset.owner_group)).in_(names))))
        elif not permissions.can(db, user, record.area):
            q = q.filter(col.is_(None))
            continue
        else:
            permitted = select(record.model.id)
            if key == "asset":
                permitted = permitted.where(scope.asset_clause())
            elif hasattr(record.model, "company_id"):
                permitted = permitted.where(record.model.company_id == user.company_id)
            elif key == "licence_product":
                from app.m365.services import listing_guard

                permitted = permitted.where(listing_guard.tenant(db, user, record.model.tenant_id))
            elif key == "team":
                permitted = permitted.where(records.team_clause(db, user.company_id))
        q = q.filter(or_(col.is_(None), col.in_(permitted)))
    if companies.several(db):  # another company's comment on a team both have a part in (#1008)
        q = q.filter(or_(Notification.team_id.is_(None), Notification.comment_id.is_(None),
                         Notification.comment_id.in_(select(Comment.id).where(records.comment_clause(db, user)))))
    return q


def visible(db: Session, user: User, kind: str | None = None, unread_only: bool = False,
            limit: int = 200) -> list[Notification]:
    return (visible_query(db, user, kind, unread_only)
            .order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit).all())


def unread_count(db: Session, user: User) -> int:
    """Count every permitted unread row, even when the newest page is full."""
    if not db.query(Notification.id).filter(Notification.user_id == user.id, Notification.read_at.is_(None)).first():
        return 0
    return visible_query(db, user, unread_only=True).count()


def descriptions(db, rows):
    """Keep the visible records and actors in the session identity map throughout rendering."""
    ids = {User: {r.actor_id for r in rows if r.actor_id} | {r.user_id for r in rows}}
    for row in rows:
        where = records.kind_of(row)
        if where:
            ids.setdefault(where[0].model, set()).add(where[1])
    loaded = [item for model, keys in ids.items() if keys for item in db.query(model).filter(model.id.in_(keys))]
    result = [describe(db, row) for row in rows]
    del loaded
    return result


def mark_read(db: Session, user: User, ids: Iterable[int] | None = None, now: datetime | None = None) -> int:
    """Mark the person's own notifications read (all of them when ``ids`` is None). Never touches anyone else's."""
    q = db.query(Notification).filter(Notification.user_id == user.id, Notification.read_at.is_(None))
    if ids is not None:
        wanted = [int(i) for i in ids]
        if not wanted:
            return 0
        q = q.filter(Notification.id.in_(wanted))
    count = q.update({Notification.read_at: now or utcnow()}, synchronize_session=False)
    db.flush()
    return count


def housekeeping(db: Session, now: datetime | None = None) -> int:
    """Delete notifications older than KEEP_DAYS (call 14)."""
    cutoff = (now or utcnow()) - timedelta(days=KEEP_DAYS)
    count = db.query(Notification).filter(Notification.created_at < cutoff).delete(synchronize_session=False)
    db.flush()
    return count


def digest_due(db: Session, user: User) -> list[Notification]:
    """The person's notifications held for the daily digest, still visible to them."""
    rows = db.query(Notification).filter(Notification.user_id == user.id, Notification.digest.is_(True)).all()
    return [r for r in rows if _shown(db, user, r)]


def _release_line(row: Notification) -> tuple[str, str, str] | None:
    """#429: the sentence, link and link label of a What's new notification, naming its release and summary. The
    release is the one the notification recorded; an older notification, made before the version was recorded, takes
    the newest release dated on or before the day it was made. None when no release matches (the plain sentence)."""
    from app.platform.services import entitlements, whats_new

    releases = whats_new.for_edition(whats_new.load()[0], entitlements.active())
    if row.release_version:
        found = next((r for r in releases if r.version == row.release_version), None)
    else:
        made = row.created_at.date() if row.created_at else None
        found = next((r for r in releases if made is not None and r.date <= made), None)
    if found is None:
        return None
    return (f"Version {found.version} is available. {found.summary}", f"/whats-new#{found.anchor}", "What's new")


def describe(db: Session, row: Notification) -> dict:
    """What a page shows for one notification, drawn from the current record (never from stored text)."""
    actor = db.get(User, row.actor_id) if row.actor_id else None
    where = records.kind_of(row)
    name, link = "", ""
    if where is not None:
        kind, rid = where
        record = db.get(kind.model, rid)
        name, link = (records.name_of(record), kind.link(rid)) if record is not None else ("", "")
        if row.comment_id and link:
            link += f"#comment-{row.comment_id}"
    who = actor.display_name if actor else ("" if row.actor_id is None else "removed person")
    standalone = STANDALONE.get((row.kind, row.event)) if where is None else None
    if standalone and (row.kind, row.event) == ("whats_new", "released"):
        standalone = _release_line(row) or standalone
    reader = db.get(User, row.user_id)
    if where is not None and getattr(reader, "role", None) == "staff":
        link = "/my-assets"  # Staff open their own items there, never the asset page (call 15)
    return {"id": row.id, "kind": row.kind, "kind_label": KINDS.get(row.kind, KindInfo(row.kind, "app")).label,
            "actor": who, "words": EVENTS.get(row.event, ""), "record": name,
            "link": standalone[1] if standalone else link,
            "sentence": standalone[0] if standalone else sentence(row.event, who, name),
            "link_label": standalone[2] if standalone else "Open the record",
            "at": row.created_at, "read": row.read_at is not None}
