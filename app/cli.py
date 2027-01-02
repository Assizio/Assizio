"""Command-line tools for Assizio.

From 3.4.0 the ``worker`` service runs every command below that is scheduled (docs/DEPLOY.md, "The worker"), so no
crontab is needed. Each command still works by hand, for example ``docker compose exec -T app python -m app.cli
sync all``, and records its result the same way.

Usage:

    python -m app.cli init-env --admin-email ADDRESS [--output .env] [--force] [--plain-http] [--demo]   # write .env (mode 600) with random secrets
    python -m app.cli worker [--concurrency N] [--no-schedule] [--once]   # the queue and every schedule below (3.4.0, #411)
    python -m app.cli sync <kind|all>
    python -m app.cli coverage-alerts   # email new coverage gaps for every switched-on alert (2.8.0, per team 2.34.0)
    python -m app.cli email-alerts   # send the email alert lists due today (2.17.0), once a day
    python -m app.cli owner-confirmations   # confirm due assets a connector saw, when that counts (2.9.0)
    python -m app.cli people-import   # read people, teams and account states from Entra (2.13.0)
    python -m app.cli licence-import   # read Microsoft 365 licences with the People import's connection (2.38.0)
    python -m app.cli directory-import # read accounts, admin roles, enterprise apps and AI agents (2.45.0)
    python -m app.cli sharepoint-import   # read SharePoint sites and their groups' owners (2.46.0)
    python -m app.cli mailboxes-import    # read Exchange Online mailboxes; queue the worker's delegate read (#271)
    python -m app.cli notifications-housekeeping  # delete notifications older than 90 days (A4)
    python -m app.cli notifications-digest        # email each person their daily digest (A4)
    python -m app.cli suggestions-weekly          # tell each person their suggestions are ready, on Mondays (A5)
    python -m app.cli owner-recover EMAIL [--set-password]   # replace a lost Owner (4.1.x, #1005)
    python -m app.cli collector-check   # expire stale collector uploads; email admins about quiet or behind collectors (2.55.0)
    python -m app.cli daily-facts [--backfill]   # record today's figures for the trend graphs (2.48.0)
    python -m app.cli rebuild-connector-links   # rebuild every auto-link edge from synced data, one pass (3.11.0, #521)
    python -m app.cli mfa-reset EMAIL   # remove an account's authenticator app, for a locked-out admin (2.18.0)
    python -m app.cli loan-reminders   # remind recipients of loans due back and tell them of overdue ones (3.13.0, #202)
    python -m app.cli observed-connections   # observed server connections from Defender; fade and stale accepted ones (3.13.0, #185)
    python -m app.cli audit-seal   # chain the newest audit log rows into the tamper-evident hash chain (3.13.0, #541)
    python -m app.cli audit-verify [--expect-head HASH]   # check the audit log's hash chain; exit 1 on any problem (3.13.0, #541)
    python -m app.cli version      # app version and database schema revision

Prints one line per requested kind and exits 1 if any run errored or the
kind is unknown or not enabled. Never prints credentials; sync failures
appear as the scrubbed run error.
"""
from __future__ import annotations

import argparse
import sys
import logging

from app import constants
from app.connectors import registry
from app.connectors.reconcile import execute_sync

log = logging.getLogger("assizio.cli")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.cli",
        description="Assizio command line.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    sync_parser = subparsers.add_parser(
        "sync",
        help="Run a sync for one enabled connector, or for all connectors.",
    )
    sync_parser.add_argument(
        "target",
        help="A connector kind (for example defender) or 'all'.",
    )
    subparsers.add_parser(
        "owner-confirmations",
        help="Confirm due assets that a connector saw recently, when the organisation counts that (Admin, Owner confirmation).",
    )
    subparsers.add_parser(
        "people-import",
        help="Read people, teams and account states from Microsoft Entra ID (Settings, People and sign-in, People import).",
    )
    subparsers.add_parser(
        "licence-import",
        help="Read the Microsoft 365 licences of the tenant the People import reads (Licences). Run it once a day.",
    )
    subparsers.add_parser(
        "notifications-housekeeping",
        help="Delete notifications older than 90 days. Run it once a day.",
    )
    subparsers.add_parser(
        "notifications-digest",
        help="Email each person the notifications they chose to receive as a daily digest. Run it once a day.",
    )
    subparsers.add_parser(
        "suggestions-evaluate",
        help="Refresh all stored findings in the governance inbox. Run it once a day.",
    )
    subparsers.add_parser(
        "suggestions-weekly",
        help="Tell each person with suggestions to look at them (the notification centre). Run it once a week.",
    )
    subparsers.add_parser(
        "loan-reminders",
        help="Remind people of check-outs due back soon and tell them of overdue ones, once each (#202). Run it once a day.",
    )
    subparsers.add_parser(
        "audit-seal",
        help="Chain the audit log rows not yet sealed into the tamper-evident hash chain (#541). Run it every 5 minutes.",
    )
    verify_parser = subparsers.add_parser(
        "audit-verify",
        help="Seal what is waiting, then check the audit log's hash chain: no gaps, every link, every row's hash, every "
             "erased row accounted for. Prints a short report and exits 1 on any problem (#541).",
    )
    verify_parser.add_argument("--expect-head", metavar="HASH", default=None,
                               help="A chain head hash recorded earlier (this command prints it): a problem if the chain "
                                    "no longer holds it, which is how rows removed from the end are noticed.")
    mfa_parser = subparsers.add_parser(
        "mfa-reset",
        help="Remove the authenticator app and recovery codes of one account (for an admin who lost both).",
    )
    mfa_parser.add_argument("email", help="The account's email address.")
    owner_parser = subparsers.add_parser(
        "owner-recover",
        help="Make an account the Owner when the Owner is lost (#1005). Creates the account if there is none. Every other "
             "Owner becomes an Admin unless --keep-owners is given.",
    )
    owner_parser.add_argument("email", help="The new Owner's email address.")
    owner_parser.add_argument("--set-password", action="store_true",
                              help="Set the account's password, read from a prompt or from standard input. Needed for a new "
                                   "account, or one that has no way to sign in.")
    owner_parser.add_argument("--name", default="", help="The person's name, for a new account.")
    owner_parser.add_argument("--keep-owners", action="store_true", help="Leave the current Owners as Owners too.")
    subparsers.add_parser("version", help="Show the app version and the database schema revision.")
    first = subparsers.add_parser(
        "first-admin", help="Invite the first admin of an empty register (hosted provisioning). Sends the invitation by managed email when hosted.")
    first.add_argument("--email", required=True, help="The first admin's email address.")
    first.add_argument("--address", required=True, help="The register's own https address, such as https://x.example.")
    rotate = subparsers.add_parser(
        "rotate-encryption-key",
        help="Move every stored secret to the current ENCRYPTION_KEY (the old key in ENCRYPTION_OLD_KEYS).")
    rotate.add_argument("--check", action="store_true", help="Only report how many secrets still need an older key.")
    rotate.add_argument(
        "--forget-unreadable", action="store_true",
        help="Destroys data on purpose, for a lost old key: clear every stored secret that no key in the keyring can "
             "read (the command lists each one so it can be entered again), and move the rest. With --check it only "
             "lists what would be cleared. All or nothing.")
    subparsers.add_parser("jobs", help="Show the latest scheduled job results and the state of the job queue.")
    worker = subparsers.add_parser(
        "worker",
        help="Run the worker: the job queue and every recurring schedule, in one long-lived process (3.4.0, #411). "
             "This is the worker service in compose.yaml; it replaces the host cron lines.",
    )
    worker.add_argument("--concurrency", type=int, default=2, help="Jobs run at once (default 2).")
    worker.add_argument("--no-schedule", action="store_true",
                        help="Only run queued jobs; another worker enqueues the schedules.")
    worker.add_argument("--once", action="store_true", help="Run the jobs that are due now, then exit.")
    # 2.51.0 (docs/HOSTED-SERVICE-SPEC.md)
    record = subparsers.add_parser("backup-record", help="Record a backup or restore test result (server scripts).")
    record.add_argument("--kind", required=True, choices=["nightly", "monthly", "server", "restore_test"])
    outcome = record.add_mutually_exclusive_group(required=True)
    outcome.add_argument("--ok", action="store_true")
    outcome.add_argument("--failed", action="store_true")
    record.add_argument("--size", type=int, default=None, help="Size of the encrypted copy in bytes.")
    record.add_argument("--started", default=None, help="When it started, ISO 8601 UTC.")
    record.add_argument("--message", default="", help="A short summary, with no storage details.")
    subparsers.add_parser("backup-check", help="Fail when the nightly copy or server backup is missing or failed.")
    subparsers.add_parser("backup-seal", help="Encrypt standard input to BACKUP_PUBLIC_KEY and sign it with "
                                              "BACKUP_SIGNING_KEY, to standard output.")
    opener = subparsers.add_parser("backup-open", help="Decrypt an encrypted backup (restore only, never on a server).")
    opener.add_argument("--private-key-file", required=True)
    opener.add_argument("--signer-key", default=None,
                        help="The public key of the server that sealed the copy (base64, PEM, or a file holding "
                             "either). Needed to open a signed (ASZB2) copy.")
    opener.add_argument("--refuse-unsigned", action="store_true",
                        help="Refuse an unsigned (ASZB1) copy instead of opening it with a warning.")
    subparsers.add_parser("backup-signing-keygen",
                          help="Make a backup signing key pair; the private half is for BACKUP_SIGNING_KEY.")
    subparsers.add_parser("fleet-status", help="One line of JSON: readiness, latest backups and worker health "
                                               "(deploy/hosted/fleet/fleet.py status).")
    demo = subparsers.add_parser(
        "demo-data",
        help="Fill an empty register with the demo organisation, Harbourside Logistics Ltd: people, assets, contracts, "
             "applications, Microsoft 365 and connector data (3.11.0). For demo and test databases only.",
    )
    demo.add_argument("action", choices=["load"])
    init_env_parser = subparsers.add_parser(
        "init-env",
        help="Generate a .env file (mode 600) with cryptographically random secrets. Runs without a database.",
    )
    init_env_parser.add_argument(
        "--admin-email",
        required=True,
        help="Email address of the first admin account.",
    )
    init_env_parser.add_argument(
        "--output",
        default=".env",
        help="File path to write (default: .env). Ignored when --stdout is given.",
    )
    init_env_parser.add_argument(
        "--stdout",
        action="store_true",
        help="Write the generated .env contents to standard output instead of a file (sets no file mode; use umask 077).",
    )
    init_env_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing non-symlink output file. Never use against an existing database volume.",
    )
    init_env_parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Host port to publish the app on (default: 8000).",
    )
    init_env_parser.add_argument(
        "--bind",
        default="127.0.0.1",
        help="Host IP address to bind on (default: 127.0.0.1).",
    )
    init_env_parser.add_argument(
        "--plain-http",
        action="store_true",
        help="Set SESSION_HTTPS_ONLY=false for local evaluation without TLS. Never use in production.",
    )
    init_env_parser.add_argument(
        "--demo",
        action="store_true",
        help="Enable BOOTSTRAP_DEMO_DATA=true to seed Harbourside Logistics demo data on first start (evaluation only).",
    )
    subparsers.add_parser(
        "update-check",
        help="Check the static Assizio Core release feed once (no-op unless UPDATE_CHECK or the admin setting is enabled).",
    )
    agent_parser = subparsers.add_parser(
        "update-agent",
        help="Host-side upgrade agent interface (poll, heartbeat, report). Never exposes secrets.",
    )
    agent_sub = agent_parser.add_subparsers(dest="agent_action", required=True)
    agent_sub.add_parser("poll", help="Print JSON with current_version and any queued upgrade request.")
    hb_parser = agent_sub.add_parser("heartbeat", help="Record a host-side upgrade agent heartbeat.")
    hb_parser.add_argument("--agent-version", default="1", help="Host upgrade agent version string.")
    hb_parser.add_argument("--image-repo", default="", help="Host-configured image repository name.")
    rep_parser = agent_sub.add_parser("report", help="Report host-side upgrade progress or outcome.")
    rep_parser.add_argument("--request-id", required=True, help="Request ID returned by update-agent poll.")
    rep_parser.add_argument("--status", required=True, choices=["running", "succeeded", "failed"])
    rep_parser.add_argument("--from-version", default="", help="Version prior to upgrade.")
    rep_parser.add_argument("--target-version", default="", help="Target upgrade version.")
    rep_parser.add_argument("--backup-path", default="", help="Host path of the verified pre-upgrade backup.")
    rep_parser.add_argument("--message", default="", help="Short summary of the outcome.")
    from app.platform import extensions

    for spec in extensions.load().cli_commands():
        spec.register_parser(subparsers)
    return parser


def run_version(settings=None) -> int:
    """Print the app version, the database revision and the latest revision this build expects."""
    from app import __version__, migrate
    from app.platform import extensions
    from app.config import get_settings
    from app.db import make_engine

    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    head = migrate._head()
    current = migrate.current_revision(engine)
    print(f"app {__version__}; database schema {current or 'not migrated'}; this build expects {head}")
    problem = migrate.refusal(engine)  # a 3.x revision can carry the same number as one of this build's
    if problem is not None:
        print(problem)
        return 1
    ok = current == head
    for spec in extensions.load().migrations():
        try:
            expected = migrate.package_head(spec.migrations_dir)
            if expected is None:
                continue
            installed = migrate.package_revision(engine, spec.version_table)
        except Exception:  # noqa: BLE001 - report the remaining histories too
            print(f"{spec.version_table}: schema revision unreadable")
            ok = False
            continue
        print(f"{spec.version_table}: {installed or 'not migrated'}; this build expects {expected}")
        if installed != expected:
            ok = False
    return 0 if ok else 1


def run_sync(target: str, app) -> int:
    """Sync the requested enabled integration(s) and return a process exit code."""
    from app.platform.services import entitlements

    state = entitlements.current(app)
    session = app.state.session_factory()
    try:
        if target == "all":
            requested = [
                kind for kind in constants.SYNC_CONNECTOR_KINDS
                if entitlements.connector_allowed(state, kind, write=True)
            ]
        elif target in constants.SYNC_CONNECTOR_KINDS:
            if not entitlements.connector_allowed(state, target, write=True):
                req = entitlements.connector_entitlement(target)
                print(f"{target}: requires an active {entitlements.requirement_label(req)} licence")
                return 1
            requested = [target]
        else:
            print(f"{target}: unknown connector")
            return 1
        failed = False
        from app.connectors.services.connections import of_kind

        # 2.47.0: every connection of each kind, oldest first (a kind may now have several).
        from typing import Any

        work: list[tuple[str, Any]] = []
        for kind in requested:
            rows = of_kind(session, kind)
            if rows:
                work.extend((kind, row) for row in rows)
            else:
                work.append((kind, None))
        for kind, integration in work:
            if integration is not None and integration.collector_id is not None:
                # 2.55.0: the on-site collector runs this connection and sends its records through the batch ingest,
                # so the register does not sync it. Not a failure, in `sync all` or when named.
                label = kind if len(of_kind(session, kind)) == 1 else f"{kind} ({integration.name})"
                print(f"{label}: runs on the on-site collector")
                continue
            if integration is None or not integration.enabled:
                print(f"{kind}: not configured or disabled")
                if target != "all":  # `sync all` covers every enabled connector; only a named one fails
                    failed = True
                continue
            if len(of_kind(session, kind)) > 1:
                kind = f"{kind} ({integration.name})"  # the connection's name in what the run prints
            try:
                connector = registry.build_connector(
                    integration, app.state.secret_box, allow_http=app.state.settings.allow_http_connectors
                )
            except ValueError as exc:
                print(f"{kind}: error - {exc}")
                failed = True
                continue
            with connector:  # closes the HTTP client even if the sync blows up
                try:
                    run = execute_sync(session, integration, connector, actor="cli")
                except ValueError as exc:  # a sync of this connector is still running elsewhere
                    print(f"{kind}: skipped - {exc}")
                    failed = True
                    continue
            if run is None:  # integration or its run row deleted mid-sync
                print(f"{kind}: deleted during the sync")
                failed = True
                continue
            line = (
                f"{kind}: {run.status} "
                f"fetched={run.fetched} created={run.created} updated={run.updated}"
            )
            if run.error:
                line += f" - {run.error}"
            print(line)
            if run.status not in ("ok", "partial"):  # partial is completed with a warning, printed above
                failed = True
        if target == "all" and entitlements.connector_allowed(state, "freshservice", write=True):
            failed = _sync_freshservice_contracts(session, app) or failed
        return 1 if failed else 0
    finally:
        session.close()


def _sync_freshservice_contracts(session, app) -> bool:
    """3.10.0 (#520 Slice 1B): the nightly `sync all` also pulls contracts from each Freshservice connection whose
    contract sync is on. Prints one line each; True when one failed."""
    from app.platform import extensions

    fn = extensions.load().capability("connectors.sync_freshservice_contracts")
    return bool(fn(session, app)) if callable(fn) else False


def run_owner_confirmations(app) -> int:
    """Run services.confirmations.run_automatic once and print one line."""
    from app.collaboration.services import confirmations

    session = app.state.session_factory()
    try:
        result = confirmations.run_automatic(session, actor="cli")
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"owner-confirmations: {'ok' if result.ok else 'error'} - {result.message}")
    return 0 if result.ok else 1


def run_people_import(app) -> int:
    """Run services.teams.import_from_entra once (the Import now button's work); exit 1 when it failed."""
    from app.register.services import teams

    session = app.state.session_factory()
    try:
        factory = getattr(app.state, "entra_client_factory", None)
        kwargs = {"client_factory": factory} if factory else {}
        result = teams.import_from_entra(session, app.state.settings.encryption_key, "cli", **kwargs)
        session.commit()  # the import, or on failure only its status line
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"people-import: {'ok' if result.ok else 'error'} - {result.message}")
    return 0 if result.ok else 1



def run_notifications_housekeeping(app) -> int:
    from app.collaboration.services import notifications

    session = app.state.session_factory()
    try:
        gone = notifications.housekeeping(session)
        # 3.13.0 (#540): the same daily run notes API tokens that have expired and warns the Admins about those that will.
        from app import security
        from app.platform.services import api_tokens

        expired, warned = api_tokens.run_daily(session)
        purged = security.purge_rate_limits(session)
        from app.register.services import csv_import_service

        pruned_imports = csv_import_service.prune_expired(session)
        session.commit()
    finally:
        session.close()
    print(f"notifications-housekeeping: ok - {gone} older than {notifications.KEEP_DAYS} days deleted; "
          f"{expired} API token expiries noted, {warned} expiry warnings sent, {purged} stale rate limits purged, "
          f"{pruned_imports} expired CSV import payloads cleared")
    return 0


def run_notifications_digest(app) -> int:
    from app.platform.services import branding
    from app.collaboration.services import notification_mail

    session = app.state.session_factory()
    try:
        sent, failed = notification_mail.send_digests(session, app.state.settings.encryption_key,
                                                      branding.load(session, app.state.settings))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"notifications-digest: {'ok' if not failed else 'error'} - {sent} sent, {failed} failed")
    return 0 if not failed else 1


def run_suggestions_evaluate(app) -> int:
    from app.collaboration.services import suggestions

    session = app.state.session_factory()
    try:
        res = suggestions.evaluate_all(session)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    if res is None:
        print("suggestions-evaluate: skipped - another evaluation is running")
    else:
        print(
            f"suggestions-evaluate: ok - created {res.created}, updated {res.updated}, "
            f"resurfaced {res.resurfaced}, auto_resolved {res.auto_resolved}, "
            f"kept_open_incomplete {res.kept_open_incomplete}"
        )
    return 0


def run_suggestions_weekly(app) -> int:
    from app.collaboration.services import suggestions

    session = app.state.session_factory()
    try:
        made = suggestions.weekly(session)
        session.commit()
    finally:
        session.close()
    print(f"suggestions-weekly: ok - {made} people told")
    return 0


def run_licence_import(app) -> int:
    """Run services.licences.import_licences once (the Import now button's work); exit 1 when it failed."""
    from app.m365.services import licences

    session = app.state.session_factory()
    try:
        factory = getattr(app.state, "entra_client_factory", None)
        kwargs = {"client_factory": factory} if factory else {}
        result = licences.import_licences(session, app.state.settings.encryption_key, "cli", **kwargs)
        session.commit()  # the import, or on failure only its status line
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"licence-import: {'ok' if result.ok else 'error'} - {result.message}")
    return 0 if result.ok else 1


def run_mfa_reset(email: str, app) -> int:
    """Remove one account's authenticator app (audited as the CLI); exit 1 when there is no such account or app."""
    from app.models import User
    from app.platform.services import branding, local_mfa

    session = app.state.session_factory()
    try:
        user = session.query(User).filter(User.email == email.strip().lower()).one_or_none()
        if user is None:
            print("mfa-reset: error - no account has that email address")
            return 1
        if not local_mfa.remove(session, user, "cli", "reset from the command line"):
            print(f"mfa-reset: error - {user.email} has no authenticator app")
            return 1
        session.commit()
        local_mfa.notify(session, app.state.settings.encryption_key, user, local_mfa.removed_event("command line"),
                         branding.load(session, app.state.settings))
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"mfa-reset: ok - the authenticator app of {email.strip().lower()} is removed; they set up a new one at "
          "their next sign-in if it is required")
    return 0


def run_owner_recover(args, app) -> int:
    """Give the register a working Owner (app/platform/services/ownership.py, audited as the CLI); exit 1 when refused."""
    from app.platform.services import ownership, sso

    password = _read_password("owner-recover") if args.set_password else None
    session = app.state.session_factory()
    try:
        done = ownership.recover(session, args.email, password=password, name=args.name, keep_owners=args.keep_owners,
                                 policy=sso.current_policy(app), minimum=app.state.settings.min_password_length)
        session.commit()
    except ownership.OwnershipError as exc:
        session.rollback()
        print(f"owner-recover: error - {exc}")
        return 1
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"owner-recover: ok - {done.email} is {'a new account and ' if done.created else ''}the Owner")
    for line in done.notes:
        print(f"owner-recover: {line}")
    return 0


def _read_password(command: str = "owner-recover") -> str:
    """An account's new password: from a prompt on a terminal, else the first line of standard input,
    so it never appears on the command line or in the shell's history."""
    import getpass

    if sys.stdin.isatty():
        first = getpass.getpass("Password: ")
        if getpass.getpass("Password again: ") != first:
            raise SystemExit(f"{command}: error - the passwords do not match")
        return first
    return sys.stdin.readline().rstrip("\n")


def run_first_admin(email: str, address: str, app) -> int:
    """Commit the first admin before delivery. Hosted invitation links stay out of console output."""
    from app import hosting
    from app.platform.services import branding, mail, site
    from app.platform.services.bootstrap import FirstAdminError, invite_first_admin

    with app.state.session_factory() as session:
        try:
            if hosting.hosted() and not mail.load(session).ready:
                raise FirstAdminError("Email is unavailable. Check delivery before inviting the first admin.")
            invited = invite_first_admin(session, email, address)
            if hosting.hosted():
                base = address.strip().rstrip("/")
                stored = site.register_address(session)
                if stored and stored != base:
                    raise FirstAdminError("The address differs from the saved register address.")
                if not stored:
                    problems = site.save_register_address(session, base, True, "provisioning")
                    if problems:
                        raise FirstAdminError(problems[0])
        except FirstAdminError as exc:
            session.rollback()
            print(str(exc))
            return 1
        session.commit()
        if hosting.hosted():
            settings = app.state.settings
            result = mail.send(session, settings.encryption_key, "invitation", invited.user.email,
                               {"name": invited.user.display_name, "link": invited.link,
                                "expires": invited.expires_at.strftime("%d %b %Y %H:%M UTC"),
                                "inviter": "Assizio"}, branding.load(session, settings), "provisioning")
            if not result.ok:
                from app.models import UserInvitation, utcnow
                from app.platform.services.invitations import token_hash

                digest = token_hash(invited.link.rsplit("/", 1)[1])
                session.query(UserInvitation).filter_by(token_sha256=digest, used_at=None).update(
                    {UserInvitation.cancelled_at: utcnow()})
            session.commit()
            if not result.ok:
                print("The invitation could not be sent. Check delivery and repeat first-admin to replace the link.")
                return 1
            print("The first admin invitation was accepted for delivery.")
            return 0
    print(f"First admin {invited.user.email} created. Send them this link; it works once, until "
          f"{invited.expires_at.strftime('%d %b %Y %H:%M UTC')}:")
    print(invited.link)
    return 0


def run_rotate_encryption_key(app, check_only: bool = False, forget_unreadable: bool = False) -> int:
    """2.50.0 (#112): move every stored secret to the current encryption key, all or nothing (app/platform/services/keyring.py).
    3.7.0 (#499): ``--forget-unreadable`` also clears the secrets no key can read, in the same transaction."""
    from app.platform.services import keyring

    key = app.state.settings.encryption_key
    if not key:
        print("ENCRYPTION_KEY is not set.")
        return 1
    with app.state.session_factory() as session:
        on_current, on_old, unreadable = keyring.needs_old_key(session, key)
        if (check_only or unreadable) and not forget_unreadable:
            print(f"{on_current} stored secrets use the current key; {on_old} still need an older key; "
                  f"{len(unreadable)} cannot be read with any key in the keyring.")
            for where in unreadable:
                print(f"  cannot read: {where}")
            if unreadable:
                print("If the old key is lost for good, `rotate-encryption-key --forget-unreadable` clears those "
                      "secrets (they are lost, and you enter them again) and moves the rest; add `--check` to "
                      "list what it would clear first.")
                print(CANNOT_READ_HINT)
                return 1
            return 0 if on_old == 0 else 1
        if check_only:  # --check --forget-unreadable: the dry run
            print(f"{on_current} stored secrets use the current key; {on_old} still need an older key; "
                  f"{len(unreadable)} cannot be read with any key in the keyring and would be cleared.")
            for item in _would_forget(session, key, keyring):
                print(f"  would clear: {item.what} [{item.where}]")
            print("Nothing was changed.")
            return 0 if on_old == 0 and not unreadable else 1
        result = keyring.rotate(session, key, forget_unreadable=forget_unreadable)
        if result.unreadable:  # pragma: no cover - needs_old_key above saw them first
            session.rollback()
            return 1
        for item in result.forgotten:
            print(f"  cleared: {item.what} [{item.where}]: {item.enter_again}")
        session.commit()
    if result.forgotten:
        print(f"Cleared {len(result.forgotten)} unreadable stored secrets (listed above; they are lost).")
    print(f"Moved {result.moved} stored secrets to the current key ({result.already_current} were on it already). "
          "Remove the old key from ENCRYPTION_OLD_KEYS and restart.")
    return 0


CANNOT_READ_HINT = "Nothing was changed. Put the missing key in ENCRYPTION_OLD_KEYS, or enter those secrets again."


def _would_forget(session, key: str, keyring) -> list:
    """What ``--forget-unreadable`` would clear, found by a rotation that is rolled back."""
    result = keyring.rotate(session, key, forget_unreadable=True)
    session.rollback()
    return result.forgotten


def run_jobs(app) -> int:
    """2.50.0 (#110): the latest scheduled job results, newest first."""
    from app.platform.services import job_runs

    with app.state.session_factory() as session:
        _print_queue(session)
        rows = job_runs.latest(session)
    if not rows:
        print("No scheduled job has run yet.")
        return 0
    for row in rows:
        state = "ok" if row.ok else f"failed (exit {row.exit_code})"
        print(f"{row.started_at:%Y-%m-%d %H:%M:%S} {row.job:<20} {state:<18} {row.duration_ms} ms {row.message}")
    return 0


def _print_queue(session) -> None:
    from sqlalchemy import func

    from app.models import Job, JobWorker, utcnow
    from app.platform.services import jobs

    counts = dict(session.query(Job.state, func.count()).group_by(Job.state).all())
    seen = session.query(func.max(JobWorker.last_seen_at)).scalar()
    ago = "never" if seen is None else f"{int((utcnow() - seen).total_seconds())} s ago"
    print(f"Queue: {counts.get(jobs.QUEUED, 0)} waiting, {counts.get(jobs.RUNNING, 0)} running, "
          f"{counts.get(jobs.FAILED, 0)} failed; a worker was last seen {ago}.")


def run_worker(app, args) -> int:
    """3.4.0 (#411): the worker service. ``--once`` runs what is due and exits, for a manual catch-up."""
    from app import worker
    from app.db import apply_worker_timeouts

    # 3.7.0 (#491): lock and idle-in-transaction timeouts for the worker's sessions only; the web app's engine has none.
    apply_worker_timeouts(app.state.engine, app.state.settings)
    if args.once:
        done = worker.run_pending(app, "once")
        print(f"worker: {done} job(s) run")
        return 0
    return worker.run(app, concurrency=max(1, min(args.concurrency, 8)), schedule=not args.no_schedule)


def run_backup_record(args, app) -> int:
    from datetime import datetime, timezone

    from app.platform.services import backups

    started = None
    if args.started:
        try:
            started = datetime.fromisoformat(args.started.replace("Z", "+00:00"))
            if started.tzinfo is not None:  # stored as naive UTC, like every other time in the register
                started = started.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError:
            print("--started must be an ISO 8601 time.")
            return 1
    with app.state.session_factory() as session:
        try:
            backups.record(session, args.kind, bool(args.ok), started, args.size, args.message)
        except backups.BackupError as exc:
            print(str(exc))
            return 1
        session.commit()
    print(f"{args.kind}: recorded ({'ok' if args.ok else 'failed'})")
    return 0


def run_backup_check(app) -> int:
    from app.platform.services import backups

    with app.state.session_factory() as session:
        found = backups.problems(session)
    for line in found:
        print(line)
    if not found:
        print("backup-check: ok - the nightly copy and the server backup are current.")
    return 1 if found else 0


def run_backup_seal() -> int:
    import os

    from app.platform.services import backup_seal

    signing = os.environ.get("BACKUP_SIGNING_KEY", "").strip()
    required = (os.environ.get("BACKUP_SIGNING_REQUIRED", "").strip().lower() in {"1", "true", "yes", "on"}
                or os.environ.get("HOSTED_MODE", "").strip().lower() in {"1", "true", "yes", "on"})
    try:
        public = backup_seal.load_public_key(os.environ.get("BACKUP_PUBLIC_KEY", ""))
        if not signing and required:
            raise backup_seal.BackupFormatError(
                "BACKUP_SIGNING_KEY is not set, and this server must sign its backups. Nothing was sealed.")
        signer = backup_seal.load_signing_key(signing) if signing else None
    except backup_seal.BackupFormatError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if signer is None:
        print("WARNING: BACKUP_SIGNING_KEY is not set; this copy is not signed (format ASZB1).", file=sys.stderr)
    result = backup_seal.seal(sys.stdin.buffer, sys.stdout.buffer, public, signer)
    sys.stdout.buffer.flush()
    print(f"sealed {result.plain_bytes} bytes into {result.sealed_bytes}; sha256 {result.sha256}", file=sys.stderr)
    return 0


def _read_key_argument(value: str) -> str:
    """A key given as its text, or as the path of a file that holds it."""
    import os

    value = value.strip()
    if value and not value.startswith("-----BEGIN") and os.path.isfile(value):
        with open(value, encoding="utf-8") as handle:
            return handle.read()
    return value


def run_backup_open(path: str, signer_key: str | None = None, refuse_unsigned: bool = False) -> int:
    from app.platform.services import backup_seal

    def warn(text: str) -> None:
        print(text, file=sys.stderr)

    try:
        with open(path, "rb") as handle:
            private = backup_seal.load_private_key(handle.read())
        signer = None
        if signer_key:
            try:
                signer = backup_seal.load_signer_public_key(_read_key_argument(signer_key))
            except OSError:
                raise backup_seal.BackupFormatError("The signer key file cannot be read.") from None
        backup_seal.open_sealed(sys.stdin.buffer, sys.stdout.buffer, private, signer=signer,
                                allow_unsigned=not refuse_unsigned, warn=warn)
    except (OSError, backup_seal.BackupFormatError) as exc:
        print(str(exc) if isinstance(exc, backup_seal.BackupFormatError) else "The private key file cannot be read.",
              file=sys.stderr)
        return 1
    sys.stdout.buffer.flush()
    return 0


def run_backup_signing_keygen() -> int:
    from app.platform.services import backup_seal

    public, private = backup_seal.generate_signing_keypair()
    print(f"BACKUP_SIGNING_KEY={private}")
    print(f"public key (record it; it is not a secret): {public}")
    print("Put the BACKUP_SIGNING_KEY line in this server's .env or Key Vault and nowhere else; give the public key to "
          "whoever runs restores (--signer-key).", file=sys.stderr)
    return 0


def run_demo_data(app) -> int:
    """3.11.0: ``demo-data load`` fills an empty register with the demo organisation (app/platform/services/demo_data.py).
    Prints what it loaded; exit 1 with the reason when the register is not empty or a stage failed. A demo that is
    already loaded counts as success, so an installer that was interrupted after this step can run it again (#1004)."""
    from app.platform.services import demo_data

    try:
        summary = demo_data.load(app)
    except demo_data.AlreadyLoaded as exc:
        print(f"demo-data: {exc}")
        return 0
    except demo_data.DemoError as exc:
        print(f"demo-data: not loaded - {exc}")
        return 1
    print("demo-data: loaded " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in summary.counts.items()))
    for note in summary.notes:
        print(f"  {note}")
    return 0


def run_init_env(args) -> int:
    """Generate a hardened ``.env`` file (mode 600) with cryptographically random secrets."""
    from pathlib import Path

    from app.platform.services import init_env

    options = init_env.InitEnvOptions(
        admin_email=args.admin_email,
        port=args.port,
        bind=args.bind,
        plain_http=bool(args.plain_http),
        demo=bool(args.demo),
    )
    try:
        clean, _ = init_env.validate_options(options)
        generated = init_env.generate_secrets()
        content = init_env.render_env(clean, generated)
        if args.stdout:
            sys.stdout.write(content)
            sys.stdout.flush()
            note_stream = sys.stderr
            print("Generated .env on stdout. Ensure the saved file is mode 600 (chmod 600 .env).", file=note_stream)
        else:
            target = init_env.write_env_file(Path(args.output), content, force=bool(args.force))
            note_stream = sys.stdout
            print(f"Wrote {target} (mode 600) with new random keys and passwords.", file=note_stream)
    except (init_env.InitEnvError, OSError) as exc:
        print(f"init-env: {exc}", file=sys.stderr)
        return 1

    # Never echo secrets (including BOOTSTRAP_ADMIN_PASSWORD) to stdout/stderr where logs or transcripts could capture them.
    print("Copy .env into your password vault now: without it the database cannot be opened.", file=note_stream)
    print(f"First admin: {clean.admin_email} (initial password written to BOOTSTRAP_ADMIN_PASSWORD in .env).", file=note_stream)
    print(
        "After signing in and changing the password under Account, delete BOOTSTRAP_ADMIN_PASSWORD from .env "
        "and run: docker compose up -d",
        file=note_stream,
    )
    if clean.demo:
        print("Harbourside Logistics demo data will seed automatically on first start of an empty database.", file=note_stream)
    return 0


def run_fleet_status(app) -> int:
    from app.platform.services import fleet_status

    with app.state.session_factory() as session:
        print(fleet_status.render(app, session))
    return 0


def main(argv: list[str] | None = None, app=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command in ("backup-seal", "backup-open", "backup-signing-keygen", "init-env"):  # no app, no database
        if args.command == "init-env":
            return run_init_env(args)
        if args.command == "backup-signing-keygen":
            return run_backup_signing_keygen()
        if args.command == "backup-seal":
            return run_backup_seal()
        return run_backup_open(args.private_key_file, args.signer_key, args.refuse_unsigned)
    if args.command == "version":
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
        return run_version()
    if app is None:
        from app.main import create_app

        app = create_app()  # sets up the JSON log lines too (app/logging_setup.py)
    from app.platform.services import entitlements

    ent_state = entitlements.current(app)
    cmd_argv = [args.command, args.target] if args.command == "sync" else [args.command]
    req = entitlements.command_requirement(cmd_argv)
    if req and not entitlements.command_allowed(ent_state, cmd_argv, write=True):
        print(f"{args.command}: requires an active {entitlements.requirement_label(req)} licence")
        return 1
    with entitlements.bind(ent_state):
        return _dispatch_command(args, app)


def _dispatch_command(args, app) -> int:
    if args.command in JOB_COMMANDS:
        from app.platform.services import job_runs, mail_batch

        return job_runs.run(app.state.session_factory, args.command, lambda: _run_job(args, app),
                            app.state.settings, alert_clean_failure=not mail_batch.more_attempts())
    if args.command == "audit-verify":
        return run_audit_verify(app, args.expect_head)
    if args.command == "mfa-reset":
        return run_mfa_reset(args.email, app)
    if args.command == "owner-recover":
        return run_owner_recover(args, app)
    if args.command == "first-admin":
        return run_first_admin(args.email, args.address, app)
    if args.command == "rotate-encryption-key":
        return run_rotate_encryption_key(app, check_only=args.check, forget_unreadable=args.forget_unreadable)
    if args.command == "jobs":
        return run_jobs(app)
    if args.command == "worker":
        return run_worker(app, args)
    if args.command == "backup-record":
        return run_backup_record(args, app)
    if args.command == "fleet-status":
        return run_fleet_status(app)
    if args.command == "demo-data":
        return run_demo_data(app)
    if args.command == "update-agent":
        return run_update_agent(args, app)
    from app.platform import extensions

    for spec in extensions.load().cli_commands():
        if spec.name == args.command:
            if spec.scheduled:
                import functools

                from app.platform.services import job_runs, mail_batch

                return job_runs.run(app.state.session_factory, args.command, functools.partial(spec.handler, args, app),
                                    app.state.settings, alert_clean_failure=not mail_batch.more_attempts())
            return int(spec.handler(args, app))
    return 2  # pragma: no cover - argparse enforces the subcommand


# 2.50.0 (#110): the scheduled commands. Each run's result is recorded (app/platform/services/job_runs.py) and a failure is
# emailed to the support accounts.
from app.platform.services.job_runs import JOBS as JOB_COMMANDS  # noqa: E402  (one list, app/platform/services/job_runs.py)


def run_loan_reminders(app) -> int:
    """3.13.0 (#202): the reminder before a loan's expected return date and the overdue notice after it, once each."""
    from app.collaboration.services import checkouts

    session = app.state.session_factory()
    try:
        result = checkouts.run_reminders(session)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(f"loan-reminders: ok - {result.reminders} reminder(s), {result.overdue} overdue notice(s)")
    return 0


def run_audit_seal(app) -> int:
    """3.13.0 (#541): seal up to 20000 waiting audit rows per run (a long log is sealed over a few runs)."""
    from app.platform.services import audit_chain

    with app.state.session_factory() as session:
        sealed = audit_chain.seal(session, max_rows=20000)
        waiting = audit_chain.pending(session)
    print(f"audit-seal: ok - {sealed} row(s) sealed, {waiting} still waiting")
    return 0


def run_audit_verify(app, expect_head: str | None = None) -> int:
    """3.13.0 (#541): verify the audit log's hash chain. Exit 1 when anything is wrong."""
    from app.platform.services import audit_chain

    with app.state.session_factory() as session:
        report = audit_chain.verify(session, expect_head=expect_head)
    for line in report.lines():
        print(line)
    return 0 if report.ok else 1


def _run_job(args, app) -> int:
    if args.command == "sync":
        return run_sync(args.target, app)
    if args.command == "loan-reminders":
        return run_loan_reminders(app)
    if args.command == "audit-seal":
        return run_audit_seal(app)
    if args.command == "owner-confirmations":
        return run_owner_confirmations(app)
    if args.command == "people-import":
        return run_people_import(app)
    if args.command == "licence-import":
        return run_licence_import(app)
    if args.command == "notifications-housekeeping":
        return run_notifications_housekeeping(app)
    if args.command == "suggestions-evaluate":
        return run_suggestions_evaluate(app)
    if args.command == "suggestions-weekly":
        return run_suggestions_weekly(app)
    if args.command == "notifications-digest":
        return run_notifications_digest(app)
    if args.command == "backup-check":
        return run_backup_check(app)
    if args.command == "update-check":
        return run_update_check(app)
    return 2  # pragma: no cover


def run_update_check(app) -> int:
    """Scheduled daily opt-in Core update check (DDR-054). Quiet no-op when disabled."""
    from app.platform.services import update_check

    with app.state.session_factory() as db:
        result = update_check.run_check(app, db, actor="update-check", force=False)
        db.commit()
    print(f"update-check: {result.message}")
    return 0 if result.ok else 1


def run_update_agent(args, app) -> int:
    """Host-side upgrade agent subcommands (poll, heartbeat, report)."""
    import json

    from app.platform.services import update_check

    with app.state.session_factory() as db:
        if args.agent_action == "poll":
            payload = update_check.poll_upgrade_request(db)
            print(json.dumps(payload, separators=(",", ":")))
            return 0
        if args.agent_action == "heartbeat":
            payload = update_check.record_agent_heartbeat(
                db,
                agent_version=args.agent_version,
                image_repo=args.image_repo,
            )
            db.commit()
            print(json.dumps(payload, separators=(",", ":")))
            return 0
        if args.agent_action == "report":
            payload = update_check.report_upgrade_status(
                db,
                request_id=args.request_id,
                status=args.status,
                from_version=args.from_version,
                target_version=args.target_version,
                backup_path=args.backup_path,
                message=args.message,
            )
            db.commit()
            print(json.dumps(payload, separators=(",", ":")))
            return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
