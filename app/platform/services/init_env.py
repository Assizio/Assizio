"""Generate a hardened ``.env`` file from inside the verified Assizio container (``python -m app.cli init-env``).

Runs without a database or existing ``.env`` so self-hosters can bootstrap a fresh installation
directly from the signed container image without running an unverified shell script.
"""
from __future__ import annotations

import errno
import ipaddress
import os
import re
import secrets
import string
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet

_ALNUM = string.ascii_letters + string.digits
# Plain email address without spaces, quotes, $, # or backslashes (which .env parsers or shells could interpret).
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MAX_EMAIL_LEN = 254

SECRET_KEY_LEN = 64
PASSWORD_DB_LEN = 40
PASSWORD_ADMIN_LEN = 20

_HARDLINK_UNSUPPORTED_ERRNOS = frozenset({errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV})


class InitEnvError(ValueError):
    """Raised when ``init-env`` input or target file preconditions fail."""


@dataclass(frozen=True)
class InitEnvOptions:
    admin_email: str
    port: int = 8000
    bind: str = "127.0.0.1"
    plain_http: bool = False
    demo: bool = False


@dataclass(frozen=True)
class EnvSecrets:
    secret_key: str
    encryption_key: str
    postgres_password: str
    app_db_password: str
    bootstrap_admin_password: str


def _random_alnum(length: int) -> str:
    return "".join(secrets.choice(_ALNUM) for _ in range(length))


def validate_options(options: InitEnvOptions) -> tuple[InitEnvOptions, ipaddress.IPv4Address | ipaddress.IPv6Address]:
    email = (options.admin_email or "").strip()
    if (
        not email
        or len(email) > MAX_EMAIL_LEN
        or "\n" in email
        or "\r" in email
        or not _EMAIL_RE.fullmatch(email)
    ):
        raise InitEnvError(f"Not a usable email address: {options.admin_email!r}")
    if isinstance(options.port, bool) or not isinstance(options.port, int) or not (1 <= options.port <= 65535):
        raise InitEnvError("--port must be a number from 1 to 65535.")
    bind_raw = (options.bind or "").strip()
    if not bind_raw or "\n" in bind_raw or "\r" in bind_raw:
        raise InitEnvError("--bind must be a plain IP address (no whitespace).")
    # Accept optional RFC 3986 brackets around IPv6 addresses (e.g. [::1]).
    unbracketed = bind_raw[1:-1] if bind_raw.startswith("[") and bind_raw.endswith("]") else bind_raw
    if not unbracketed:
        raise InitEnvError("--bind must be a plain IP address.")
    try:
        bind_ip = ipaddress.ip_address(unbracketed)
    except ValueError:
        raise InitEnvError(f"--bind must be an IP address: {options.bind!r}") from None
    if "%" in bind_raw or getattr(bind_ip, "scope_id", None) is not None:
        raise InitEnvError("--bind must not include an IPv6 scope ID.")
    if bind_raw.startswith("[") and not isinstance(bind_ip, ipaddress.IPv6Address):
        raise InitEnvError("--bind brackets are only valid for IPv6 addresses.")
    # Bracket IPv6 addresses so Compose short port syntax ("${APP_BIND}:${APP_PORT}:8000") parses cleanly everywhere.
    formatted_bind = f"[{bind_ip}]" if isinstance(bind_ip, ipaddress.IPv6Address) else str(bind_ip)
    normalized = InitEnvOptions(
        admin_email=email,
        port=options.port,
        bind=formatted_bind,
        plain_http=bool(options.plain_http),
        demo=bool(options.demo),
    )
    return normalized, bind_ip


def generate_secrets() -> EnvSecrets:
    return EnvSecrets(
        secret_key=_random_alnum(SECRET_KEY_LEN),
        encryption_key=Fernet.generate_key().decode("ascii"),
        postgres_password=_random_alnum(PASSWORD_DB_LEN),
        app_db_password=_random_alnum(PASSWORD_DB_LEN),
        bootstrap_admin_password=_random_alnum(PASSWORD_ADMIN_LEN),
    )


def render_env(
    options: InitEnvOptions,
    generated: EnvSecrets,
    *,
    generated_on: date | None = None,
) -> str:
    clean, bind_ip = validate_options(options)
    day = (generated_on or datetime.now(timezone.utc).date()).isoformat()
    https_only = "false" if clean.plain_http else "true"

    lines: list[str] = [
        f"# Assizio settings, written by python -m app.cli init-env on {day}.",
        "# Keep this file at mode 600 and keep a copy in your password vault.",
        "# Never replace these values: a new ENCRYPTION_KEY makes stored connector secrets",
        "# unreadable, and new database passwords no longer match the database volume.",
        "# Settings: docs/DEPLOY.md. After editing, run: docker compose up -d",
        "",
        "# Starts the bundled PostgreSQL 18 container. Remove this line when DATABASE_URL points at your own server.",
        "COMPOSE_PROFILES=bundled-db",
        "# DATABASE_URL=postgresql://asset_register:PASSWORD@your-db-host:5432/asset_register",
        "",
        f"SECRET_KEY={generated.secret_key}",
        f"ENCRYPTION_KEY={generated.encryption_key}",
        f"POSTGRES_PASSWORD={generated.postgres_password}",
        "APP_DB_USER=asset_register",
        "APP_DB_NAME=asset_register",
        f"APP_DB_PASSWORD={generated.app_db_password}",
        "",
        "# Used once, to create the first admin while there are no users. After you have",
        "# signed in and changed the password, delete the BOOTSTRAP_ADMIN_PASSWORD line.",
        f"BOOTSTRAP_ADMIN_EMAIL={clean.admin_email}",
        f"BOOTSTRAP_ADMIN_PASSWORD={generated.bootstrap_admin_password}",
    ]
    if clean.demo:
        lines.extend([
            "# Evaluation only (never use in production): seeds Harbourside Logistics demo data once into an empty database.",
            "BOOTSTRAP_DEMO_DATA=true",
        ])
    else:
        lines.append("# BOOTSTRAP_DEMO_DATA=false")

    lines.extend([
        "",
        f"SESSION_HTTPS_ONLY={https_only}",
        f"APP_BIND={clean.bind}",
        f"APP_PORT={clean.port}",
        "# Reverse proxy (docs/DEPLOY.md, \"Reverse proxy and TLS\"). A proxy on this host reaches the",
        "# app through the frontend network gateway, 172.30.80.1, which is trusted by default.",
    ])
    if bind_ip.is_loopback:
        lines.append("# FORWARDED_ALLOW_IPS=")
    else:
        lines.extend([
            f"# --bind {clean.bind} publishes the port beyond this host, so the frontend gateway is not trusted (any",
            "# client could forge X-Forwarded-For through it). Add your proxy's address, then restart.",
            "FORWARDED_ALLOW_IPS=127.0.0.1,::1",
        ])

    lines.extend([
        "# FRONTEND_SUBNET=172.30.80.0/24",
        "# FRONTEND_GATEWAY=172.30.80.1",
        "",
        "# Image selection: defaults to Assizio Core (ghcr.io/assizio/assizio-core).",
        "# To upgrade to Assizio Intelligence, sign in to assizio.azurecr.io and set:",
        "# ASSIZIO_IMAGE=assizio.azurecr.io/assizio-intelligence",
        "# ASSIZIO_LICENCE=ASZLIC1.<payload>.<signature>",
        "",
        "# Optional: Corporate HTTP/HTTPS proxy and custom CA bundle (docs/DEPLOY.md).",
        "# HTTP_PROXY=",
        "# HTTPS_PROXY=",
        "# NO_PROXY=localhost,127.0.0.1,db,app",
        "# SSL_CERT_FILE=",
    ])
    return "\n".join(lines) + "\n"


def _write_all_fd(fd: int, encoded: bytes) -> None:
    os.fchmod(fd, 0o600)
    view = memoryview(encoded)
    written = 0
    while written < len(view):
        written += os.write(fd, view[written:])
    os.fsync(fd)


def _create_exclusive_direct(target: Path, encoded: bytes) -> None:
    """Fallback for mounts that reject hard links: create ``target`` directly with O_CREAT|O_EXCL|O_NOFOLLOW."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
    except FileExistsError:
        raise InitEnvError(f"{target} already exists; refusing to overwrite without --force.") from None
    try:
        _write_all_fd(fd, encoded)
    except Exception:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    finally:
        os.close(fd)


def _refuse_symlink(target: Path) -> None:
    if target.is_symlink():
        raise InitEnvError(f"Refusing to write to a symlink: {target}")


def write_env_file(output: Path, content: str, *, force: bool = False) -> Path:
    """Write ``content`` atomically to ``output`` at mode ``0600``.

    Refuses symlinks even when ``force=True``, and refuses to overwrite an existing file when
    ``force=False``.
    """
    target = Path(output)
    _refuse_symlink(target)
    if target.is_dir():
        raise InitEnvError(f"Output path is a directory: {target}")
    if target.exists() and not force:
        raise InitEnvError(f"{target} already exists; refusing to overwrite without --force.")
    parent = target.parent if str(target.parent) else Path(".")
    if not parent.is_dir():
        raise InitEnvError(f"Output directory does not exist: {parent}")

    encoded = content.encode("utf-8")
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        for _ in range(16):
            candidate = parent / f".{target.name}.tmp.{secrets.token_hex(8)}"
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise InitEnvError(
                        f"Cannot write to {parent} ({exc.strerror}). "
                        "Mount a writable folder with --output /work/.env or use --stdout."
                    ) from None
                raise
        if fd is None or tmp_path is None:
            raise InitEnvError("Could not allocate a temporary file for .env.")

        _write_all_fd(fd, encoded)
        os.close(fd)
        fd = None

        if force:
            _refuse_symlink(target)
            os.replace(tmp_path, target)
            tmp_path = None
        else:
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                raise InitEnvError(f"{target} already exists; refusing to overwrite without --force.") from None
            except OSError as exc:
                if exc.errno in _HARDLINK_UNSUPPORTED_ERRNOS:
                    # Some host mounts (SMB/vFAT/FUSE) reject hard links; fall back to O_CREAT|O_EXCL|O_NOFOLLOW.
                    _create_exclusive_direct(target, encoded)
                else:
                    raise
            os.unlink(tmp_path)
            tmp_path = None
    finally:
        if fd is not None:
            os.close(fd)
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target
