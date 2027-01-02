"""Admin-only update notifier, rolled-up changelog parser, and opt-in host upgrade agent state (DDR-054).

Assizio Core defaults to zero outbound network traffic (``UPDATE_CHECK=false``). An administrator can
opt in via Setup Mode, ``/admin/updates``, or ``UPDATE_CHECK=true`` in ``.env``, which fetches only
the static zero-identifier JSON feed at ``https://releases.assizio.com/core/latest.json`` (no cookies,
no instance ID, no usage counts, respecting ``HTTPS_PROXY``, ``NO_PROXY``, and ``SSL_CERT_FILE``).

When an optional commercial extension registers the ``updates.release_metadata`` capability (for
example Assizio Intelligence's daily online signed lease), release metadata is read from that verified
extension state instead of polling the public Core feed.

The web container never mounts ``docker.sock`` and never executes container commands. Self-hosted
one-click upgrades are queued as a version-only intent in ``app_settings`` and executed strictly by
the opt-in host-side ``assizio-upgrade`` agent, which independently validates image repository,
monotonic version upgrade, Cosign digest signature, and pre-upgrade PostgreSQL backup on the host.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from app import __version__, hosting
from app.models import AppSetting, User, utcnow
from app.platform.services import app_settings, audit

log = logging.getLogger("assizio.updates")

DEFAULT_CORE_FEED_URL = "https://releases.assizio.com/core/latest.json"
HTTP_TIMEOUT_SECONDS = 10.0
MAX_FEED_BYTES = 64 * 1024  # 64 KiB cap on static release feed responses
MAX_CHANGELOG_RELEASES = 12
MAX_HIGHLIGHTS_PER_RELEASE = 10
MAX_HIGHLIGHT_LEN = 280
AGENT_ONLINE_SECONDS = 300  # host timer runs every 60s; online if seen in last 5 min

KEY_CHECK_ENABLED = "update.check_enabled"
KEY_LATEST_CACHE = "update.latest_cache"
KEY_LAST_ERROR = "update.last_error"
KEY_MAINTENANCE_WINDOW = "update.maintenance_window"
KEY_AGENT_HEARTBEAT = "update.agent_heartbeat"
KEY_PENDING_REQUEST = "update.pending_request"
KEY_LAST_RUN = "update.last_run"

_SEMVER_RE = re.compile(r"^(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,3})$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_REPO_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{1,180}$")

MAINTENANCE_DAYS: tuple[tuple[str, str], ...] = (
    ("sunday", "Sunday"),
    ("monday", "Monday"),
    ("tuesday", "Tuesday"),
    ("wednesday", "Wednesday"),
    ("thursday", "Thursday"),
    ("friday", "Friday"),
    ("saturday", "Saturday"),
)
MAINTENANCE_WINDOWS: tuple[tuple[str, str], ...] = (
    ("00:00-02:00", "00:00 to 02:00 UTC"),
    ("02:00-04:00", "02:00 to 04:00 UTC"),
    ("04:00-06:00", "04:00 to 06:00 UTC"),
    ("06:00-08:00", "06:00 to 08:00 UTC"),
    ("20:00-22:00", "20:00 to 22:00 UTC"),
    ("22:00-00:00", "22:00 to 00:00 UTC"),
)
_VALID_DAYS = {k for k, _ in MAINTENANCE_DAYS}
_VALID_WINDOWS = {k for k, _ in MAINTENANCE_WINDOWS}


@dataclass(frozen=True)
class CheckOutcome:
    ok: bool
    message: str
    skipped: bool = False
    update_available: bool = False
    latest_version: str = ""


def parse_semver(raw: str | None) -> tuple[int, int, int] | None:
    """Parse a strict ``MAJOR.MINOR.PATCH`` string into a 3-int tuple, or ``None`` if invalid."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().removeprefix("v")
    match = _SEMVER_RE.fullmatch(cleaned)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def normalise_version(raw: str | None) -> str | None:
    parsed = parse_semver(raw)
    if parsed is None:
        return None
    return f"{parsed[0]}.{parsed[1]}.{parsed[2]}"


def is_newer(candidate: str | None, current: str | None = None) -> bool:
    """True strictly when ``candidate`` and ``current`` are valid semver and ``candidate > current``."""
    cand = parse_semver(candidate)
    curr = parse_semver(current if current is not None else __version__)
    if cand is None or curr is None:
        return False
    return cand > curr


def _clean_text(value: Any, *, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CTRL_RE.sub("", value).replace("\r", " ").replace("\n", " ").strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned[:max_len]


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _fmt_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _notes_md_to_highlights(notes_md: Any) -> list[str]:
    """Convert plain-text / markdown bullet lines into bounded plain-text highlights (zero HTML)."""
    if not isinstance(notes_md, str) or not notes_md.strip():
        return []
    out: list[str] = []
    for raw_line in notes_md.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            line = line.lstrip("#").strip()
        elif line.startswith(("- ", "* ", "• ")):
            line = line[2:].strip()
        cleaned = _clean_text(line, max_len=MAX_HIGHLIGHT_LEN)
        if cleaned:
            out.append(cleaned)
        if len(out) >= MAX_HIGHLIGHTS_PER_RELEASE:
            break
    return out


def validate_release_payload(raw: Any) -> dict[str, Any]:
    """Validate and normalise a static release JSON or lease release metadata dict.

    Raises ``ValueError`` if ``latest_version`` is missing or invalid semver.
    All text fields are stripped to bounded plain text (zero HTML).
    """
    if not isinstance(raw, dict):
        raise ValueError("Release metadata must be a JSON object.")

    latest = normalise_version(raw.get("latest_version"))
    if latest is None:
        raise ValueError("Release metadata must include a valid latest_version (X.Y.Z).")

    security_advisory = bool(raw.get("security_advisory", False))

    released_at = _clean_text(raw.get("released_at") or "", max_len=32)
    if released_at and not _DATE_RE.fullmatch(released_at):
        released_at = ""

    raw_digest = _clean_text(raw.get("image_digest") or "", max_len=80).lower()
    image_digest = raw_digest if _DIGEST_RE.fullmatch(raw_digest) else ""

    entries: list[dict[str, Any]] = []
    raw_entries = raw.get("changelog_entries")
    if isinstance(raw_entries, list):
        for item in raw_entries[:MAX_CHANGELOG_RELEASES]:
            if not isinstance(item, dict):
                continue
            ver = normalise_version(item.get("version"))
            if ver is None:
                continue
            item_date = _clean_text(item.get("released_at") or "", max_len=32)
            if item_date and not _DATE_RE.fullmatch(item_date):
                item_date = ""
            raw_highlights = item.get("highlights")
            highlights: list[str] = []
            if isinstance(raw_highlights, list):
                for h in raw_highlights[:MAX_HIGHLIGHTS_PER_RELEASE]:
                    text = _clean_text(h, max_len=MAX_HIGHLIGHT_LEN)
                    if text:
                        highlights.append(text)
            if not highlights:
                highlights = _notes_md_to_highlights(item.get("summary") or item.get("notes") or "")
            entries.append(
                {
                    "version": ver,
                    "released_at": item_date,
                    "security_advisory": bool(item.get("security_advisory", False)),
                    "highlights": highlights,
                }
            )

    if not entries:
        fallback_highlights = _notes_md_to_highlights(raw.get("release_notes_md") or raw.get("summary") or "")
        if fallback_highlights:
            entries.append(
                {
                    "version": latest,
                    "released_at": released_at,
                    "security_advisory": security_advisory,
                    "highlights": fallback_highlights,
                }
            )

    # Sort newest first by semver.
    entries.sort(key=lambda e: parse_semver(e["version"]) or (0, 0, 0), reverse=True)

    return {
        "latest_version": latest,
        "security_advisory": security_advisory,
        "released_at": released_at,
        "image_digest": image_digest,
        "changelog_entries": entries,
    }


def feed_url() -> str:
    """Return the static Core release feed URL (HTTPS required; localhost/testserver allowed in tests)."""
    raw = (os.environ.get("ASSIZIO_UPDATE_FEED_URL") or DEFAULT_CORE_FEED_URL).strip()
    parsed = urlsplit(raw)
    if parsed.scheme == "https" and parsed.netloc:
        return raw
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "testserver"):
        return raw
    raise ValueError("ASSIZIO_UPDATE_FEED_URL must be an https:// URL.")


def env_update_check_override() -> bool | None:
    """Return explicit ``UPDATE_CHECK`` env override (``True``/``False``), or ``None`` when unset."""
    raw = os.environ.get("UPDATE_CHECK")
    if raw is None or not raw.strip():
        return None
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def core_check_enabled(db: Session) -> tuple[bool, str]:
    """Return ``(enabled, source)`` where ``source`` is ``'env'``, ``'setting'``, or ``'default'``."""
    override = env_update_check_override()
    if override is not None:
        return override, "env"
    stored = app_settings.get(db, KEY_CHECK_ENABLED, None)
    if isinstance(stored, bool):
        return stored, "setting"
    return False, "default"


def set_core_check_enabled(db: Session, enabled: bool, actor: str) -> bool:
    """Persist the Core opt-in update check preference unless pinned via ``UPDATE_CHECK`` in ``.env``."""
    if env_update_check_override() is not None:
        raise ValueError("Update checks are controlled by UPDATE_CHECK in .env.")
    return app_settings.set(
        db,
        KEY_CHECK_ENABLED,
        bool(enabled),
        actor,
        summary="Enabled automatic Assizio Core update checks" if enabled else "Disabled automatic Assizio Core update checks",
    )


def _extension_release_metadata(db: Session) -> dict[str, Any] | None:
    """Read release metadata supplied by a loaded commercial extension (e.g. online signed lease)."""
    from app.platform import extensions

    provider = extensions.load().capability("updates.release_metadata")
    if not callable(provider):
        return None
    try:
        result = provider(db)
    except Exception:  # noqa: BLE001
        log.debug("updates: extension release metadata provider failed", exc_info=True)
        return None
    return result if isinstance(result, dict) else None


def _upsert_setting_silent(db: Session, key: str, value: Any, actor: str) -> None:
    """Write operational cache/heartbeat rows in ``app_settings`` without polluting the user audit log."""
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key)
        db.add(row)
    row.value = value
    row.updated_at = utcnow()
    row.updated_by = actor[:254]
    db.flush()


def _scrub_fetch_error(exc: Exception) -> str:
    msg = _clean_text(str(exc) or exc.__class__.__name__, max_len=240)
    if "CERTIFICATE_VERIFY_FAILED" in msg or "SSL" in msg.upper():
        return "TLS verification failed. Check SSL_CERT_FILE if using an HTTPS proxy."
    if isinstance(exc, httpx.TimeoutException):
        return "Connection timed out checking for updates."
    if isinstance(exc, httpx.ProxyError):
        return "Proxy error checking for updates. Check HTTPS_PROXY and NO_PROXY."
    if isinstance(exc, httpx.ConnectError):
        return "Could not connect to the release feed. Check outbound HTTPS and HTTPS_PROXY."
    return msg


def fetch_core_feed(
    db: Session,
    *,
    actor: str = "update-check",
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
    now_utc: datetime | None = None,
) -> CheckOutcome:
    """Fetch the static Core release JSON over verified HTTPS (zero cookies, zero identifiers)."""
    if hosting.hosted():
        return CheckOutcome(ok=False, skipped=True, message="Update checks are managed by Assizio Hosting.")

    if env_update_check_override() is False:
        return CheckOutcome(
            ok=False,
            skipped=True,
            message="Update checks are locked off by UPDATE_CHECK=false in .env.",
        )

    if not force:
        enabled, _ = core_check_enabled(db)
        if not enabled:
            return CheckOutcome(ok=True, skipped=True, message="Core update check is off (zero outbound traffic).")

    try:
        url = feed_url()
    except ValueError as exc:
        _upsert_setting_silent(db, KEY_LAST_ERROR, str(exc), actor)
        return CheckOutcome(ok=False, message=str(exc))

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    client_kwargs: dict[str, Any] = {
        "timeout": HTTP_TIMEOUT_SECONDS,
        "follow_redirects": False,
        "trust_env": True,
        "headers": {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "Assizio-UpdateCheck",
        },
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        with httpx.Client(**client_kwargs) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    err = f"Release feed answered HTTP {resp.status_code}."
                    _upsert_setting_silent(db, KEY_LAST_ERROR, err, actor)
                    return CheckOutcome(ok=False, message=err)
                declared_len = (resp.headers.get("content-length") or "").strip()
                if declared_len.isascii() and declared_len.isdigit() and int(declared_len) > MAX_FEED_BYTES:
                    err = "Release feed response exceeded the 64 KiB safety limit."
                    _upsert_setting_silent(db, KEY_LAST_ERROR, err, actor)
                    return CheckOutcome(ok=False, message=err)
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=8192):
                    total += len(chunk)
                    if total > MAX_FEED_BYTES:
                        err = "Release feed response exceeded the 64 KiB safety limit."
                        _upsert_setting_silent(db, KEY_LAST_ERROR, err, actor)
                        return CheckOutcome(ok=False, message=err)
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
    except Exception as exc:  # noqa: BLE001
        err = _scrub_fetch_error(exc)
        _upsert_setting_silent(db, KEY_LAST_ERROR, err, actor)
        return CheckOutcome(ok=False, message=err)

    import json

    try:
        parsed_json = json.loads(raw_bytes.decode("utf-8"))
        validated = validate_release_payload(parsed_json)
    except Exception as exc:  # noqa: BLE001
        err = f"Release feed payload was invalid: {_clean_text(str(exc), max_len=160)}"
        _upsert_setting_silent(db, KEY_LAST_ERROR, err, actor)
        return CheckOutcome(ok=False, message=err)

    validated["checked_at_utc"] = _fmt_iso_utc(now)
    validated["source"] = "core_feed"
    _upsert_setting_silent(db, KEY_LATEST_CACHE, validated, actor)
    _upsert_setting_silent(db, KEY_LAST_ERROR, None, actor)

    available = is_newer(validated["latest_version"], __version__)
    msg = (
        f"Assizio {validated['latest_version']} is available."
        if available
        else f"Assizio {__version__} is up to date."
    )
    return CheckOutcome(
        ok=True,
        message=msg,
        update_available=available,
        latest_version=validated["latest_version"],
    )


def run_check(
    app: Any,
    db: Session,
    *,
    actor: str = "update-check",
    force: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> CheckOutcome:
    """Run an update check using the active source (extension lease metadata or opt-in Core feed)."""
    if hosting.hosted():
        return CheckOutcome(ok=False, skipped=True, message="Update checks are managed by Assizio Hosting.")

    ext_meta = _extension_release_metadata(db)
    if ext_meta and ext_meta.get("managed_by_lease"):
        if force:
            from app.platform import extensions

            refresh_fn = extensions.load().capability("updates.refresh_lease")
            if callable(refresh_fn):
                res = refresh_fn(app)
                db.expire_all()
                ext_meta = _extension_release_metadata(db)
                if not getattr(res, "ok", False):
                    return CheckOutcome(ok=False, message=str(getattr(res, "message", "Lease refresh failed.")))
        payload = ext_meta.get("payload") if ext_meta else None
        if isinstance(payload, dict):
            try:
                validated = validate_release_payload(payload)
            except ValueError:
                return CheckOutcome(ok=True, message="Signed lease refreshed; no release metadata advertised yet.")
            available = is_newer(validated["latest_version"], __version__)
            return CheckOutcome(
                ok=True,
                message=(
                    f"Assizio {validated['latest_version']} is available."
                    if available
                    else f"Assizio {__version__} is up to date."
                ),
                update_available=available,
                latest_version=validated["latest_version"],
            )
        return CheckOutcome(ok=True, skipped=not force, message="Release metadata arrives with the daily signed lease.")

    return fetch_core_feed(db, actor=actor, force=force, transport=transport)


def get_maintenance_window(db: Session) -> dict[str, str]:
    raw = app_settings.get(db, KEY_MAINTENANCE_WINDOW, None)
    day = "wednesday"
    window = "02:00-04:00"
    if isinstance(raw, dict):
        if raw.get("day") in _VALID_DAYS:
            day = str(raw["day"])
        if raw.get("window") in _VALID_WINDOWS:
            window = str(raw["window"])
    return {"day": day, "window": window}


def save_maintenance_window(db: Session, day: str, window: str, actor: str) -> dict[str, str]:
    clean_day = (day or "").strip().lower()
    clean_window = (window or "").strip()
    if clean_day not in _VALID_DAYS:
        raise ValueError("Choose a valid day of the week.")
    if clean_window not in _VALID_WINDOWS:
        raise ValueError("Choose a valid 2-hour UTC maintenance window.")
    value = {"day": clean_day, "window": clean_window}
    app_settings.set(
        db,
        KEY_MAINTENANCE_WINDOW,
        value,
        actor,
        summary=f"Set preferred maintenance window to {clean_day.capitalize()} {clean_window} UTC",
    )
    return value


def record_agent_heartbeat(
    db: Session,
    *,
    agent_version: str = "1",
    image_repo: str = "",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    clean_repo = _clean_text(image_repo, max_len=180).lower()
    if clean_repo and not _REPO_RE.fullmatch(clean_repo):
        clean_repo = ""
    payload = {
        "seen_at_utc": _fmt_iso_utc(now),
        "agent_version": _clean_text(agent_version or "1", max_len=32) or "1",
        "image_repo": clean_repo,
    }
    _upsert_setting_silent(db, KEY_AGENT_HEARTBEAT, payload, "upgrade-agent")
    return payload


def agent_status(db: Session, *, now_utc: datetime | None = None) -> dict[str, Any]:
    raw = app_settings.get(db, KEY_AGENT_HEARTBEAT, None)
    if not isinstance(raw, dict):
        return {"connected": False, "seen_at": None, "age_seconds": None, "agent_version": "", "image_repo": ""}
    seen = _parse_iso_utc(raw.get("seen_at_utc"))
    if seen is None:
        return {"connected": False, "seen_at": None, "age_seconds": None, "agent_version": "", "image_repo": ""}
    now = (now_utc or datetime.now(timezone.utc))
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    age = max(0, int((now - seen).total_seconds()))
    return {
        "connected": age <= AGENT_ONLINE_SECONDS,
        "seen_at": seen,
        "age_seconds": age,
        "agent_version": _clean_text(raw.get("agent_version") or "", max_len=32),
        "image_repo": _clean_text(raw.get("image_repo") or "", max_len=180),
    }


def queue_upgrade_request(
    db: Session,
    target_version: str,
    actor: str,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Queue a version-only upgrade intent for the opt-in host-side upgrade agent."""
    if hosting.hosted():
        raise ValueError("Self-hosted upgrades are not used in managed hosting mode.")

    clean_target = normalise_version(target_version)
    if clean_target is None:
        raise ValueError("Target version must be a valid semantic version (X.Y.Z).")
    if not is_newer(clean_target, __version__):
        raise ValueError(f"Target version {clean_target} must be newer than running version {__version__}.")

    # Ensure the requested version matches the latest known verified release (prevents arbitrary version typos).
    snap = status_snapshot(db)
    known_latest = snap.get("latest_version")
    if not known_latest or clean_target != known_latest:
        raise ValueError(
            f"Only the latest verified available release ({known_latest or 'none checked yet'}) can be queued."
        )

    existing = app_settings.get(db, KEY_PENDING_REQUEST, None)
    if isinstance(existing, dict) and existing.get("status") in ("queued", "running"):
        raise ValueError(
            f"An upgrade to {existing.get('target_version')} is already {existing.get('status')}."
        )

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    req = {
        "request_id": str(uuid.uuid4()),
        "from_version": __version__,
        "target_version": clean_target,
        "requested_by": actor[:254],
        "requested_at_utc": _fmt_iso_utc(now),
        "status": "queued",
        "message": "Queued for host upgrade agent (polls every 60 seconds).",
    }
    _upsert_setting_silent(db, KEY_PENDING_REQUEST, req, actor)
    audit.record(
        db,
        actor,
        "update.request",
        "settings",
        None,
        f"Queued host-agent upgrade from {__version__} to {clean_target}",
        {"from_version": __version__, "target_version": clean_target, "request_id": req["request_id"]},
    )
    db.flush()
    return req


def cancel_upgrade_request(db: Session, actor: str) -> bool:
    """Cancel a queued (not yet running) upgrade request."""
    if hosting.hosted():
        raise ValueError("Self-hosted upgrades are not used in managed hosting mode.")
    existing = app_settings.get(db, KEY_PENDING_REQUEST, None)
    if not isinstance(existing, dict):
        return False
    if existing.get("status") == "running":
        raise ValueError("Cannot cancel an upgrade that is already running on the host.")
    _upsert_setting_silent(db, KEY_PENDING_REQUEST, None, actor)
    audit.record(
        db,
        actor,
        "update.cancel",
        "settings",
        None,
        f"Cancelled queued upgrade to {existing.get('target_version')}",
        {"target_version": existing.get("target_version"), "request_id": existing.get("request_id")},
    )
    db.flush()
    return True


def poll_upgrade_request(db: Session) -> dict[str, Any]:
    """Return compact JSON payload for the host-side ``assizio-upgrade`` agent."""
    pending = app_settings.get(db, KEY_PENDING_REQUEST, None)
    if isinstance(pending, dict):
        target = normalise_version(pending.get("target_version"))
        if target is None or not is_newer(target, __version__):
            pending = None
    else:
        pending = None
    return {
        "current_version": __version__,
        "pending_request": pending,
    }


def report_upgrade_status(
    db: Session,
    *,
    request_id: str,
    status: str,
    from_version: str = "",
    target_version: str = "",
    backup_path: str = "",
    message: str = "",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Record a progress or terminal status report from the host-side upgrade agent."""
    clean_status = (status or "").strip().lower()
    if clean_status not in ("running", "succeeded", "failed"):
        raise ValueError("Status must be running, succeeded, or failed.")

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    clean_id = _clean_text(request_id, max_len=64)
    clean_msg = _clean_text(message, max_len=400)
    clean_backup = _clean_text(backup_path, max_len=260)
    clean_from = normalise_version(from_version) or __version__
    clean_target = normalise_version(target_version) or ""

    pending = app_settings.get(db, KEY_PENDING_REQUEST, None)
    if isinstance(pending, dict):
        if not clean_target:
            clean_target = normalise_version(pending.get("target_version")) or ""
        if not from_version and pending.get("from_version"):
            clean_from = normalise_version(pending.get("from_version")) or clean_from

    if clean_status == "running":
        updated = {
            "request_id": clean_id or (pending.get("request_id") if isinstance(pending, dict) else ""),
            "from_version": clean_from,
            "target_version": clean_target,
            "requested_by": (pending.get("requested_by") if isinstance(pending, dict) else "host-agent"),
            "requested_at_utc": (
                pending.get("requested_at_utc") if isinstance(pending, dict) else _fmt_iso_utc(now)
            ),
            "status": "running",
            "message": clean_msg or "Verifying signature and backing up database on host.",
        }
        _upsert_setting_silent(db, KEY_PENDING_REQUEST, updated, "upgrade-agent")
        return updated

    # Terminal state: clear pending request (if matching or absent) and persist last_run + audit log.
    run_record = {
        "request_id": clean_id,
        "from_version": clean_from,
        "target_version": clean_target,
        "status": clean_status,
        "finished_at_utc": _fmt_iso_utc(now),
        "backup_path": clean_backup,
        "message": clean_msg or (f"Upgraded to {clean_target}." if clean_status == "succeeded" else "Upgrade failed."),
    }
    _upsert_setting_silent(db, KEY_PENDING_REQUEST, None, "upgrade-agent")
    _upsert_setting_silent(db, KEY_LAST_RUN, run_record, "upgrade-agent")
    audit.record(
        db,
        "upgrade-agent",
        f"update.{clean_status}",
        "settings",
        None,
        f"Host upgrade {clean_from} to {clean_target or '?'} {clean_status}: {run_record['message']}"[:500],
        {"status": clean_status, "from_version": clean_from, "target_version": clean_target, "backup_path": clean_backup},
    )
    db.flush()
    return run_record


def status_snapshot(db: Session, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Assemble the complete view model for ``/admin/updates`` using cached DB state only."""
    enabled, enabled_source = core_check_enabled(db)
    ext_meta = _extension_release_metadata(db)
    is_hosted = hosting.hosted()

    source_kind = "hosted" if is_hosted else "core_feed"
    source_label = "Managed by Assizio Hosting" if is_hosted else "Static Core release feed (opt-in)"
    managed_by_lease = False
    validated: dict[str, Any] | None = None
    checked_at: datetime | None = None
    last_error: str | None = None

    if ext_meta and ext_meta.get("managed_by_lease"):
        managed_by_lease = True
        source_kind = "online_lease"
        source_label = "Online signed lease (daily check-in)"
        raw_payload = ext_meta.get("payload")
        if isinstance(raw_payload, dict):
            try:
                validated = validate_release_payload(raw_payload)
            except ValueError:
                validated = None
        checked_at = ext_meta.get("checked_at")
        if isinstance(checked_at, str):
            checked_at = _parse_iso_utc(checked_at)
    elif not is_hosted:
        raw_cache = app_settings.get(db, KEY_LATEST_CACHE, None)
        if isinstance(raw_cache, dict):
            try:
                validated = validate_release_payload(raw_cache)
            except ValueError:
                validated = None
            checked_at = _parse_iso_utc(raw_cache.get("checked_at_utc"))
        err = app_settings.get(db, KEY_LAST_ERROR, None)
        if isinstance(err, str) and err.strip():
            last_error = err.strip()

    latest_version = validated["latest_version"] if validated else ""
    update_available = bool(latest_version and is_newer(latest_version, __version__))
    security_advisory = bool(validated and validated.get("security_advisory") and update_available)

    # Filter changelog entries to versions strictly newer than running version and <= latest_version.
    changelog_entries: list[dict[str, Any]] = []
    if validated:
        latest_tuple = parse_semver(latest_version)
        all_entries = validated.get("changelog_entries") or []
        for entry in all_entries:
            ver = entry.get("version")
            ver_tuple = parse_semver(ver)
            if is_newer(ver, __version__) and (latest_tuple is None or (ver_tuple is not None and ver_tuple <= latest_tuple)):
                changelog_entries.append(entry)
        if not changelog_entries and update_available and all_entries:
            changelog_entries = all_entries[:1]

    pending = app_settings.get(db, KEY_PENDING_REQUEST, None)
    if not isinstance(pending, dict):
        pending = None
    elif pending.get("status") not in ("queued", "running") or not is_newer(pending.get("target_version"), __version__):
        pending = None

    last_run = app_settings.get(db, KEY_LAST_RUN, None)
    if isinstance(last_run, dict):
        last_run = {**last_run, "finished_at": _parse_iso_utc(last_run.get("finished_at_utc"))}
    else:
        last_run = None

    agent = agent_status(db, now_utc=now_utc)
    maint = get_maintenance_window(db)

    return {
        "current_version": __version__,
        "latest_version": latest_version,
        "update_available": update_available,
        "security_advisory": security_advisory,
        "released_at": validated.get("released_at", "") if validated else "",
        "image_digest": validated.get("image_digest", "") if validated else "",
        "changelog_entries": changelog_entries,
        "source_kind": source_kind,
        "source_label": source_label,
        "managed_by_lease": managed_by_lease,
        "checked_at": checked_at,
        "last_error": last_error,
        "core_check_enabled": enabled,
        "core_check_source": enabled_source,
        "agent": agent,
        "pending_request": pending,
        "last_run": last_run,
        "maintenance_window": maint,
        "hosted": hosting.hosted(),
    }


def corner_pill(db: Session | None, user: User | None, *, limited: bool) -> dict[str, Any] | None:
    """Return the subtle Admin-only topbar update pill context, or ``None``.

    Strictly hidden from non-Admins, custom roles, tag-limited Admins, and when up to date.
    Never performs outbound HTTP during page rendering; performs at most 1-2 lightweight DB lookups.
    """
    if db is None or user is None or getattr(user, "role", None) != "admin" or limited:
        return None
    try:
        raw_payload: Any = None
        ext_meta = _extension_release_metadata(db)
        if ext_meta and ext_meta.get("managed_by_lease"):
            raw_payload = ext_meta.get("payload")
        elif not hosting.hosted():
            raw_payload = app_settings.get(db, KEY_LATEST_CACHE, None)
        if not isinstance(raw_payload, dict):
            return None
        latest = normalise_version(raw_payload.get("latest_version"))
        if not latest or not is_newer(latest, __version__):
            return None
        security = bool(raw_payload.get("security_advisory", False))
    except Exception:  # noqa: BLE001
        log.debug("updates: corner pill lookup failed", exc_info=True)
        return None
    return {
        "version": latest,
        "security": security,
        "href": "/admin/updates",
        "label": f"Security update {latest}" if security else f"Update {latest}",
    }
