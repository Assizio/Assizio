"""Worker liveness (#488; app/worker.py, app/platform/services/jobs.py, health.py, fleet_status.py).

Pins: a job's result is written again, with a growing pause, until it works or the worker stops; only the jobs a thread is
working on are heartbeated; a schedule slot held back by a running previous run is logged once; ``fleet-status`` reports
the newest worker heartbeat, stale running jobs and each schedule's last start, and flags a worker unseen for 2 minutes
and a daily schedule older than 26 hours; ``/readyz`` and ``health.readiness`` never depend on the worker.

Core's tests. Those that need ee/ are in ee/tests/test_worker_liveness.py.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta

import pytest

from app import cli, worker
from app.models import Job, JobWorker, utcnow
from app.platform.services import health, job_handlers, job_schedule, jobs


def _fleet(app, capsys) -> dict:
    capsys.readouterr()
    assert cli.main(["fleet-status"], app=app) == 0
    return json.loads([line for line in capsys.readouterr().out.splitlines() if '"fleet_status"' in line][0])


class Waits:
    """A stand-in for the pause: records the lengths, never sleeps, can say "stop" after some calls."""

    def __init__(self, stop_after: int | None = None):
        self.seconds: list[float] = []
        self.stop_after = stop_after

    def __call__(self, seconds: float) -> bool:
        self.seconds.append(seconds)
        return self.stop_after is not None and len(self.seconds) >= self.stop_after


def _failing_writes(monkeypatch, name: str, times: int) -> list[int]:
    real = getattr(jobs, name)
    calls: list[int] = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) <= times:
            raise RuntimeError("the database went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(jobs, name, flaky)
    return calls


# ------------------------------------------------------------------ the terminal write is retried
def test_a_failed_finish_is_written_again_with_a_growing_pause(app, db, monkeypatch):
    monkeypatch.setitem(job_handlers.HANDLERS, "ok", lambda app, job: job_handlers.Outcome(True, "done"))
    job = jobs.enqueue(db, "ok")
    db.commit()
    jobs.claim(db, "w1")
    calls = _failing_writes(monkeypatch, "finish", 3)
    waits = Waits()
    worker.process(app, job.id, wait=waits)
    db.expire_all()
    assert db.get(Job, job.id).state == "succeeded" and len(calls) == 4
    assert waits.seconds == [1.0, 2.0, 4.0]


def test_the_pause_stops_growing_at_thirty_seconds(app, db, monkeypatch):
    monkeypatch.setitem(job_handlers.HANDLERS, "ok", lambda app, job: job_handlers.Outcome(True, "done"))
    job = jobs.enqueue(db, "ok")
    db.commit()
    jobs.claim(db, "w1")
    _failing_writes(monkeypatch, "finish", 8)
    waits = Waits()
    worker.process(app, job.id, wait=waits)
    assert waits.seconds == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0]


def test_a_failed_retry_write_is_written_again_and_still_alerts_after_the_last_try(app, db, monkeypatch):
    def boom(app, job):
        raise RuntimeError("x")

    monkeypatch.setitem(job_handlers.HANDLERS, "boom", boom)
    job = jobs.enqueue(db, "boom", max_attempts=1)
    db.commit()
    jobs.claim(db, "w1")
    calls = _failing_writes(monkeypatch, "retry_or_fail", 2)
    worker.process(app, job.id, wait=Waits())
    db.expire_all()
    assert db.get(Job, job.id).state == "failed" and len(calls) == 3


def test_the_retry_stops_when_the_worker_is_asked_to_stop(app, db, monkeypatch):
    monkeypatch.setitem(job_handlers.HANDLERS, "ok", lambda app, job: job_handlers.Outcome(True, "done"))
    job = jobs.enqueue(db, "ok")
    db.commit()
    jobs.claim(db, "w1")
    calls = _failing_writes(monkeypatch, "finish", 100)
    stop = threading.Event()
    waits = Waits(stop_after=2)
    worker.process(app, job.id, stop=stop, wait=waits)
    assert len(calls) == 2 and worker.active_job_ids() == []  # it gave up, and the job is left to the reaper
    db.expire_all()
    assert db.get(Job, job.id).state == "running"


def test_a_stop_that_is_already_set_ends_the_retry_at_the_first_failure(app, db, monkeypatch):
    monkeypatch.setitem(job_handlers.HANDLERS, "ok", lambda app, job: job_handlers.Outcome(True, "done"))
    job = jobs.enqueue(db, "ok")
    db.commit()
    jobs.claim(db, "w1")
    calls = _failing_writes(monkeypatch, "finish", 100)
    stop = threading.Event()
    stop.set()
    worker.process(app, job.id, stop=stop)  # the real wait returns at once
    assert len(calls) == 1


# ------------------------------------------------------------------ only active jobs are heartbeated
def test_only_the_jobs_a_thread_is_working_on_are_heartbeated(db):
    mine, orphan = jobs.enqueue(db, "cli"), jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w1")
    jobs.claim(db, "w1")
    later = utcnow() + timedelta(minutes=9)
    jobs.heartbeat(db, "w1", now=later, job_ids=[mine.id])
    assert jobs.reap(db, now=utcnow() + timedelta(minutes=12)) == []  # the orphan is stale, but has attempts left
    db.expire_all()
    assert db.get(Job, mine.id).state == "running" and db.get(Job, orphan.id).state == "queued"


def test_a_heartbeat_without_job_ids_touches_no_job(db):
    job = jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w1")
    started = db.get(Job, job.id).heartbeat_at
    jobs.heartbeat(db, "w1", now=utcnow() + timedelta(minutes=5))
    db.expire_all()
    assert db.get(Job, job.id).heartbeat_at == started
    assert db.get(JobWorker, "w1") is not None


def test_a_heartbeat_ignores_a_job_another_worker_holds(db):
    job = jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w2")
    started = db.get(Job, job.id).heartbeat_at
    jobs.heartbeat(db, "w1", now=utcnow() + timedelta(minutes=5), job_ids=[job.id])
    db.expire_all()
    assert db.get(Job, job.id).heartbeat_at == started


def test_a_job_is_active_while_its_handler_runs_and_not_after(app, db, monkeypatch):
    seen: list[list[int]] = []

    def handler(app, job):
        seen.append(worker.active_job_ids())
        return job_handlers.Outcome(True, "ok")

    monkeypatch.setitem(job_handlers.HANDLERS, "watch", handler)
    job = jobs.enqueue(db, "watch")
    db.commit()
    worker.run_pending(app, "w1")
    assert seen == [[job.id]] and worker.active_job_ids() == []


def test_the_tick_heartbeats_the_active_jobs_only(app, db):
    held, forgotten = jobs.enqueue(db, "cli"), jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w1")
    jobs.claim(db, "w1")
    old = utcnow() - timedelta(minutes=30)
    db.query(Job).update({Job.heartbeat_at: old})
    db.commit()
    worker._ACTIVE.add(held.id)
    try:
        worker.tick(app, "w1", schedule=False)
    finally:
        worker._ACTIVE.discard(held.id)
    db.expire_all()
    assert db.get(Job, held.id).state == "running" and db.get(Job, held.id).heartbeat_at > old
    assert db.get(Job, forgotten.id).state == "queued"  # stale, so the reaper in the same tick queued it again


def test_a_slot_another_worker_took_a_moment_ago_is_not_warned_about(db, caplog, monkeypatch):
    monkeypatch.setattr(job_schedule, "_WARNED", set())
    real = jobs.enqueue

    def lose_the_race(db, kind, payload=None, **kwargs):
        if kwargs.get("slot_key", "").startswith("quick-answers@"):
            real(db, kind, payload, **kwargs)  # the other worker's row, committed first
            db.commit()
            return None
        return real(db, kind, payload, **kwargs)

    monkeypatch.setattr(jobs, "enqueue", lose_the_race)
    caplog.set_level(logging.WARNING, logger="assizio.job_schedule")
    job_schedule.enqueue_due(db, datetime(2026, 12, 7, 10, 0, 5))
    assert not [r for r in caplog.records if "still active" in r.getMessage()]


# ------------------------------------------------------------------ fleet-status and /readyz
def _worker_seen(db, ago: timedelta, started_ago: timedelta = timedelta(days=1)) -> None:
    now = utcnow()
    db.add(JobWorker(id="w1", started_at=now - started_ago, last_seen_at=now - ago, version="3.7.0"))
    db.commit()


def _ran(db, name: str, ago: timedelta) -> None:
    moment = utcnow() - ago
    slot = f"{name}@{moment:%Y-%m-%dT%H:%M}Z"
    db.add(Job(kind="cli", state="succeeded", attempts=1, max_attempts=1, run_at=moment, created_at=moment,
               started_at=moment, finished_at=moment, slot_key=slot, message=""))
    db.commit()


def test_a_worker_unseen_for_two_minutes_is_flagged_and_one_seen_a_moment_ago_is_not(app, db, capsys):
    _worker_seen(db, timedelta(seconds=100))
    assert not [p for p in _fleet(app, capsys)["worker_problems"] if p.startswith("Worker")]
    db.get(JobWorker, "w1").last_seen_at = utcnow() - timedelta(minutes=3)
    db.commit()
    assert any(p.startswith("Worker: not seen for 3 minutes") for p in _fleet(app, capsys)["worker_problems"])


def test_the_version_comes_from_the_worker_seen_last(app, db, capsys):
    """#726: the fleet tool compares it with the release it rolled out, and the old worker's row stays in the table."""
    assert _fleet(app, capsys)["worker"]["version"] is None
    now = utcnow()
    db.add(JobWorker(id="new", started_at=now, last_seen_at=now, version="3.18.1"))
    db.add(JobWorker(id="old", started_at=now - timedelta(days=9), last_seen_at=now - timedelta(minutes=1), version="3.18.0"))
    db.commit()
    assert _fleet(app, capsys)["worker"]["version"] == "3.18.1"


def test_no_worker_at_all_is_flagged(app, capsys):
    assert "Worker: no heartbeat recorded." in _fleet(app, capsys)["worker_problems"]


def test_a_daily_schedule_older_than_26_hours_is_flagged_and_one_at_25_hours_is_not(app, db, capsys, monkeypatch):
    _worker_seen(db, timedelta(seconds=5))
    _ran(db, "daily-facts", timedelta(hours=25))
    _ran(db, "sync", timedelta(hours=27))
    _ran(db, "suggestions-weekly", timedelta(days=5))  # weekly: never flagged
    problems = _fleet(app, capsys)["worker_problems"]
    assert any(p.startswith("Schedule sync: last ran 27 hours ago") for p in problems)
    assert not any("daily-facts" in p or "suggestions-weekly" in p for p in problems)


def test_a_schedule_that_never_ran_is_flagged_only_on_a_server_with_an_old_worker(app, db, capsys):
    _worker_seen(db, timedelta(seconds=5), started_ago=timedelta(hours=2))
    assert not [p for p in _fleet(app, capsys)["worker_problems"] if p.startswith("Schedule")]
    db.get(JobWorker, "w1").started_at = utcnow() - timedelta(hours=30)
    db.commit()
    assert "Schedule sync: has never run." in _fleet(app, capsys)["worker_problems"]


def test_readyz_and_readiness_do_not_depend_on_the_worker(app, client, db, capsys):
    assert not jobs.worker_running(db)  # no worker has reported in
    assert health.readiness(app) == []
    assert client.get("/readyz").text == "ok"
    data = _fleet(app, capsys)
    assert data["ready"] is True and data["worker_problems"]


def test_the_app_does_not_import_the_worker_into_readiness():
    import inspect

    source = inspect.getsource(health.readiness)
    assert "worker" not in source.lower() and "JobWorker" not in source


def test_a_worker_that_is_stuck_does_not_fail_readyz(app, client, db):
    _worker_seen(db, timedelta(hours=5))
    assert client.get("/readyz").status_code == 200


# ------------------------------------------------------------------ #456 fencing and HEALTH_FILE
def test_finish_and_retry_or_fail_fence_on_running_and_locked_by(db):
    job = jobs.enqueue(db, "cli", max_attempts=3, active_key="fence:1")
    db.commit()
    jobs.claim(db, "w1")
    # Reaped and claimed by w2
    later = utcnow() + jobs.STALE_AFTER + timedelta(minutes=1)
    jobs.reap(db, now=later)
    jobs.claim(db, "w2", now=later)

    assert jobs.finish(db, job.id, True, "stale w1 finish", worker_id="w1") is False
    assert jobs.retry_or_fail(db, job.id, "stale w1 retry", worker_id="w1") is None
    db.expire_all()
    current = db.get(Job, job.id)
    assert current.state == "running" and current.locked_by == "w2" and current.active_key == "fence:1"

    # Matching worker_id succeeds
    assert jobs.finish(db, job.id, True, "w2 done", worker_id="w2") is True
    db.expire_all()
    assert db.get(Job, job.id).state == "succeeded"


def test_lost_lock_during_failure_does_not_alert_support(app, db, monkeypatch):
    from app.models import JobRun

    def boom(app_, job):
        with app_.state.session_factory() as other:
            other.query(Job).filter(Job.id == job.id).update({Job.locked_by: "w2"})
            other.commit()
        raise RuntimeError("boom")

    monkeypatch.setitem(job_handlers.HANDLERS, "fenced", boom)
    job = jobs.enqueue(db, "fenced", max_attempts=1)
    db.commit()
    jobs.claim(db, "w1")
    worker.process(app, job.id, worker_id="w1")
    db.expire_all()
    assert db.get(Job, job.id).state == "running" and db.get(Job, job.id).locked_by == "w2"
    assert db.query(JobRun).count() == 0


def test_tick_only_touches_health_file_when_heartbeat_succeeds(app, tmp_path, monkeypatch):
    health_file = tmp_path / "worker-alive"
    monkeypatch.setattr(worker, "HEALTH_FILE", health_file)

    monkeypatch.setattr(jobs, "heartbeat", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    worker.tick(app, "w1", schedule=False)
    assert not health_file.exists()

    # Heartbeat succeeds, even if a later step fails -> HEALTH_FILE is touched
    monkeypatch.undo()
    monkeypatch.setattr(worker, "HEALTH_FILE", health_file)
    monkeypatch.setattr(jobs, "reap", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("reaper error")))
    worker.tick(app, "w1", schedule=False)
    assert health_file.exists()


# ------------------------------------------------------------------ #475(1) shared shutdown deadline
def test_shutdown_join_uses_shared_deadline(app, monkeypatch):
    timeouts: list[float] = []
    clock = [1000.0]

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            pass

        def start(self):
            pass

        def join(self, timeout=None):
            timeouts.append(timeout)
            clock[0] += 40.0

    monkeypatch.setattr(worker.threading, "Thread", FakeThread)
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(job_schedule, "all_schedules", lambda: ())
    stop = threading.Event()
    stop.set()
    worker.run(app, concurrency=4, schedule=False, stop=stop, install_signals=False)
    assert len(timeouts) == 4
    assert timeouts[0] == pytest.approx(110.0)
    assert timeouts[1] == pytest.approx(70.0)
    assert timeouts[2] == pytest.approx(30.0)
    assert timeouts[3] == 0.0


@pytest.mark.parametrize("replacement", [None, "w2", "w1"])
def test_claim_lost_before_dispatch_never_starts_handler(app, db, monkeypatch, replacement):
    calls = []

    def count(app, job):
        calls.append(job.locked_by)
        return job_handlers.Outcome(True, "done")

    monkeypatch.setitem(job_handlers.HANDLERS, "count", count)
    job = jobs.enqueue(db, "count")
    db.commit()
    jobs.claim(db, "w1")
    job_id = job.id
    renew = jobs.renew_claim

    def paused(session, *args):
        # The first worker read its job, then stalled long enough to lose it.
        later = utcnow() + jobs.STALE_AFTER + timedelta(seconds=1)
        jobs.reap(db, now=later)
        if replacement:
            jobs.claim(db, replacement, now=later)
        return renew(session, *args)

    monkeypatch.setattr(jobs, "renew_claim", paused)
    worker.process(app, job_id, worker_id="w1")
    db.expire_all()
    assert calls == [] and job_id not in worker.active_job_ids()
    assert job.state == (jobs.RUNNING if replacement else jobs.QUEUED)
    assert job.locked_by == replacement
    if replacement:
        monkeypatch.setattr(jobs, "renew_claim", renew)
        if replacement == "w1":
            worker.process(app, job_id, worker_id="w1", attempt=1)
            assert calls == []
        worker.process(app, job_id, worker_id=replacement, attempt=2)
        db.expire_all()
        assert calls == [replacement] and job.state == jobs.SUCCEEDED
