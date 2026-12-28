"""What's new (2.35.0, FINAL; docs/WHATS-NEW-SPEC.md): every release from 2.0.0 in plain words, newest first.

The entries are hand-written in app/data/whats_new.json, one per release. ``parse`` checks the file's shape; a file
that fails shows a short notice on the page instead of the list. ``wording_problems`` holds the wording rules a test
applies to the shipped file: the text is for customers, so it names no files, code, internal tools, hosting
providers or one organisation's people.

#1006: an entry may carry ``core``, the same summary and lists for a register without a commercial module. Such a
register lists only the releases that have one (``for_edition``), so it is never told about a feature it does not have.
The newest release always has one.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import __version__
from app.models import AppSetting, User, utcnow
from app.platform.services import entitlements, jobs
from app.collaboration.services import notifications
from app.platform.services.lock_ids import WHATS_NEW_ANNOUNCE_LOCK_ID as ANNOUNCE_LOCK_ID  # one announcement at a time (#347)

log = logging.getLogger(__name__)

DATA = Path(__file__).resolve().parents[2] / "data" / "whats_new.json"
EMAIL_JOB = "whats_new.emails"  # the job kind (app/platform/services/job_handlers.py)
ANNOUNCED_KEY = "whats_new.announced"  # #268: the version last announced to people (not an audited setting)
KEYS = frozenset({"version", "date", "summary", "admin", "changed", "fixed"})
CORE = "core"  # the one optional key
LISTS = ("admin", "changed", "fixed")
CORE_KEYS = frozenset({"summary", *LISTS})
MAX_TEXT = 600  # characters in one sentence or summary
MAX_LINES = 30  # sentences in one list
_VERSION = re.compile(r"(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){2}", re.ASCII)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)

# Names customers must not see: build, test and hosting tools, hosting providers, and the names of one
# organisation or person. Matched as whole words, ignoring case. Connector and Microsoft product names are product
# features and allowed.
FORBIDDEN = (
    "pytest", "xdist", "testmon", "playwright", "impeccable", "alembic", "uvicorn", "gunicorn", "sqlalchemy",
    "fastapi", "jinja", "docker", "dockerfile", "docker compose", "github", "git", "postgres", "postgresql",
    "psql", "fernet", "scrypt", "pip", "venv", "cron", "crontab", "systemctl", "container", "database migration",
    "schema", "lightsail", "aws", "amazon", "hetzner", "digitalocean", "linode",
)
# Whole words or phrases, ignoring case, with a plural s (migrations, containers).
_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(re.escape(w).replace(r"\ ", r"\s+") for w in
                                             sorted(FORBIDDEN, key=len, reverse=True)) + r")s?\b", re.I)
_RULES = (
    (re.compile(r"[\u2012\u2013\u2014\u2015\u2212]|\s-{1,2}\s"), "an en or em dash"),
    (re.compile("!"), "an exclamation mark"),
    (re.compile("`"), "a backtick"),
    (re.compile(r"\b[\w-]+\.(py|html|md|sh|css|js|json|ya?ml|toml|txt|ini|cfg|env|log|sql)\b|(?<![\w.])\.[a-z]\w*\b", re.I),
     "a file name"),
    (re.compile(r"(?<![\w.])/?[\w-]+/[\w./-]*[\w-]\.\w+|\b(?!and/or\b)[a-z0-9_.-]+/[a-z0-9_.-]+\b", re.I), "a file path"),
    (re.compile(r"\b[a-z0-9]+_[a-z0-9_]+\b", re.I), "a code identifier"),
    # dotted names in lower case, as code writes them; Microsoft permission names (User.Read.All) are allowed
    (re.compile(r"\b[a-z_]+\.[a-z_]+\.[a-z_]+\b"), "a code identifier"),
    (re.compile(r"\b[a-z_]\w*\([^)]*\)", re.I), "a function call"),
    (re.compile(r"\bpython\d*\b|\s--[a-z]|\bsudo\b|\bapp\.cli\b", re.I), "a command"),
)


class WhatsNewError(ValueError):
    """The file does not have the shape the page needs."""


@dataclass(frozen=True)
class Release:
    version: str
    date: date
    summary: str
    admin: tuple[str, ...]
    changed: tuple[str, ...]
    fixed: tuple[str, ...]
    core: Release | None = None  # what the release holds for a register without a commercial module

    @property
    def anchor(self) -> str:
        return anchor(self.version)


def anchor(version: str) -> str:
    """The page anchor for a release: "v2-35-0"."""
    return "v" + version.replace(".", "-")


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WhatsNewError(f"{where} must be some text")
    if len(value) > MAX_TEXT:
        raise WhatsNewError(f"{where} is longer than {MAX_TEXT} characters")
    return " ".join(value.split())


def _notes(raw: dict, where: str) -> dict:
    """The summary and the three lists of a release, or of its ``core`` part."""
    notes: dict = {}
    for key in LISTS:
        items = raw[key]
        if not isinstance(items, list) or len(items) > MAX_LINES:
            raise WhatsNewError(f"{where}: {key} must be a list of at most {MAX_LINES} sentences")
        notes[key] = tuple(_text(item, f"{where} {key}") for item in items)
    notes["summary"] = _text(raw["summary"], f"{where} summary")
    return notes


def parse(data: object) -> list[Release]:
    """The releases, newest first. Raises WhatsNewError on any key, type, version or order the page cannot use."""
    if not isinstance(data, list) or not data:
        raise WhatsNewError("the file must hold a list of releases")
    out: list[Release] = []
    for n, raw in enumerate(data, 1):
        if not isinstance(raw, dict):
            raise WhatsNewError(f"release {n} must be an object")
        if set(raw) - {CORE} != KEYS:
            raise WhatsNewError(f"release {n} must have exactly the keys {sorted(KEYS)}")
        version = raw["version"]
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise WhatsNewError(f"release {n} has no version such as 2.35.0")
        try:
            ok = isinstance(raw["date"], str) and _DATE.fullmatch(raw["date"])
            when = date.fromisoformat(raw["date"]) if ok else None
        except ValueError:
            when = None
        if when is None:
            raise WhatsNewError(f"{version}: the date must be YYYY-MM-DD")
        core = None
        if CORE in raw:
            if not isinstance(raw[CORE], dict) or set(raw[CORE]) != CORE_KEYS:
                raise WhatsNewError(f"{version}: core must have exactly the keys {sorted(CORE_KEYS)}")
            core = Release(version, when, **_notes(raw[CORE], f"{version} core"))
        out.append(Release(version, when, **_notes(raw, version), core=core))
    versions = [r.version for r in out]
    if len({_key(v) for v in versions}) != len(versions):
        raise WhatsNewError("a version is listed twice")
    if [_key(v) for v in versions] != sorted((_key(v) for v in versions), reverse=True):
        raise WhatsNewError("releases must be listed newest first")
    return out


def load(path: Path | None = None) -> tuple[list[Release], str]:
    """(releases, problem). A file that cannot be read or parsed gives ([], a short problem) and is logged."""
    path = path or DATA
    try:
        return parse(json.loads(path.read_text(encoding="utf-8"))), ""
    except (OSError, ValueError) as exc:
        log.error("what's new could not be read from %s: %s", path, exc)
        return [], "The list of releases could not be read."


def core_only(state: entitlements.EntitlementState | None) -> bool:
    """Whether a register has no commercial module (False without a state, as in a direct unit test)."""
    return state is not None and not state.can_read_any(*entitlements.COMMERCIAL_MODULES)


def for_edition(releases: list[Release], state: entitlements.EntitlementState | None) -> list[Release]:
    """The releases as this register's edition reads them, newest first."""
    return [r.core for r in releases if r.core is not None] if core_only(state) else releases


def _newer(version: str, announced: object) -> bool:
    if not isinstance(announced, str) or not _VERSION.fullmatch(announced):
        return True
    return _key(version) > _key(announced)


def mark_announced(db: Session, version: str = __version__) -> None:
    """A register made with this version has nobody to tell that it is new (#1006). Functions flush; the caller commits."""
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ANNOUNCE_LOCK_ID})
    if db.query(AppSetting).filter(AppSetting.key == ANNOUNCED_KEY).populate_existing().one_or_none() is None:
        db.add(AppSetting(key=ANNOUNCED_KEY, value=version, updated_at=utcnow(), updated_by="whats-new"))
        db.flush()


def announce(db: Session, version: str = __version__, now: datetime | None = None) -> int:
    """#268 (Task X4): the worker calls this when it starts and every hour (#1006); opening What's new calls it too, for
    a register whose worker is not running. The first time this version is seen, every active person who is not Staff is told it is new,
    once per version (the notification centre drops Staff for this kind). The emails go out as a queued job. Returns how many were made; 0 once the
    version has been announced. Functions flush; the caller commits."""
    now = now or utcnow()
    # #347: one request announces. The lock is held until the caller commits, so a second visit at the same moment
    # waits, then reads the version the first one stored and does nothing. The first-ever announcement (no row yet)
    # cannot collide on the key either.
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ANNOUNCE_LOCK_ID})
    row = db.query(AppSetting).filter(AppSetting.key == ANNOUNCED_KEY).populate_existing().one_or_none()
    if row is not None and not _newer(version, row.value):
        return 0  # this version, or a later one before a return to this one, was announced already (#1006)
    if row is None:
        row = AppSetting(key=ANNOUNCED_KEY)
    row.value, row.updated_at, row.updated_by = version, now, "whats-new"
    db.add(row)
    db.flush()
    ids = [uid for (uid,) in db.query(User.id).filter(User.is_active.is_(True)).order_by(User.id)]
    # #347: the notifications are written here; their emails (only for people who chose email) are sent by the worker,
    # so no page load waits on mail. The slot key is unique for ever, so a version is queued once.
    made = notifications.emit(db, ids, "whats_new", "released", None, None, now=now, defer_email=True,
                              release_version=version)  # #429: the notification names its release
    if made:
        jobs.enqueue(db, EMAIL_JOB, {"ids": [n.id for n in made]}, actor="whats-new", slot_key=f"whats-new:{version}")
    return len(made)


def needs_admin(releases: list[Release]) -> list[Release]:
    """The releases with something for an admin to do, newest first."""
    return [r for r in releases if r.admin]


def wording_problems(text: str) -> list[str]:
    """What breaks the customer wording rules in one sentence (empty when it is fine)."""
    problems = [f"{label}: {m.group(0)!r}" for pattern, label in _RULES for m in [pattern.search(text)] if m]
    problems += [f"an internal name: {m.group(0)!r}" for m in _FORBIDDEN_RE.finditer(text)]
    return problems
