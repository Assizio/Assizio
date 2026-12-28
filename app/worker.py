"""The worker: one long-lived process that runs the job queue and the recurring schedules (#411, 3.4.0).

``python -m app.cli worker`` (the ``worker`` service in compose.yaml, same image as the app) replaces the 19 host
cron lines. It runs:

- executor threads (``--concurrency``, default 2), each claiming a queued job with FOR UPDATE SKIP LOCKED and running
  its handler (app/platform/services/job_handlers.py);
- a tick every few seconds in the main thread: heartbeat, the schedules that are due (app/platform/services/job_schedule.py),
  orphaned jobs from a stopped worker, and, hourly, housekeeping.

Two workers are safe: a job is claimed by one, a schedule slot is enqueued once (unique ``slot_key``), and every job's
own service still takes its PostgreSQL advisory lock (app/platform/services/lock_ids.py). SIGTERM stops claiming and waits for the
jobs in hand (compose gives the service two minutes). The tick touches a file the container healthcheck reads.
"""
from __future__ import annotations

import logging
import os
import secrets
import signal
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.logging_setup import JOB
from app.platform.services import job_handlers, job_runs, job_schedule, jobs
from app import __version__

log = logging.getLogger("assizio.worker")

TICK_SECONDS = 5.0
POLL_SECONDS = 2.0
HOUSEKEEPING_EVERY = 3600.0
HEALTH_FILE = Path(os.environ.get("WORKER_HEALTH_FILE") or "/tmp/assizio-worker-alive")


def new_worker_id() -> str:
    return f"{socket.gethostname()[:40]}-{os.getpid()}-{secrets.token_hex(2)}"


_ACTIVE: set[int] = set()  # the jobs a thread of this process is working on right now: the only ones heartbeated (#488)
_ACTIVE_LOCK = threading.Lock()
WRITE_FIRST_WAIT = 1.0
WRITE_MAX_WAIT = 30.0


def active_job_ids() -> list[int]:
    with _ACTIVE_LOCK:
        return sorted(_ACTIVE)


def _persist(app, what: str, write, stop: threading.Event, wait):
    """Run ``write(db)`` in a short session of its own until it succeeds, pausing 1 s, 2 s, 4 s ... up to 30 s between
    tries (#488). A job whose result is not written stays ``running`` and would be run again by the reaper, and a
    schedule's ``active_key`` would hold its next slots back, so the write is not given up. It stops when ``stop`` is set
    (the job is then left to the reaper) and raises ``_Stopped``. ``wait(seconds)`` pauses and returns True when the
    worker was asked to stop; tests pass their own."""
    pause = WRITE_FIRST_WAIT
    attempt = 0
    while True:
        attempt += 1
        try:
            with app.state.session_factory() as db:
                return write(db)
        except Exception:  # noqa: BLE001 - the database may be restarting
            log.warning("%s could not be written (try %d); trying again in %.0f s", what, attempt, pause, exc_info=True)
        if wait(pause) or stop.is_set():
            raise _Stopped(what)
        pause = min(pause * 2, WRITE_MAX_WAIT)


class _Stopped(Exception):
    pass


def process(app, job_id: int, stop: threading.Event | None = None, wait=None, worker_id: str | None = None,
            attempt: int | None = None) -> None:
    """Run one claimed job's handler and record how it ended. Never raises.

    The job counts as active (heartbeated) from here to the end, including while its result is being written again
    after a failed write."""
    stop = stop or threading.Event()
    wait = wait or stop.wait
    factory = app.state.session_factory
    token = JOB.set(f"queue:{job_id}")
    with _ACTIVE_LOCK:
        _ACTIVE.add(job_id)
    try:
        with factory() as db:
            job = db.get(jobs.Job, job_id)
            if job is None:
                return
            owner = worker_id if worker_id is not None else job.locked_by
            fn = job_handlers.get_handler(job.kind)
            kind = job.kind
            db.expunge(job)  # the handler works in sessions of its own
            # Threads share a worker id. A later attempt may be running on a different thread.
            if attempt is None:
                attempt = job.attempts
            if not owner or not jobs.renew_claim(db, job_id, owner, attempt):
                log.warning("job %d (%s): lost claim before dispatch", job_id, kind)
                return

        def finish(ok: bool, message: str) -> bool:
            return _persist(
                app,
                f"job {job_id}: its result",
                lambda db: jobs.finish(db, job_id, ok, message, worker_id=owner),
                stop,
                wait,
            )

        if fn is None:
            finish(False, f"No handler for the job kind {kind}.")
            return
        from app.platform.services import entitlements

        try:
            with entitlements.bind(entitlements.current(app)):
                outcome = fn(app, job)
        except Exception as exc:  # noqa: BLE001 - recorded, retried, then alerted when the attempts are used up
            raised = type(exc).__name__
            log.error("job %d (%s) raised %s", job_id, kind, raised, exc_info=True)
            again = _persist(
                app,
                f"job {job_id}: its failure",
                lambda db: jobs.retry_or_fail(
                    db, job_id, f"Stopped with an unexpected error ({raised}).", worker_id=owner
                ),
                stop,
                wait,
            )
            if again is False:
                _alert(app, kind, f"queue job {kind} failed after its last try ({raised})")
            elif again is None:
                log.warning("job %d (%s): lost lock before its failure could be recorded", job_id, kind)
            return
        if not finish(outcome.ok, outcome.message):
            log.warning("job %d (%s): lost lock before its result could be recorded", job_id, kind)
            return
        log.info("job %d (%s) %s", job_id, kind, "succeeded" if outcome.ok else "failed",
                 extra={"outcome": "ok" if outcome.ok else "failed"})
    except _Stopped:
        log.error("job %d: the worker stopped before its result was recorded; the reaper will deal with it", job_id)
    except Exception:  # noqa: BLE001 - the queue's own bookkeeping failed (the database went away): the reaper cleans up
        log.error("job %d: its result could not be recorded", job_id, exc_info=True)
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(job_id)
        JOB.reset(token)


def _alert(app, kind: str, message: str) -> None:
    """A queued job failed for good: one job_runs row, and the support accounts are emailed (app/platform/services/job_runs.py)."""
    try:
        with app.state.session_factory() as db:
            job_runs.record(db, f"queue-{kind}"[:40], jobs.utcnow(), 1, 0, message, app.state.settings)
            db.commit()
    except Exception:  # noqa: BLE001
        log.error("a failed job could not be recorded", exc_info=True)


def run_pending(app, worker_id: str = "drain", limit: int = 1000) -> int:
    """Claim and run due jobs one after another until none is due. Used by ``worker --once`` and the tests."""
    done = 0
    while done < limit:
        with app.state.session_factory() as db:
            job = jobs.claim(db, worker_id)
            claim = (job.id, job.attempts) if job else None
        if claim is None:
            return done
        process(app, claim[0], worker_id=worker_id, attempt=claim[1])
        done += 1
    return done


def tick(app, worker_id: str, schedule: bool = True, housekeeping: bool = False) -> None:
    """One pass of the main loop's work. Each part is on its own, so one failure does not stop the rest."""
    factory = app.state.session_factory
    steps: list[tuple[str, Callable[[Session], Any]]] = [
        ("heartbeat", lambda db: jobs.heartbeat(db, worker_id, __version__, job_ids=active_job_ids()))
    ]
    if schedule:
        from app.platform.services import entitlements

        steps.append(("schedules", lambda db: job_schedule.enqueue_due(db, state=entitlements.current(app))))
    steps.append(("reaper", _reap(app)))
    if housekeeping:
        steps += [("housekeeping", jobs.prune), ("announcement of a new version", _announce)]
    heartbeat_ok = False
    for name, step in steps:
        try:
            with factory() as db:
                step(db)
            if name == "heartbeat":
                heartbeat_ok = True
        except Exception:  # noqa: BLE001 - the database may be restarting; the next tick tries again
            log.error("worker %s failed", name, exc_info=True)
    if heartbeat_ok:
        try:
            HEALTH_FILE.touch()
        except OSError:
            pass


def _announce(db: Session) -> None:
    """Tell people that a new version is running (#1006). The worker restarts with every upgrade and its first tick runs
    the hourly steps, so nobody has to open What's new first. A version already announced is one short read."""
    from app.platform.services import whats_new

    whats_new.announce(db)
    db.commit()


def _reap(app):
    def step(db) -> None:
        for job in jobs.reap(db):
            _alert(app, job.kind, f"queue job {job.kind} was lost with its worker and has no tries left")
    return step


def run(app, concurrency: int = 2, schedule: bool = True, tick_seconds: float = TICK_SECONDS,
        stop: threading.Event | None = None, install_signals: bool = True) -> int:
    """Run until ``stop`` is set (or SIGTERM / SIGINT). Returns 0."""
    stop = stop or threading.Event()
    worker_id = new_worker_id()
    if install_signals and threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGINT"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_: stop.set())
    log.info("worker %s starting (concurrency %d, schedules %s)", worker_id, concurrency, "on" if schedule else "off")

    def executor() -> None:
        while not stop.is_set():
            try:
                with app.state.session_factory() as db:
                    job = jobs.claim(db, worker_id)
                    claim = (job.id, job.attempts) if job else None
            except Exception:  # noqa: BLE001 - the database may be restarting
                log.error("worker could not claim a job", exc_info=True)
                stop.wait(POLL_SECONDS * 2)
                continue
            if claim is None:
                stop.wait(POLL_SECONDS)
                continue
            process(app, claim[0], stop, worker_id=worker_id, attempt=claim[1])

    threads = [threading.Thread(target=executor, name=f"job-executor-{i}", daemon=True) for i in range(max(1, concurrency))]
    for thread in threads:
        thread.start()
    last_housekeeping = float("-inf")  # the first tick is an hourly one, however long the server has been up (#1006)
    while not stop.is_set():
        due = time.monotonic() - last_housekeeping >= HOUSEKEEPING_EVERY
        tick(app, worker_id, schedule=schedule, housekeeping=due)
        if due:
            last_housekeeping = time.monotonic()
        stop.wait(tick_seconds)
    log.info("worker %s stopping; waiting for the jobs in hand", worker_id)
    deadline = time.monotonic() + 110
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return 0
