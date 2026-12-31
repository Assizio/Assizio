"""What each kind of queued job does (#411, 3.4.0; app/platform/services/jobs.py is the queue).

A handler takes the application (its settings, session factory and the test hooks the pages already use) and the
``Job`` row, does the work in sessions of its own and returns ``(ok, message)``. ``ok`` False is a clean failure the
person is told about on the page; an exception is an unexpected one and is retried, then alerted (app/worker.py).

Kinds:

- ``cli``: a scheduled command of ``python -m app.cli`` (payload ``argv``); ``cli.main`` records the ``job_runs`` row
  and emails support when it fails, exactly as a cron run did.
- ``import.entra`` / ``import.directory`` / ``import.sharepoint`` / ``import.licences`` / ``import.mailboxes`` /
  ``lookup.warranty``: the work of an admin's "Import now" or "Look up now" button (#402). Each also records a
  ``job_runs`` row under the command's name; a failure it reports itself is not emailed to support, because the person
  who asked sees it on the page, but an unexpected error is.
- ``sync.connection``: one manual connector sync (payload ``integration_id``).
- ``sync.freshservice_contracts``: one Freshservice contract sync (payload ``integration_id``; #520 Slice 1B).
- ``whats_new.emails``: the emails of a What's new announcement (payload ``ids``, the notifications; #347).
- ``notifications.emails``: the emails of notifications written in a request, queued after its commit (payload ``ids``;
  #489). Same work as ``whats_new.emails``.
- ``service_desk.send``: the mails of a service desk request (payload ``request_id``; #489).
- ``links.register``: the register auto-link rules for one company (payload ``company_id``, None for every company),
  queued after a commit that changed a register record (app/connectors/services/graph_refresh.py; 3.11.0).
- ``links.rebuild_all``: every connector edge rebuilt from stored data, queued once by migration 0060 (3.11.0).
"""
from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import Any, NamedTuple

from app.db import timeout_reason
from app.models import Integration, Job
from app.platform.services import entitlements, job_runs

log = logging.getLogger("assizio.jobs")


class Outcome(NamedTuple):
    ok: bool
    message: str


Handler = Callable[[object, Job], Outcome]
HANDLERS: dict[str, Handler] = {}


def _plain_stops(fn: Handler) -> Handler:
    """A handler whose database session the worker's timeouts ended (app/db.py, #491) ends as a clean failure with the
    reason in words, never as an exception the queue would retry into the same wait."""
    @functools.wraps(fn)
    def run(app, job: Job) -> Outcome:
        req = entitlements.job_requirement(job.kind)
        if req and not entitlements.job_allowed(entitlements.current(app), job.kind, write=True):
            return Outcome(False, f"{entitlements.requirement_label(req)} is not active for writes on this installation.")
        try:
            return fn(app, job)
        except Exception as exc:  # noqa: BLE001 - anything else goes on to the queue's own handling
            reason = timeout_reason(exc)
            if reason is None:
                raise
            log.error("job %s (%s) stopped: %s", job.id, job.kind, reason, exc_info=True)
            return Outcome(False, reason)
    return run


def handler(kind: str):
    def register(fn: Handler) -> Handler:
        HANDLERS[kind] = _plain_stops(fn)
        return fn
    return register


def get_handler(kind: str) -> Handler | None:
    """Resolve a Core or extension-registered job handler, wrapped with entitlement and timeout guards."""
    fn = HANDLERS.get(kind)
    if fn is not None:
        return fn
    from app.platform import extensions

    for spec in extensions.load().job_handlers():
        if spec.kind == kind:
            return _plain_stops(spec.handler)
    return None


def all_handler_kinds() -> set[str]:
    """Every job kind registered in Core or by a loaded extension."""
    from app.platform import extensions

    return set(HANDLERS) | {spec.kind for spec in extensions.load().job_handlers()}


@handler("cli")
def run_cli(app, job: Job) -> Outcome:
    from app import cli
    from app.platform.services import job_schedule, mail_batch

    argv = [str(item) for item in (job.payload or {}).get("argv", [])]
    if not argv or argv[0] not in job_runs.all_jobs():  # only the scheduled commands, never the other cli commands
        return Outcome(False, "Not a scheduled command.")
    req = entitlements.command_requirement(argv)
    if req and not entitlements.command_allowed(entitlements.current(app), argv, write=True):
        return Outcome(False, f"{entitlements.requirement_label(req)} is not active for writes on this installation.")
    if job_schedule.expired(job):
        return Outcome(False, "The scheduled time has passed. Waiting for the next run.")
    try:
        retry_mail = argv[0] in job_schedule.MAIL_COMMANDS and job.max_attempts and job.max_attempts > 1
        with mail_batch.scheduled(job if retry_mail else None):
            code = cli.main(argv, app=app)
    except SystemExit as exc:  # argparse refusing the arguments
        return Outcome(False, f"The command was refused (exit {exc.code}).")
    if code != 0 and retry_mail and job.attempts < job.max_attempts and not job_runs.last_failure():
        raise MailStopped("Scheduled mail was incomplete.")
    if code != 0 and job_runs.last_failure():  # it stopped on an error, not a clean "no": say why (#491)
        return Outcome(False, job_runs.last_failure())
    return Outcome(code == 0, "finished" if code == 0 else f"finished with exit code {code}")


class _Import(NamedTuple):
    command: str  # the job_runs name, the same as the cron command
    module: str  # the full dotted name of the service module
    function: str
    factory: str  # the app.state hook the tests and pages use
    extra: Callable[[Any], dict]


_ENTRA = "entra_client_factory"
_IMPORTS: dict[str, _Import] = {
    "import.entra": _Import("people-import", "app.register.services.teams", "import_from_entra", _ENTRA, lambda app: {}),
    "import.licences": _Import("licence-import", "app.m365.services.licences", "import_licences", _ENTRA, lambda app: {}),
}


def make_import_handler(
    command: str,
    module: str,
    function: str,
    factory: str = _ENTRA,
    extra: Callable[[Any], dict] | None = None,
) -> Handler:
    """Build a standard queued import handler (used by Core imports and ``ee`` extension imports)."""
    return _make_import(_Import(command, module, function, factory, extra or (lambda app: {})))


def _make_import(spec: _Import) -> Handler:
    def run_import(app, job: Job) -> Outcome:
        from importlib import import_module

        function = getattr(import_module(spec.module), spec.function)
        outcome = Outcome(False, "")

        def body() -> int:
            nonlocal outcome
            factory = getattr(app.state, spec.factory, None)
            kwargs = {"client_factory": factory} if factory else {}
            kwargs.update(spec.extra(app))
            session = app.state.session_factory()
            try:
                result = function(session, app.state.settings.encryption_key, job.actor or "worker", **kwargs)
                session.commit()  # the import, or on failure only its status line
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
            outcome = Outcome(bool(result.ok), result.message)
            return 0 if result.ok else 1

        job_runs.run(app.state.session_factory, spec.command, body, app.state.settings,
                     alert_clean_failure=False, reraise_unexpected=True)
        return outcome
    return run_import


for _kind, _spec in _IMPORTS.items():
    HANDLERS[_kind] = _plain_stops(_make_import(_spec))


@handler("sync.connection")
def run_connection_sync(app, job: Job) -> Outcome:
    """One manual sync of one connection in a session of its own; failures are recorded on the run, never raised."""
    from app.connectors import registry
    from app.connectors.reconcile import execute_sync

    integration_id = int((job.payload or {}).get("integration_id") or 0)
    session = app.state.session_factory()
    try:
        integration = session.get(Integration, integration_id)
        if integration is None or not integration.enabled:
            return Outcome(True, "The connection is gone or switched off; nothing to sync.")
        if integration.collector_id is not None:
            return Outcome(True, "This connection runs on an on-site collector; nothing to sync here.")
        kind = integration.kind
        if not entitlements.connector_allowed(entitlements.current(app), kind, write=True):
            req = entitlements.connector_entitlement(kind)
            return Outcome(False, f"{entitlements.requirement_label(req)} is not active for writes on this installation.")
        try:
            connector = registry.build_connector(integration, app.state.secret_box,
                                                 allow_http=app.state.settings.allow_http_connectors)
        except ValueError as exc:
            log.warning("Background sync for %s not started: %s", kind, exc)
            return Outcome(False, f"Sync not started: {exc}")
        try:
            with connector:  # closes the HTTP client even if the sync blows up
                run = execute_sync(session, integration, connector, job.actor or "worker")
        except ValueError:
            log.warning("Background sync for %s skipped: a run is already in progress.", kind)
            return Outcome(True, "A sync of this connection was already running.")
        if run is None:
            return Outcome(False, "The connection was deleted during the sync.")
        # A partial run completed with a warning: the run's notes and the connector pages say what was left out.
        warned = " (completed with warnings)" if run.status == "partial" else ""
        return Outcome(run.status in ("ok", "partial"), f"{run.status}{warned}: fetched {run.fetched}, "
                                                        f"created {run.created}, updated {run.updated}")
    finally:
        session.close()


@handler("whats_new.emails")
@handler("notifications.emails")
def run_whats_new_emails(app, job: Job) -> Outcome:
    """Send the emails for the notifications a What's new announcement wrote, for people who chose email (#347).

    Commit each accepted notification with its removal from the job, including the Both channel."""
    from app.platform.services import branding, site
    from app.collaboration.services import notification_mail, notifications

    ids = [int(i) for i in (job.payload or {}).get("ids", [])]
    session = app.state.session_factory()
    try:
        settings = app.state.settings
        mailer = notification_mail.mailer(session, settings.encryption_key,
                                          branding.load(session, settings, check_files=False),
                                          site.register_address(session))
        pending = set(ids)
        failed = False

        def checkpoint(row_id, accepted):
            nonlocal failed
            if not accepted:
                failed = True
            else:
                pending.discard(row_id)
                claimed = session.query(Job).filter_by(id=job.id, state="running", locked_by=job.locked_by).one()
                claimed.payload = {**claimed.payload, "ids": sorted(pending)}
            session.commit()

        sent = notifications.send_emails(session, ids, mailer, checkpoint=checkpoint)
        session.commit()
        if failed:
            raise MailStopped("Notification delivery was incomplete.")
        return Outcome(True, f"{sent} email(s) sent")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class MailStopped(Exception):
    """Delivery was incomplete. The queue retries outstanding mail after a pause."""


@handler("service_desk.send")
def run_service_desk_send(app, job: Job) -> Outcome:
    """Send the mails of a service desk request after the request was committed (#489).

    Commit each outcome and retry only outstanding deliveries after a growing pause."""
    from app.platform.services import branding
    from app.collaboration.services import service_desk

    request_id = int((job.payload or {}).get("request_id") or 0)
    session = app.state.session_factory()
    try:
        settings = app.state.settings
        done = service_desk.deliver(session, request_id, settings.encryption_key,
                                    branding.load(session, settings, check_files=False))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    if done.error:
        raise MailStopped(done.error)
    return Outcome(not done.failed, f"{done.sent} email(s) sent, {done.failed} failed")


@handler("csv_import")
def run_csv_import(app, job: Job) -> Outcome:
    """Execute a queued background CSV asset import from its PostgreSQL-stored gzip payload (Wave 12)."""
    from app.register.services import csv_import_service

    import_job_id = int((job.payload or {}).get("import_job_id") or 0)
    if import_job_id <= 0:
        return Outcome(False, "Import job reference is missing.")
    session = app.state.session_factory()
    try:
        ok, message, _stats = csv_import_service.execute_import_job(session, app.state.settings, import_job_id)
        return Outcome(ok, message)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
