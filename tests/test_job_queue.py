"""The job queue, the schedules and the worker (#411, 3.4.0; app/platform/services/jobs.py, job_schedule.py, job_handlers.py,
app/worker.py).

Pins: enqueue never raises on a duplicate (slot_key for ever, active_key while waiting or running); claim takes each
job once even from two sessions and skips a row another session holds; a handler that raises is retried with a growing
pause, then fails and alerts support; a lost worker's job goes back to the queue; every one of the 19 old cron lines is a
schedule at its old time, enqueued once however many workers tick; the web routes queue instead of running; the worker
loop runs queued jobs and stops when told; compose runs the worker with the app's hardening.

Core's tests. Those that need ee/ are in ee/tests/test_job_queue.py.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from pathlib import Path

import yaml

import dataclasses
from app import cli, worker
from app.models import Job, JobRun, JobWorker, utcnow
from app.platform.services import job_handlers, job_runs, job_schedule, jobs, mail
from tests.test_job_runs import SMTP_FORM, Outbox  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


ACTOR = "admin@example.test"


def _states(db) -> dict[int, str]:
    db.expire_all()
    return {job.id: job.state for job in db.query(Job).order_by(Job.id)}


# ------------------------------------------------------------------ enqueue
def test_a_job_is_queued_with_its_payload(db):
    job = jobs.enqueue(db, "import.directory", {"x": 1}, actor=ACTOR)
    db.commit()
    assert job.state == "queued" and job.attempts == 0 and job.payload == {"x": 1} and job.actor == ACTOR


def test_a_duplicate_active_key_is_refused_until_the_first_job_ends(db):
    first = jobs.enqueue(db, "import.directory", active_key="manual:import.directory")
    db.commit()
    assert first is not None
    assert jobs.enqueue(db, "import.directory", active_key="manual:import.directory") is None
    db.rollback()
    claimed = jobs.claim(db, "w1")
    assert jobs.enqueue(db, "import.directory", active_key="manual:import.directory") is None  # running counts
    db.rollback()
    jobs.finish(db, claimed.id, True, "done")
    assert jobs.enqueue(db, "import.directory", active_key="manual:import.directory") is not None


def test_a_slot_key_is_unique_for_ever(db):
    assert jobs.enqueue(db, "cli", slot_key="a@2026-01-01T02:15Z") is not None
    db.commit()
    job = jobs.claim(db, "w1")
    jobs.finish(db, job.id, True, "")
    assert jobs.enqueue(db, "cli", slot_key="a@2026-01-01T02:15Z") is None


# ------------------------------------------------------------------ claim
def test_claim_takes_the_oldest_due_job_once(db):
    now = utcnow()
    later = jobs.enqueue(db, "cli", run_at=now + timedelta(hours=1))
    first = jobs.enqueue(db, "cli", run_at=now - timedelta(minutes=2))
    second = jobs.enqueue(db, "cli", run_at=now - timedelta(minutes=1))
    db.commit()
    one = jobs.claim(db, "w1")
    two = jobs.claim(db, "w2")
    assert (one.id, two.id) == (first.id, second.id)
    assert one.state == "running" and one.locked_by == "w1" and one.attempts == 1 and one.started_at
    assert jobs.claim(db, "w3") is None  # the third is not due yet
    assert _states(db)[later.id] == "queued"


def test_two_sessions_never_claim_the_same_job_and_a_held_row_is_skipped(app, db):
    for _ in range(3):
        jobs.enqueue(db, "cli")
    db.commit()
    got: list[int] = []
    lock = threading.Lock()

    def take() -> None:
        with app.state.session_factory() as session:
            while (job := jobs.claim(session, threading.current_thread().name)) is not None:
                with lock:
                    got.append(job.id)

    threads = [threading.Thread(target=take, name=f"t{i}") for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(got) == sorted(set(got)) and len(got) == 3
    # A row another transaction holds with FOR UPDATE is skipped, not waited for.
    held = jobs.enqueue(db, "cli")
    db.commit()
    with app.state.session_factory() as holder:
        holder.query(Job).filter(Job.id == held.id).with_for_update().one()
        assert jobs.claim(db, "w9") is None
        holder.rollback()
    assert jobs.claim(db, "w9").id == held.id


# ------------------------------------------------------------------ retry, failure, reaping
def test_a_handler_that_raises_is_tried_again_after_a_growing_pause_then_fails(db):
    job = jobs.enqueue(db, "cli", max_attempts=3, active_key="k")
    db.commit()
    now = utcnow()
    for attempt, pause in ((1, 1), (2, 2)):
        claimed = jobs.claim(db, "w1")
        assert claimed.attempts == attempt
        assert jobs.retry_or_fail(db, job.id, "boom", now=now) is True
        db.refresh(claimed)
        assert claimed.state == "queued" and claimed.run_at == now + timedelta(minutes=pause)
        claimed.run_at = now  # let it be due again
        db.commit()
    jobs.claim(db, "w1")
    assert jobs.retry_or_fail(db, job.id, "boom", now=now) is False
    db.refresh(job)
    assert job.state == "failed" and job.active_key is None and job.finished_at is not None


def test_a_clean_failure_is_not_retried_and_the_message_is_scrubbed(db):
    job = jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w1")
    jobs.finish(db, job.id, False, "The import failed for person@example.org")
    db.refresh(job)
    assert job.state == "failed" and job.attempts == 1 and "person@example.org" not in job.message


def test_a_job_whose_worker_went_silent_goes_back_to_the_queue_or_fails(db):
    again = jobs.enqueue(db, "cli", max_attempts=2)
    last = jobs.enqueue(db, "cli", max_attempts=1, active_key="x")
    db.commit()
    jobs.claim(db, "dead"), jobs.claim(db, "dead")
    later = utcnow() + jobs.STALE_AFTER + timedelta(minutes=1)
    failed = jobs.reap(db, now=later)
    states = _states(db)
    assert states[again.id] == "queued" and states[last.id] == "failed"
    assert [job.id for job in failed] == [last.id]
    db.refresh(last)
    assert last.active_key is None and "worker stopped" in last.message


def test_a_heartbeat_keeps_a_running_job_from_being_reaped(db):
    job = jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "alive")
    jobs.heartbeat(db, "alive", "3.4.0", now=utcnow() + timedelta(minutes=9), job_ids=[job.id])
    assert jobs.reap(db, now=utcnow() + timedelta(minutes=12)) == []
    assert _states(db)[job.id] == "running"
    assert db.get(JobWorker, "alive").version == "3.4.0"


def test_housekeeping_deletes_old_finished_jobs_and_workers_only(db):
    old = jobs.enqueue(db, "cli")
    keep = jobs.enqueue(db, "cli")
    db.commit()
    jobs.claim(db, "w1")
    jobs.finish(db, old.id, True, "", now=utcnow() - timedelta(days=31))
    jobs.heartbeat(db, "gone", now=utcnow() - timedelta(days=3))
    jobs.heartbeat(db, "here")
    assert jobs.prune(db) == 1
    assert _states(db) == {keep.id: "running"} or _states(db) == {keep.id: "queued"}
    assert db.get(JobWorker, "gone") is None and db.get(JobWorker, "here") is not None


def test_the_worker_notice_follows_the_last_heartbeat(db):
    assert jobs.worker_running(db) is False
    assert "No worker has reported in" in jobs.request_run(db, "import.directory", "The import", actor=ACTOR)
    db.rollback()
    jobs.heartbeat(db, "w1")
    message = jobs.request_run(db, "import.directory", "The import", actor=ACTOR)
    assert message.startswith("The import has started") and "No worker" not in message
    assert "already waiting" in jobs.request_run(db, "import.directory", "The import", actor=ACTOR)


def test_every_scheduled_command_is_a_recorded_job_command_and_only_backup_check_is_left_out():
    commands = {s.command for s in job_schedule.all_schedules()}
    assert commands <= job_runs.all_jobs()
    assert job_runs.all_jobs() - commands == {"backup-check"}  # hosted servers run it from systemd, after the backup


def test_only_scheduled_commands_run_from_a_cli_job(app, db, run_jobs):
    jobs.enqueue(db, "cli", {"argv": ["mfa-reset", "x@example.test"]})
    db.commit()
    run_jobs()
    [job] = db.query(Job).all()
    assert job.state == "failed" and job.message == "Not a scheduled command."


def test_a_failed_scheduled_command_is_recorded_and_alerts_support_once(app, db, settings, run_jobs, monkeypatch):
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    assert mail.save(db, settings.encryption_key, SMTP_FORM, ACTOR) == []
    app.state.settings = dataclasses.replace(app.state.settings, support_email="ops@example.org")
    db.commit()
    monkeypatch.setattr(cli, "run_owner_confirmations", lambda app: 1)
    jobs.enqueue(db, "cli", {"argv": ["owner-confirmations"]}, max_attempts=1)
    db.commit()
    run_jobs()
    db.expire_all()
    job = db.query(Job).one()
    assert job.state == "failed" and job.attempts == 1  # not retried: the next slot is the retry
    [row] = db.query(JobRun).all()
    assert row.ok is False and row.notified is True
    assert [to for to, _s, _b in box.sent] == ["ops@example.org"]  # job_runs alerted; the queue did not alert twice


def test_a_handler_that_raises_is_retried_then_alerts_support(app, db, settings, run_jobs, monkeypatch):
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    assert mail.save(db, settings.encryption_key, SMTP_FORM, ACTOR) == []
    app.state.settings = dataclasses.replace(app.state.settings, support_email="ops@example.org")
    db.commit()
    calls: list[int] = []

    def boom(app, job):
        calls.append(job.attempts)
        raise RuntimeError("password=hunter2")

    monkeypatch.setitem(job_handlers.HANDLERS, "boom", boom)
    job = jobs.enqueue(db, "boom", max_attempts=2)
    db.commit()
    assert run_jobs() == 1  # the first try; the retry waits a minute
    db.expire_all()
    assert job.state == "queued" and job.run_at > utcnow() and box.sent == []
    job.run_at = utcnow()
    db.commit()
    assert run_jobs() == 1
    db.expire_all()
    assert calls == [1, 2] and job.state == "failed" and "hunter2" not in job.message
    [row] = db.query(JobRun).all()
    assert row.job == "queue-boom" and row.ok is False and row.notified is True
    assert "hunter2" not in row.message and len(box.sent) == 1


def test_an_unknown_job_kind_fails_cleanly(app, db, run_jobs):
    jobs.enqueue(db, "no-such-kind")
    db.commit()
    run_jobs()
    [job] = db.query(Job).all()
    assert job.state == "failed" and "No handler" in job.message


# ------------------------------------------------------------------ the loop
def test_the_worker_loop_runs_queued_jobs_enqueues_schedules_and_stops_when_told(app, db, monkeypatch):
    seen = threading.Event()

    def quick(app, job):
        seen.set()
        return job_handlers.Outcome(True, "ok")

    monkeypatch.setitem(job_handlers.HANDLERS, "quick", quick)
    monkeypatch.setattr(worker, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(job_schedule, "all_schedules", lambda: ())  # nothing else is due while the test watches
    job = jobs.enqueue(db, "quick")
    db.commit()
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(app,),
                              kwargs={"concurrency": 2, "stop": stop, "tick_seconds": 0.05, "install_signals": False})
    thread.start()
    try:
        assert seen.wait(timeout=20)
        deadline = time.time() + 20
        while time.time() < deadline:
            db.expire_all()
            if db.get(Job, job.id).state == "succeeded":
                break
            time.sleep(0.05)
        assert db.get(Job, job.id).state == "succeeded"
        deadline = time.time() + 20
        while time.time() < deadline and not jobs.worker_running(db):
            db.rollback()
            time.sleep(0.05)
        assert jobs.worker_running(db)  # it sent its heartbeat
    finally:
        stop.set()
        thread.join(timeout=30)
    assert not thread.is_alive()


def test_worker_once_runs_what_is_due_and_exits(app, db, capsys):
    jobs.enqueue(db, "cli", {"argv": ["daily-facts"]}, max_attempts=1)
    db.commit()
    assert cli.main(["worker", "--once"], app=app) == 0
    assert "worker: 1 job(s) run" in capsys.readouterr().out


def test_the_jobs_command_shows_the_queue(app, db, capsys):
    jobs.enqueue(db, "cli")
    db.commit()
    assert cli.main(["jobs"], app=app) == 0
    assert "Queue: 1 waiting, 0 running, 0 failed; a worker was last seen never." in capsys.readouterr().out


# ------------------------------------------------------------------ compose and the docs
def _compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))


def test_compose_runs_the_worker_from_the_same_image_with_the_apps_hardening():
    services = _compose()["services"]
    app, work = services["app"], services["worker"]
    assert work["image"] == app["image"] and work["command"] == ["python", "-m", "app.cli", "worker"]
    assert work["environment"] == app["environment"]
    assert work["cap_drop"] == ["ALL"] and work["security_opt"] == ["no-new-privileges:true"]
    assert isinstance(work["pids_limit"], int) and work["restart"] == "unless-stopped"
    assert "ports" not in work
    assert set(work["networks"]) == {"frontend", "backend"}  # the database, and the way out to Microsoft 365
    assert work["depends_on"]["app"]["condition"] == "service_healthy"
    assert "healthcheck" in work and work["stop_grace_period"] == "2m"
    assert "appdata:/data" in work["volumes"]


def test_the_deploy_guide_has_no_crontab_left_and_describes_the_worker():
    text = (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8")
    assert "### The worker" in text and "crontab -e" in text  # the removal steps name the old crontab
    assert "* * * * * cd /opt/asset-register" not in text and "*/5 * * * * cd /opt" not in text
    # Every installed worker command needs operator documentation. Core stays in
    # the deploy guide. Extensions can document their jobs with the source setup.
    sources = (ROOT / "docs" / "CONNECTORS.md").read_text(encoding="utf-8")
    for schedule in job_schedule.all_schedules():
        guide = text if schedule in job_schedule.SCHEDULES else text + "\n" + sources
        command = schedule.command
        assert f"`{command}`" in guide or f"app.cli {command}" in guide, command


def test_sync_connection_skips_collector_managed_integration(app, db, monkeypatch):
    """#472: a queued sync.connection job returns Outcome(True, ...) cleanly when the connection runs on a collector."""
    from app.connectors import registry
    from app.models import Collector, Integration
    from app.platform.services import companies

    company_id = companies.first_company(db).id
    collector = Collector(name="Site A", name_key="site a", company_id=company_id,
                          token_sha256="a" * 64, status="active")
    db.add(collector)
    db.flush()
    integration = Integration(kind="vcenter", name="VC", name_key="vc", enabled=True, settings={},
                              company_id=company_id, collector_id=collector.id)
    db.add(integration)
    db.commit()

    monkeypatch.setattr(registry, "build_connector", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not build")))
    job = jobs.enqueue(db, "sync.connection", {"integration_id": integration.id}, actor=ACTOR)
    db.commit()
    worker.run_pending(app, "w1")
    db.expire_all()
    done = db.get(Job, job.id)
    assert done.state == "succeeded" and "collector" in done.message.lower()
