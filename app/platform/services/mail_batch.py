"""Keep the original audience of a scheduled mail job across worker retries.

The CLI also runs directly, without a queue job. A worker binds its claimed job
only for this invocation. Store identifiers, never message text, in its payload.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256

from sqlalchemy.orm import Session

from app.models import Job

_current: ContextVar[Job | None] = ContextVar("scheduled_mail", default=None)


@contextmanager
def scheduled(job: Job | None):
    token = _current.set(job)
    try:
        yield
    finally:
        _current.reset(token)


def more_attempts() -> bool:
    """Avoid repeated support mail while a scheduled delivery can still recover."""
    job = _current.get()
    return job is not None and job.attempts < job.max_attempts


def snapshot(db: Session, name: str, keys: list) -> set:
    """Commit the first selection before sending. Recheck visibility on every attempt."""
    job = _current.get()
    if job is None:
        return set(keys)
    if name not in job.payload:
        row = db.query(Job).filter_by(id=job.id, state="running", locked_by=job.locked_by).with_for_update().one()
        row.payload = {**row.payload, name: keys}
        db.commit()
        job.payload = row.payload
    return set(job.payload[name])


def audience(db: Session, source: int, batch: str, addresses) -> set[str]:
    """Restrict a retry to the same batch and recipients, even if a list changed."""
    keys = {address: sha256(f"{batch}:{address.lower()}".encode()).hexdigest() for address in addresses}
    original = snapshot(db, f"audience:{source}", list(keys.values()))
    return {address for address, key in keys.items() if key in original}
