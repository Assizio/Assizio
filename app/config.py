"""Runtime settings, read from environment variables once at start-up."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path

from app.product import DEFAULT_PRODUCT_NAME


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _token(name: str) -> str:
    value = os.environ.get(name, "").strip()
    return value if len(value) >= 32 else ""


def _int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not (raw.isascii() and raw.isdigit()):
        return default
    return min(max(int(raw), low), high)


# 3.7.0 (#491): the worker's own database sessions (app/db.py apply_worker_timeouts): seconds to wait for a lock, and seconds a
# transaction may sit idle between two statements. The idle limit is never below the connector deadline plus
# WORKER_IDLE_MARGIN_SECONDS, so no outside call the deadline allows can outlast it.
DEFAULT_WORKER_DB_LOCK_TIMEOUT = 1_800
DEFAULT_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT = 14_400
WORKER_IDLE_MARGIN_SECONDS = 600


def connector_sync_deadline_seconds() -> int:
    """One sync's wall-clock deadline (docs/CONNECTORS.md "Limits"). The setting is read by connectors/base.py, which
    the on-site collector carries without this module; this is the same value for the worker's timeouts."""
    from app.connectors import base

    return base.sync_deadline_seconds()


def connector_max_response_bytes() -> int:
    from app.connectors import base

    return base.max_response_bytes()


def _keyring() -> str:
    from app.platform.services.keyring import join

    return join(os.environ.get("ENCRYPTION_KEY", ""), os.environ.get("ENCRYPTION_OLD_KEYS", ""))


@dataclass(frozen=True)
class Settings:
    # The product name is always Assizio (app/product.py). 3.5.0 (#417): APP_NAME and the branding page no longer
    # rename it; the field stays for the API title and templates, and an APP_NAME environment variable is ignored.
    app_name: str = DEFAULT_PRODUCT_NAME
    # PostgreSQL address (postgresql://user:password@host:5432/dbname). Required; no default (2.0.0).
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", ""), repr=False)
    # Where the app keeps files that are not in the database (branding uploads). Blank means
    # ./data; see resolved_data_dir(). The image sets /data.
    data_dir: str = field(default_factory=lambda: os.environ.get("DATA_DIR", ""))
    # Signs session cookies. Required outside tests; there is deliberately no default.
    # repr=False: secrets must never leak into logs, tracebacks or the debugger's repr.
    secret_key: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", ""), repr=False)
    # Fernet key (urlsafe base64, 32 bytes) used to encrypt connector secrets at rest. From 2.50.0 this holds the
    # keyring (app/platform/services/keyring.py): ENCRYPTION_KEY first, then any older keys from ENCRYPTION_OLD_KEYS
    # (comma-separated), joined with commas, so every caller that passes it around passes the whole ring.
    encryption_key: str = field(default_factory=lambda: _keyring(), repr=False)
    # First-run admin. Only used when the users table is empty.
    bootstrap_admin_email: str = field(default_factory=lambda: os.environ.get("BOOTSTRAP_ADMIN_EMAIL", ""))
    bootstrap_admin_password: str = field(default_factory=lambda: os.environ.get("BOOTSTRAP_ADMIN_PASSWORD", ""), repr=False)
    session_https_only: bool = field(default_factory=lambda: _bool("SESSION_HTTPS_ONLY", True))
    allow_http_connectors: bool = field(default_factory=lambda: _bool("ALLOW_HTTP_CONNECTORS", False))
    # CLASSIFICATION_LEVELS is no longer a setting (1.3.0): migration 0005 reads it once to seed
    # the classification_levels table, and admins manage the list under Admin, Classification.
    min_password_length: int = 12
    # 2.36.0 (docs/PROBLEM-REPORTS-SPEC.md): install settings the organisation cannot change. Support access lets our
    # support accounts sign in at /support; it is off unless switched on here. The intake address and this register's
    # own key are where problem reports are announced; with either blank, reports stay in the register only.
    support_access: bool = field(default_factory=lambda: _bool("SUPPORT_ACCESS", False))
    # 2.50.0 (docs/HOSTING-READINESS-SPEC.md): the hosted service. Read from the environment only; app/hosting.py
    # holds the rules and nothing in the app can change it.
    hosted: bool = field(default_factory=lambda: _bool("HOSTED_MODE", False))
    # 3.11.0: keep the relationship graph's register edges live (app/connectors/services/graph_refresh.py). On unless
    # switched off; the test settings switch it off so tests of the job queue see only the jobs they queue.
    graph_live_links: bool = field(default_factory=lambda: _bool("GRAPH_LIVE_LINKS", True))
    # A short label for this organisation in log lines (hosted servers set it when provisioned); never a person.
    organisation_label: str = field(default_factory=lambda: os.environ.get("ORGANISATION_LABEL", "").strip()[:60])
    # Migrations at start-up (#109): how long to wait for a table lock and how long one statement may run, seconds.
    migration_lock_timeout: int = field(default_factory=lambda: _int("MIGRATION_LOCK_TIMEOUT", 15, 1, 600))
    migration_statement_timeout: int = field(default_factory=lambda: _int("MIGRATION_STATEMENT_TIMEOUT", 600, 10, 7200))
    # 3.4.0 (#352, #412): how many requests one web process runs at once, and the database connections it may hold.
    # Synchronous routes run on a thread pool (Starlette/AnyIO) and each holds one connection for the whole request, so
    # the pool (db_pool_size + db_max_overflow) is kept larger than web_threads: the headroom covers the few short
    # extra connections a request takes (the shared rate limiter, the telemetry writer, advisory locks). Per web
    # process; PostgreSQL's max_connections must cover web workers x (pool + overflow) (docs/DEPLOY.md, "Web workers").
    web_threads: int = field(default_factory=lambda: _int("WEB_THREADS", 24, 4, 200))
    db_pool_size: int = field(default_factory=lambda: _int("DB_POOL_SIZE", 10, 1, 100))
    db_max_overflow: int = field(default_factory=lambda: _int("DB_MAX_OVERFLOW", 20, 0, 200))
    db_pool_timeout: int = field(default_factory=lambda: _int("DB_POOL_TIMEOUT", 30, 1, 300))
    # 3.7.0 (#491): connector limits and the worker's database timeouts (see the constants above).
    connector_sync_deadline_seconds: int = field(default_factory=connector_sync_deadline_seconds)
    connector_max_response_bytes: int = field(default_factory=connector_max_response_bytes)
    worker_db_lock_timeout: int = field(
        default_factory=lambda: _int("WORKER_DB_LOCK_TIMEOUT", DEFAULT_WORKER_DB_LOCK_TIMEOUT, 1, 86_400))
    worker_db_idle_in_transaction_timeout: int = field(
        default_factory=lambda: _int("WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT",
                                     DEFAULT_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT, 60, 172_800))
    problem_intake_url: str = field(default_factory=lambda: os.environ.get("PROBLEM_INTAKE_URL", "").strip())
    problem_intake_key: str = field(default_factory=lambda: os.environ.get("PROBLEM_INTAKE_KEY", "").strip(),
                                    repr=False)
    # Issue #271 (docs/MAILBOXES-SPEC.md call 15): the token the Exchange worker sends when it asks for work. Shorter
    # than 32 characters counts as unset, and then the worker endpoints answer 404.
    exchange_worker_token: str = field(default_factory=lambda: _token("EXCHANGE_WORKER_TOKEN"), repr=False)
    # 2.59.0 (docs/AI-ACCESS-SPEC.md design call 15): the model endpoint for quick answers, its key and the deployment
    # name. Hosting settings, read from the environment only; an organisation never types them. With any of the three
    # blank, quick answers cannot be switched on.
    ai_endpoint: str = field(default_factory=lambda: os.environ.get("AI_ENDPOINT", "").strip().rstrip("/"))
    ai_key: str = field(default_factory=lambda: os.environ.get("AI_KEY", "").strip(), repr=False)
    ai_deployment: str = field(default_factory=lambda: os.environ.get("AI_DEPLOYMENT", "").strip()[:100])
    # 3.12.0 (#522 Slice 3C): the most assets and business applications one AI enrichment run asks the model about.
    ai_enrichment_batch_limit: int = field(default_factory=lambda: _int("AI_ENRICHMENT_BATCH_LIMIT", 25, 1, 200))
    # Open-Core signed module licence (#957):
    # - ASSIZIO_LICENCE: Ed25519-signed ASZLIC1 token (authoritative in HOSTED_MODE; optional
    #   alternative to <DATA_DIR>/licence.asz when self-hosted).
    licence_key: str = field(default_factory=lambda: os.environ.get("ASSIZIO_LICENCE", "").strip(), repr=False)

    def resolved_data_dir(self) -> Path:
        """DATA_DIR if set, else ./data (absolute)."""
        if self.data_dir.strip():
            return Path(self.data_dir.strip()).expanduser().resolve()
        return Path("./data").resolve()


# env.example marks every value to replace with this (#1005). Matched in any case.
PLACEHOLDER = "REPLACE_WITH_"


def placeholder_names(settings: Settings, environ: Mapping[str, str] | None = None) -> list[str]:
    """The settings that still hold a placeholder from env.example, by name only: a value is never returned.

    Reads the whole environment as well as ``settings``, so a setting read somewhere else (a token too short to count,
    say) is found too."""
    def held(value: object) -> bool:
        return isinstance(value, str) and PLACEHOLDER.casefold() in value.casefold()

    environ = os.environ if environ is None else environ
    found = {name: value for name, value in environ.items() if held(value)}
    names = set(found)
    for item in fields(settings):
        value = getattr(settings, item.name)
        if held(value) and not any(raw.strip() in value for raw in found.values()):
            names.add(item.name.upper())
    return sorted(names)


def secret_problems(settings: Settings, environ: Mapping[str, str] | None = None) -> list[str]:
    """Why the register must not start with these secrets (#1005): a placeholder left in, or a first admin password that
    anyone can guess. Applies whether or not the first admin exists yet, because a password left in .env may still be
    theirs. Messages name the setting, never its value."""
    from app.security import is_common_password

    names = placeholder_names(settings, environ)
    problems = []
    if names:
        problems.append(f"Replace the {PLACEHOLDER}... placeholder in: {', '.join(names)}."
                        + (" With Docker Compose, DATABASE_URL is built from APP_DB_PASSWORD."
                           if "DATABASE_URL" in names else ""))
    if "BOOTSTRAP_ADMIN_PASSWORD" not in names and is_common_password(settings.bootstrap_admin_password):
        problems.append("BOOTSTRAP_ADMIN_PASSWORD is too common. Set a password nobody could guess, or delete the line if "
                        "the first admin already exists, and change their password if it is still that one.")
    return problems


def get_settings() -> Settings:
    """Build settings from the current environment (cheap; call per app creation)."""
    return Settings()
