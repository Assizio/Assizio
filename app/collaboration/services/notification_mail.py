"""Notification emails (#268, docs/NOTES-NOTIFY-SPEC.md call 13; FINAL).

``mailer(db, encryption_key, branding)`` returns the function notifications.emit calls for the email channel; it sends
one short email naming the kind, the actor, the record's current name and a link, built when sent. ``send_digests``
sends each person one email listing their held notifications and clears them. Names are escaped in the HTML part by
mail.html_body; the subject is fixed text.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Notification, User
from app.platform.services import mail, mail_batch, run_lock, site
from app.platform.services.lock_ids import NOTIFICATIONS_DIGEST_LOCK_ID as ADVISORY_LOCK_ID
from app.collaboration.services import notifications


def _line(db: Session, row: Notification) -> str:
    seen = notifications.describe(db, row)
    return f"{seen['kind_label']}: {seen['sentence']}"


def mailer(db: Session, encryption_key: str, branding, base_url: str = ""):
    def send(user: User, row: Notification) -> bool:
        seen = notifications.describe(db, row)
        # #329: a link only when the register's address is set; never one built from the request.
        text = _line(db, row) + (f"\n\nOpen it: {base_url}{seen['link']}" if seen["link"] and base_url else "")
        heading = branding.organisation_name or branding.product_name
        message = mail.Message(to=user.email, subject=f"{branding.product_name}: {seen['kind_label']}"[:200],
                               text=text, html=mail.html_body(text, heading, branding.primary))
        return bool(mail.send_message(db, encryption_key, "notification", message, "notifications").ok)
    return send


def send_digests(db: Session, encryption_key: str, branding, base_url: str = "") -> tuple[int, int]:
    """One email per person with held notifications they can still see; returns (sent, failed)."""
    with run_lock.held(db, ADVISORY_LOCK_ID) as got_lock:
        if not got_lock:
            return 0, 0
        return _send_digests(db, encryption_key, branding, base_url)


def _send_digests(db: Session, encryption_key: str, branding, base_url: str = "") -> tuple[int, int]:
    from app.platform.services import implementation_mode

    paused_companies = implementation_mode.active_company_ids(db)
    sent = failed = 0
    base_url = base_url or site.register_address(db)  # #329: the stored address, or no link at all
    pending = db.query(Notification.id, Notification.user_id).filter(Notification.digest.is_(True)).all()
    if paused_companies and pending:
        # #697: skip users whose company is in Setup Mode so outbound digests stay paused during rollout.
        paused_users = {
            uid for (uid,) in db.query(User.id).filter(User.company_id.in_(paused_companies)).all()
        }
        pending = [row for row in pending if row.user_id not in paused_users]
    selected = mail_batch.snapshot(db, "digest", [row.id for row in pending])
    user_ids = {row.user_id for row in pending if row.id in selected}
    for uid in sorted(user_ids):
        user = db.get(User, uid)
        if user is None:
            continue
        rows = [row for row in notifications.digest_due(db, user) if row.id in selected]
        if rows:
            lines = "\n".join("- " + _line(db, r) for r in rows)
            heading = branding.organisation_name or branding.product_name
            text = f"Your notifications from the last day:\n\n{lines}"
            if base_url:
                text += f"\n\nSee them all: {base_url}/notifications"
            message = mail.Message(to=user.email, subject=f"{branding.product_name}: your daily digest",
                                   text=text, html=mail.html_body(text, heading, branding.primary))
            result = mail.send_message(db, encryption_key, "notification_digest", message, "notifications")
            sent, failed = (sent + 1, failed) if result.ok else (sent, failed + 1)
            if not result.ok:
                db.commit()  # persist EmailLog without clearing Notification.digest
                continue
            for row in rows:
                row.digest = False
        db.commit()  # #477: commit after each successful user send so a mid-run stop never resends
    return sent, failed
