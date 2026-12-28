"""Lifecycle stages: history, reasons, allowed transitions and time in stage (3.13.0, #201 End-to-end lifecycle workflows;
docs/LIFECYCLE-SPEC.md).

Rules:

- Every change of an asset's ``lifecycle_stage``, however it is made (the edit form, a bulk edit, the API, a sync, a
  repair, a move, a disposal), writes one ``AssetStageChange`` and sets ``Asset.stage_changed_at``. A ``before_flush``
  session listener does it, so no write path can forget. A new asset gets a first row with ``from_stage`` None.
- Who and why come from the session: ``stage_context(db, actor, reason)`` around the change (or ``set_actor`` for the
  rest of a request or job). With none set, the person whose access is installed on the session
  (app/platform/services/access.py ``install``) is the actor, else ``"system"``.
- A person may move an asset only along ``constants.STAGE_TRANSITIONS`` (``transition_error``). A connector sync is
  not held to the map: it reports what it sees. The listener records; it never refuses.
- An asset that moves out of Pending disposal to anything but Disposed leaves its open disposal batch. The same
  listener does it (after 3.19.1), so no write path can leave a member for a batch close to dispose of.
- Time in stage is ``now - stage_changed_at`` (``days_in_stage``); migration 0068 filled the column for existing assets.
"""
from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app import constants
from app.models import Asset, AssetStageChange, DisposalBatch, User, utcnow

ACTOR_KEY = "assizio_stage_actor"
REASON_KEY = "assizio_stage_reason"
NEXT_REASON_KEY = "assizio_stage_next_reason"  # one flush only (reason_for_next_flush)
REASON_MAX = 300
SYSTEM_ACTOR = "system"


def set_actor(db: Session, actor: str | None) -> None:
    """Name who changes stages on ``db`` for the rest of its life (a request or a job), e.g. ``"connector:intune"``."""
    if actor:
        db.info[ACTOR_KEY] = str(actor)[:254]
    else:
        db.info.pop(ACTOR_KEY, None)


@contextmanager
def stage_context(db: Session, actor: str | None = None, reason: str = "") -> Iterator[Session]:
    """Run a block whose stage changes are recorded with ``actor`` and ``reason``; the previous context comes back
    afterwards. The block should flush (or commit) before it ends so the rows carry this reason."""
    before = (db.info.get(ACTOR_KEY), db.info.get(REASON_KEY))
    if actor:
        db.info[ACTOR_KEY] = str(actor)[:254]
    db.info[REASON_KEY] = clean_reason(reason)
    try:
        yield db
    finally:
        for key, value in zip((ACTOR_KEY, REASON_KEY), before):
            if value is None:
                db.info.pop(key, None)
            else:
                db.info[key] = value


def reason_for_next_flush(db: Session, reason: object) -> None:
    """Give the stage changes of the next flush only this reason (a form that changes one asset's stage)."""
    db.info[NEXT_REASON_KEY] = clean_reason(reason)


def clean_reason(raw: object) -> str:
    """A reason as stored: one line, trimmed, at most REASON_MAX characters."""
    return " ".join(str(raw or "").split())[:REASON_MAX]


def stage_label(key: str | None) -> str:
    return constants.LIFECYCLE_STAGES.get(key or "", key or "")


def allowed_next(stage: str | None) -> tuple[str, ...]:
    """The stages a person may move an asset to from ``stage`` (every stage for a new asset or an unknown one)."""
    if stage not in constants.STAGE_TRANSITIONS:
        return tuple(constants.LIFECYCLE_STAGES)
    return constants.STAGE_TRANSITIONS[stage]


def transition_error(old: str | None, new: str) -> str | None:
    """None when a person may move an asset from ``old`` to ``new``; otherwise the message to show."""
    if new not in constants.LIFECYCLE_STAGES:
        return "Lifecycle stage must be one of the known stages."
    if old is None or old == new or old not in constants.STAGE_TRANSITIONS:
        return None
    if new in constants.STAGE_TRANSITIONS[old]:
        return None
    choices = ", ".join(stage_label(s) for s in constants.STAGE_TRANSITIONS[old]) or "none: this stage is final"
    return f"An asset cannot go from {stage_label(old)} to {stage_label(new)}. From {stage_label(old)} it can go to: " \
           f"{choices}."


def days_in_stage(asset: Asset, now: datetime | None = None) -> int | None:
    """Whole days since the asset entered its current stage; None when that is not known."""
    if asset.stage_changed_at is None:
        return None
    return max(0, ((now or utcnow()) - asset.stage_changed_at).days)


def history(db: Session, asset_id: int, limit: int = 50) -> list[AssetStageChange]:
    """The asset's stage changes, newest first."""
    return list(db.scalars(select(AssetStageChange).where(AssetStageChange.asset_id == asset_id)
                           .order_by(AssetStageChange.changed_at.desc(), AssetStageChange.id.desc()).limit(limit)))


def _actor(session: Session) -> str:
    actor = session.info.get(ACTOR_KEY)
    if actor:
        return actor
    from app.platform.services.access import INSTALLED_KEY

    user_id = session.info.get(INSTALLED_KEY)
    if user_id is not None:
        user = session.get(User, user_id)  # in the identity map for a request: no query
        if user is not None and getattr(user, "email", None):
            return str(user.email)[:254]
    return SYSTEM_ACTOR


def _leave_open_batch(session: Session, asset: Asset) -> None:
    """Take an asset that is no longer for disposal out of its open batch (a closed batch keeps its record)."""
    if asset.disposal_batch_id is None or asset.lifecycle_stage in ("pending_disposal", "disposed"):
        return
    # A core select on the connection: the reader's access limits must not hide the batch and leave the asset in it.
    batches = DisposalBatch.__table__
    status = session.connection().scalar(select(batches.c.status).where(batches.c.id == asset.disposal_batch_id))
    if status == "open":
        asset.disposal_batch_id = None


@event.listens_for(Session, "before_flush")
def _record_stage_changes(session: Session, _context, _instances) -> None:
    """One AssetStageChange per asset whose stage changed in this flush, its stage_changed_at, and out of an open
    disposal batch where the new stage calls for it."""
    changed: list[tuple[Asset, str | None]] = []
    for obj in session.new:
        if isinstance(obj, Asset):
            if not obj.lifecycle_stage:
                obj.lifecycle_stage = "in_use"  # the column default, set now so the first row can name it
            changed.append((obj, None))
    for obj in session.dirty:
        if not isinstance(obj, Asset):
            continue
        hist = inspect(obj).attrs.lifecycle_stage.history
        if not hist.has_changes():
            continue
        old = hist.deleted[0] if hist.deleted else None
        if old == obj.lifecycle_stage:
            continue
        changed.append((obj, old))
        _leave_open_batch(session, obj)
    if not changed:
        return
    now = utcnow()
    actor = _actor(session)
    once = session.info.pop(NEXT_REASON_KEY, None)
    reason = once if once is not None else session.info.get(REASON_KEY, "")
    for asset, old in changed:
        when = asset.stage_changed_at if (old is None and asset.stage_changed_at is not None) else now
        asset.stage_changed_at = when
        session.add(AssetStageChange(asset=asset, from_stage=old, to_stage=asset.lifecycle_stage, reason=reason,
                                     changed_at=when, changed_by=actor))


@event.listens_for(Session, "after_soft_rollback")
def _forget_reason(session: Session, _previous) -> None:
    """A form that failed and rolled back leaves no reason behind for the next flush."""
    session.info.pop(NEXT_REASON_KEY, None)
