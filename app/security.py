"""Password hashing, CSRF tokens, secret encryption and request guards.

Everything security-sensitive lives here so it is reviewed in one place.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import secrets
import time
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import case, func, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.constants import ROLES
from app.models import EndedSession, SignInAccount, User, utcnow

# ---------------------------------------------------------------- passwords
# scrypt from the standard library; parameters follow the OWASP minimum
# (N=2**15 is the interactive-login recommendation; r=8, p=1).
_N, _R, _P = 2**15, 8, 1
_MAXMEM = 128 * 1024 * 1024
LOCKOUT_THRESHOLD = 5
LOCKOUT_MINUTES = 15
MAX_PASSWORD_LENGTH = 1024  # characters; keeps a single hash's input cost bounded

# Each scrypt run costs 32 MiB of memory; at most four may overlap so concurrent
# sign-ins cannot make the process balloon (a deliberate back-pressure, not a bug).
_HASH_SLOTS = threading.BoundedSemaphore(4)
# A check waits at most this long for a slot (3.6.1, #485), so a flood of sign-ins cannot hold every worker thread.
HASH_WAIT_SECONDS = 5.0


class HashBusy(HTTPException):
    """No hashing slot came free in time: the request is refused with 429 (the branded page, or JSON under /api/)."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_429_TOO_MANY_REQUESTS, "The server is busy checking passwords. Wait a moment and try again.")


@contextmanager
def _hash_slot():
    """Hold one of the _HASH_SLOTS, or raise HashBusy after HASH_WAIT_SECONDS."""
    if not _HASH_SLOTS.acquire(timeout=HASH_WAIT_SECONDS):
        raise HashBusy()
    try:
        yield
    finally:
        _HASH_SLOTS.release()


def hash_password(password: str) -> str:
    """Hash a new password. Callers validate first, so an over-long password is a programming error."""
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")
    salt = secrets.token_bytes(16)
    with _HASH_SLOTS:
        digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=_MAXMEM, dklen=32)
    return "scrypt${}${}${}${}${}".format(_N, _R, _P, base64.b64encode(salt).decode(), base64.b64encode(digest).decode())


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check. A missing hash still burns a hash so timing does not reveal the account."""
    if not stored or len(password) > MAX_PASSWORD_LENGTH:
        # Same timing path as a missing hash, so an over-long password reveals nothing.
        with _hash_slot():
            hashlib.scrypt(b"x", salt=b"0" * 16, n=_N, r=_R, p=_P, maxmem=_MAXMEM, dklen=32)
        return False
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        with _hash_slot():
            actual = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p), maxmem=_MAXMEM, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


@functools.lru_cache(maxsize=1)
def _common_passwords() -> frozenset[str]:
    """Curated blocklist of commonly breached, sequential, and keyboard-walk passwords (#150)."""
    path = Path(__file__).resolve().parent / "data" / "common_passwords.txt"
    entries: set[str] = {"password1234", "passwordpassword", "123456789012", "qwertyuiopas"}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip().lower()
            if word and not word.startswith("#"):
                entries.add(word)
    return frozenset(entries)


def is_common_password(password: str | None) -> bool:
    """On the blocklist, ignoring case and surrounding spaces."""
    return (password or "").strip().lower() in _common_passwords()


def password_problems(password: str, minimum: int) -> list[str]:
    problems = []
    if len(password) < minimum:
        problems.append(f"Use at least {minimum} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        problems.append("Use at most 1024 characters.")
    if is_common_password(password):
        problems.append("That password is too common.")
    return problems


# An attempt reserved on an account is forgotten after this long even if the request that took it died.
ATTEMPT_SECONDS = 30
_ATTEMPT_SCOPE = "account_attempt"


def _attempt_key(ident: int) -> dict:
    """The rate_limits row holding an account's running checks."""
    return {"scope": _ATTEMPT_SCOPE, "key": str(ident)}


def _attempt_account(ident: int, *columns):
    """The account's own row, locked."""
    return select(*(getattr(SignInAccount, name) for name in columns)).where(
        SignInAccount.person_id == ident
    ).with_for_update(key_share=True)


def reserve_attempt(db: Session, ident: int, most_wrong_codes: int | None = None) -> bool:
    """Take one of the account's remaining tries before a password or code is checked (after 3.19.1). Commits.

    Only LOCKOUT_THRESHOLD wrong answers lock an account, so no more than that many may be checked at once: the
    wrong answers already counted plus the checks still running must stay under it. Without this, requests sent
    together all pass the lock test and are all checked before the first is counted. The account row is locked only
    while the try is taken, never while the hash runs. False when the account is locked or has no try left.
    ``most_wrong_codes`` adds the code step's own limit (local_mfa.MAX_FAILURES). Every True must be followed by
    ``release_attempt``.
    """
    columns = ["failed_logins", "locked_until"] + (["mfa_failures"] if most_wrong_codes is not None else [])
    row = db.execute(_attempt_account(ident, *columns)).one_or_none()
    if row is None or (row.locked_until is not None and row.locked_until > utcnow()):
        db.commit()
        return False
    key = {**_attempt_key(ident), "window": float(ATTEMPT_SECONDS)}
    running = db.execute(_ALLOW_SQL, key).scalar() or 0
    if (row.failed_logins or 0) + running >= LOCKOUT_THRESHOLD or (
            most_wrong_codes is not None and (row.mfa_failures or 0) + running >= most_wrong_codes):
        db.commit()
        return False
    db.execute(_RECORD_SQL, {**key, "keep": LOCKOUT_THRESHOLD - 1})
    db.commit()
    return True


def release_attempt(db: Session, ident: int) -> None:
    """Give a reserved try back. Does not commit: the caller commits it with whatever the check decided."""
    # The account row first, as reserve_attempt takes them, so the two can never wait on each other.
    db.execute(_attempt_account(ident, "failed_logins"))
    db.execute(_RELEASE_SQL, _attempt_key(ident))


def _count_failure(db: Session, person_id: int, now) -> None:
    """Count one wrong password against the account and apply the lockout when the threshold is reached.

    One SQL statement: two racing failures can never lose an update, and the lockout is applied on the counted
    value. An account without a password (Microsoft sign-in only) is never counted by the callers, so wrong
    passwords typed against it cannot lock or touch it.
    """
    failures = func.coalesce(SignInAccount.failed_logins, 0) + 1
    locks = failures >= LOCKOUT_THRESHOLD
    counted = db.execute(
        update(SignInAccount).where(SignInAccount.person_id == person_id).values(
            failed_logins=case((locks, 0), else_=failures),
            locked_until=case((locks, now + timedelta(minutes=LOCKOUT_MINUTES)),
                              else_=SignInAccount.locked_until),
        ).returning(SignInAccount.failed_logins)
    ).scalar()
    if counted == 0:  # the count was reset by this very failure: the account has just been locked (#492)
        from app.platform.services import security_events

        security_events.record(db, "account_locked", family=security_events.SIGN_IN, reason="too many wrong passwords",
                               entity_type="user", entity_id=person_id,
                               summary=f"Account locked for {LOCKOUT_MINUTES} minutes after {LOCKOUT_THRESHOLD} wrong passwords")
    db.commit()


def check_own_password(request: Request, db: Session, user: User, password: str) -> str:
    """Re-check the signed-in person's own password for a sensitive step (#340).

    Returns "ok", "wrong" or "throttled". A wrong password counts towards the account lockout and the
    per-network throttle exactly as at sign-in, so these pages cannot be used to guess the password from a
    stolen session. While the account is locked or the network is throttled the password is not tried.
    """
    from app.platform.services.client_address import throttle_address

    limiter = throttle(request, "login_throttle")
    address = throttle_address(request)
    now_mono = time.monotonic()
    if not limiter.allow(address, now_mono):
        return "throttled"
    now = utcnow()
    if user.locked_until and user.locked_until > now:
        verify_password(password, None)
        return "throttled"
    if not limiter.acquire(address, now_mono):  # counted before the hash (#485), in one step with the test
        return "throttled"
    person_id, stored = user.id, user.password_hash
    if stored and not reserve_attempt(db, person_id):
        verify_password(password, None)
        return "throttled"
    reserved = bool(stored)
    try:
        ok = verify_password(password, stored)
        if reserved:
            release_attempt(db, person_id)
            reserved = False
            if ok:
                db.commit()
            else:
                _count_failure(db, person_id, now)  # commits the count and the release together
    except HashBusy:
        return "throttled"
    finally:
        if reserved:
            release_attempt(db, person_id)
            db.commit()
    if ok:
        limiter.release(address, now_mono)
        return "ok"
    return "wrong"


def authenticate(db: Session, email: str, password: str,
                 code_follows: Callable[[User], bool] | None = None) -> User | None:
    """Return the user on success. Tracks failures and applies a temporary lockout.

    ``code_follows`` (3.7.0, #493, AUTH-005) says whether an authenticator step comes next for this person. When
    it does, a right password does not clear the failure count or the lockout: the code step does that once the
    code passes (local_mfa.check), so a password alone never wipes the record of wrong guesses. An account that was
    locked while the hash ran is refused even with the right password.

    The account is read, then the read transaction ends before the hash runs (2.12.0 review fix):
    a hash can wait for one of the _HASH_SLOTS, and a burst of sign-ins must not hold a pooled
    database connection each while it waits, or the pool runs dry and /healthz fails with it.
    """
    row = (db.query(User.id, SignInAccount.password_hash, User.is_active, SignInAccount.locked_until)
           .outerjoin(SignInAccount, SignInAccount.person_id == User.id)
           .filter(User.email == email.strip().lower()).one_or_none())
    db.commit()  # nothing written yet: this only hands the connection back to the pool
    now = utcnow()
    if row is None:
        verify_password(password, None)
        return None
    if row.locked_until and row.locked_until > now:
        verify_password(password, None)
        return None
    # After 3.19.1: a try is reserved on the account first; with none left the answer is the locked account's.
    reserved = bool(row.is_active and row.password_hash)
    if reserved and not reserve_attempt(db, row.id):
        verify_password(password, None)
        return None
    try:
        # Hash exactly once on every path, so a deactivated account answers in the same time as any other.
        password_ok = verify_password(password, row.password_hash if row.is_active else None)
        if reserved:
            release_attempt(db, row.id)
            reserved = False
            if password_ok:
                db.commit()
            else:
                _count_failure(db, row.id, now)  # commits the count and the release together
    finally:
        if reserved:  # the hash never ran (HashBusy): the try was not used
            release_attempt(db, row.id)
            db.commit()
    if not row.is_active or not password_ok:
        return None
    user = db.get(User, row.id, populate_existing=True)
    if user is None or not user.is_active:  # deleted or deactivated while the hash ran
        db.rollback()
        return None
    if user.locked_until and user.locked_until > utcnow():  # locked while the hash ran (3.7.0, #493)
        db.rollback()
        return None
    if code_follows is None or not code_follows(user):
        user.failed_logins = 0
        user.locked_until = None
    # last_sign_in_at is recorded by the caller once the sign-in is complete (#381): after the password policy
    # and any code step, not here.
    db.commit()
    return user


# ---------------------------------------------------------- sign-in throttle
class RateWindow:
    """Sliding-window limiter: at most `limit` events per key per `window` seconds.

    Two backends with one behaviour (#412). Given a session factory (``factory``, here or on the call) the events
    live in the ``rate_limits`` table, one row per scope and key, so every web worker and every process agrees; the
    count, the window and the clock are the database's, and the ``now`` argument is ignored. Without a factory the
    events live in this process's memory against the caller's own clock: that is for unit tests and tools that have
    no database, never for the running app (the app binds every limiter, see ``throttle``).
    """

    MAX_KEYS = 10000

    def __init__(self, scope: str | None, window: float, limit: int, max_keys: int = MAX_KEYS, factory=None):
        self.scope = scope
        self.window = window
        self.limit = limit
        self.max_keys = max_keys
        self.factory = factory
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    # ---- the shared (PostgreSQL) backend
    def _db_allow(self, factory, key: str) -> bool:
        with factory() as db:
            hits = db.execute(_ALLOW_SQL, {"scope": self.scope, "key": _db_key(key), "window": float(self.window)}).scalar()
            db.rollback()  # read only: hands the connection straight back
        return (hits or 0) < self.limit

    def _db_record(self, factory, key: str) -> None:
        with factory() as db:
            db.execute(_RECORD_SQL, {"scope": self.scope, "key": _db_key(key), "window": float(self.window),
                                     "keep": max(self.limit - 1, 0)})
            db.commit()

    def _db_release(self, factory, key: str) -> None:
        with factory() as db:
            db.execute(_RELEASE_SQL, {"scope": self.scope, "key": _db_key(key)})
            db.commit()

    # ---- the in-process backend
    def _prune(self, key: str, now: float) -> None:
        """Drop this key's failures that fell out of the window (and the key when it empties)."""
        timestamps = self._failures.get(key)
        if timestamps is None:
            return
        fresh = [t for t in timestamps if now - t < self.window]
        if fresh:
            self._failures[key] = fresh
        else:
            del self._failures[key]

    def _allow(self, key: str, now: float | None, factory) -> bool:
        factory = factory or self.factory
        if factory is not None:
            return self._db_allow(factory, key)
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(key, now)
            return len(self._failures.get(key, ())) < self.limit

    def _release(self, key: str, now: float | None, factory) -> None:
        factory = factory or self.factory
        if factory is not None:
            self._db_release(factory, key)
            return
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(key, now)
            hits = self._failures.get(key)
            if hits:
                hits.pop()  # the newest: the list is appended in time order
                if not hits:
                    del self._failures[key]

    def _acquire(self, key: str, now: float | None, factory) -> bool:
        """Count one event only if the key is still under its limit, in one step: of requests sent together, no
        more than the limit get True (after 3.19.1; a separate test and record let them all through)."""
        factory = factory or self.factory
        if factory is not None:
            with factory() as db:
                taken = db.execute(_ACQUIRE_SQL, {"scope": self.scope, "key": _db_key(key),
                                                  "window": float(self.window), "limit": self.limit,
                                                  "keep": max(self.limit - 1, 0)}).scalar()
                db.commit()
            return taken is not None
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(key, now)
            if len(self._failures.get(key, ())) >= self.limit:
                return False
            if key not in self._failures and len(self._failures) >= self.max_keys:
                del self._failures[next(iter(self._failures))]
            self._failures.setdefault(key, []).append(now)
            return True

    def _record(self, key: str, now: float | None, factory) -> None:
        factory = factory or self.factory
        if factory is not None:
            self._db_record(factory, key)
            return
        now = time.monotonic() if now is None else now
        with self._lock:
            self._prune(key, now)
            if key not in self._failures and len(self._failures) >= self.max_keys:
                del self._failures[next(iter(self._failures))]  # oldest key dropped first
            self._failures.setdefault(key, []).append(now)


class LoginThrottle(RateWindow):
    """Sign-in limiter: at most `max_failures` failures per key per `window` seconds.

    From 3.4.0 (#412) the counts live in PostgreSQL once the app binds the limiter (``throttle``), so two web workers
    share them and a restart no longer forgets them; the per-account lockout stays the other control.
    """

    WINDOW_SECONDS = 300.0
    MAX_FAILURES = 20

    def __init__(
        self,
        window: float = WINDOW_SECONDS,
        max_failures: int = MAX_FAILURES,
        max_keys: int = RateWindow.MAX_KEYS,
        scope: str | None = None,
        factory=None,
    ):
        """Create a limiter; the constructor arguments let tests use small budgets."""
        super().__init__(scope, window, max_failures, max_keys, factory)

    @property
    def max_failures(self) -> int:
        return self.limit

    def allow(self, key: str, now: float | None = None, factory=None) -> bool:
        """True when this key has fewer than `max_failures` failures inside the window."""
        return self._allow(key, now, factory)

    def record_failure(self, key: str, now: float | None = None, factory=None) -> None:
        """Count one failure for `key`."""
        self._record(key, now, factory)

    def acquire(self, key: str, now: float | None = None, factory=None) -> bool:
        """Count one attempt for `key` if it has one left, atomically; False when it has none. Use this, not
        ``allow`` then ``record_failure``, before checking a secret."""
        return self._acquire(key, now, factory)

    def release(self, key: str, now: float | None = None, factory=None) -> None:
        """Take back the newest count for `key`: a sign-in is counted before its password is checked (#485), and a
        right password gives that count back."""
        self._release(key, now, factory)


def throttle(request: Request, name: str) -> LoginThrottle:
    """The limiter ``request.app.state.<name>`` (login_throttle, reset_throttle, invite_throttle), bound to this
    app's database and given its scope on first use. Tests that put their own limiter on the app get the same."""
    limiter: LoginThrottle = getattr(request.app.state, name)
    if limiter.factory is None:
        limiter.factory = request.app.state.session_factory
    if limiter.scope is None:
        limiter.scope = name.removesuffix("_throttle")
    return limiter


_KEY_LIMIT = 120


def _db_key(key: str) -> str:
    """The key as stored: short keys as they are, long ones as a hash (a key is an address, but never trust that)."""
    return key if len(key) <= _KEY_LIMIT else "h:" + hashlib.sha256(key.encode()).hexdigest()


_NOW = "(statement_timestamp() AT TIME ZONE 'UTC')"
_ALLOW_SQL = text(
    f"SELECT count(*) FROM rate_limits, unnest(hits) AS h "
    f"WHERE scope = :scope AND key = :key AND h > {_NOW} - make_interval(secs => :window)"
)
# One atomic statement: insert the key's row, or on conflict (another worker got there first) drop the hits that left
# the window, keep the newest `keep` of the rest and add this one. The row lock makes two racing failures both count.
# Forget the newest hit of a key: a sign-in that turned out right gives back the attempt counted before its hash (#485).
_RELEASE_SQL = text(
    "UPDATE rate_limits SET hits = ARRAY(SELECT x.h FROM unnest(hits) AS x(h) ORDER BY x.h DESC OFFSET 1) "
    "WHERE scope = :scope AND key = :key"
)
_RECORD_SQL = text(
    f"INSERT INTO rate_limits (scope, key, hits, expires_at) "
    f"VALUES (:scope, :key, ARRAY[{_NOW}], {_NOW} + make_interval(secs => :window)) "
    f"ON CONFLICT (scope, key) DO UPDATE SET "
    f"hits = ARRAY(SELECT x.h FROM unnest(rate_limits.hits) AS x(h) "
    f"WHERE x.h > {_NOW} - make_interval(secs => :window) ORDER BY x.h DESC LIMIT :keep) || EXCLUDED.hits, "
    f"expires_at = EXCLUDED.expires_at"
)
# _RECORD_SQL that writes only while the key is under its limit. ON CONFLICT locks the row and reads its latest
# version, so racing requests are judged one after another; no row comes back for the one that is over. An empty
# limiter (limit 0) is never asked.
_ACQUIRE_SQL = text(
    f"{_RECORD_SQL.text} WHERE (SELECT count(*) FROM unnest(rate_limits.hits) AS x(h) "
    f"WHERE x.h > {_NOW} - make_interval(secs => :window)) < :limit RETURNING 1"
)


def purge_rate_limits(db: Session) -> int:
    """Delete the limiter rows whose newest event left its window (#412). Core ``notifications-housekeeping`` and
    hourly ``ai-housekeeping`` call it; it does not commit. Returns the number of rows deleted."""
    return cast(CursorResult[Any], db.execute(text(f"DELETE FROM rate_limits WHERE expires_at < {_NOW}"))).rowcount or 0


# --------------------------------------------------------------------- CSRF
def csrf_token(request: Request) -> str:
    """Per-session token, created on first use. Rendered into every form."""
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def require_csrf(request: Request) -> None:
    """Dependency for every state-changing request (POST/PUT/PATCH/DELETE).

    A session without a token is refused before the body is read (2.12.0 review fix), so a
    visitor without a session cannot make a route that reads its form here (form_fields) parse and
    spool a large multipart body. FastAPI parses declared Form(...) parameters before dependencies
    run, so for those routes the request size cap in app.main is the protection.
    """
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    expected = request.session.get("csrf")
    if not expected or not isinstance(expected, str):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or missing CSRF token")
    supplied: object = request.headers.get("x-csrf-token")
    if not supplied:
        form = await request.form()
        supplied = form.get("csrf_token")
    # compare_digest refuses non-ASCII text with a TypeError, so such a token is simply wrong.
    if not isinstance(supplied, str) or not supplied or not supplied.isascii() \
            or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or missing CSRF token")


# ------------------------------------------------------- secret encryption
class SecretBox:
    """Fernet wrapper for connector credentials. Raises if no key is configured."""

    def __init__(self, key: str):
        if not key:
            raise RuntimeError("ENCRYPTION_KEY is not set; connector secrets cannot be stored.")
        from app.platform.services import keyring

        self._fernet = keyring.fernet(key)

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    def encrypt(self, data: dict) -> str:
        return self._fernet.encrypt(json.dumps(data).encode()).decode()

    def decrypt(self, token: str | None) -> dict:
        if not token:
            return {}
        try:
            return json.loads(self._fernet.decrypt(token.encode()))
        except InvalidToken as exc:
            raise RuntimeError("Stored connector secret cannot be decrypted with the current ENCRYPTION_KEY.") from exc


# --------------------------------------------------------- request guards
def set_account_active(db: Session, user: User, active: bool) -> None:
    """End all earlier browser sessions in the transaction that disables this account."""
    if user.is_active and not active:
        db.execute(update(SignInAccount).where(SignInAccount.person_id == user.id)
                   .values(mfa_counter=SignInAccount.mfa_counter + 1))
    user.is_active = active


_CREDENTIAL_STAMP_DOMAIN = b"assizio-credential-stamp-v2"
_ONCE_TOKEN_DOMAIN = b"assizio-once-token-v1"
_ONCE_TOKEN_SESSION_KEY = "_once_token"
_ONCE_TOKEN_TTL_SECONDS = 60


def _credential_stamp_key(secret_key: str) -> bytes:
    """Derive a purpose-specific HMAC key from SECRET_KEY so session credential stamps never
    reuse the raw session-cookie signing key directly (#142)."""
    return hmac.new(secret_key.encode(), _CREDENTIAL_STAMP_DOMAIN, hashlib.sha256).digest()


def _once_token_aead(secret_key: str) -> AESGCM:
    """Short-lived AES-256-GCM AEAD keyed with a purpose-specific key derived from SECRET_KEY (#123)."""
    derived = hmac.new(secret_key.encode(), _ONCE_TOKEN_DOMAIN, hashlib.sha256).digest()
    return AESGCM(derived)


def stash_once_token(request: Request, scope: str, token: str, *, meta: dict[str, Any] | None = None) -> None:
    """Encrypt a newly issued API token into the session so a 303 redirect can show it strictly once (#123)."""
    aead = _once_token_aead(request.app.state.settings.secret_key)
    nonce = secrets.token_bytes(12)
    payload = json.dumps({
        "scope": scope,
        "token": token,
        "meta": meta or {},
        "exp": int(time.time()) + _ONCE_TOKEN_TTL_SECONDS,
    }).encode("utf-8")
    ct = aead.encrypt(nonce, payload, scope.encode("utf-8"))
    request.session[_ONCE_TOKEN_SESSION_KEY] = base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def pop_once_token(request: Request, scope: str) -> tuple[str | None, dict[str, Any]]:
    """Pop and decrypt a one-time API token for ``scope`` (at most 60 seconds old). Returns (None, {}) otherwise."""
    raw = request.session.pop(_ONCE_TOKEN_SESSION_KEY, None)
    if not isinstance(raw, str) or not raw:
        return None, {}
    try:
        blob = base64.urlsafe_b64decode(raw.encode("ascii"))
        if len(blob) <= 12:
            return None, {}
        nonce, ct = blob[:12], blob[12:]
        aead = _once_token_aead(request.app.state.settings.secret_key)
        data = json.loads(aead.decrypt(nonce, ct, scope.encode("utf-8")).decode("utf-8"))
    except (InvalidTag, ValueError, TypeError):
        return None, {}
    if (
        not isinstance(data, dict)
        or data.get("scope") != scope
        or not isinstance(data.get("token"), str)
        or int(data.get("exp") or 0) < int(time.time())
    ):
        return None, {}
    meta = data.get("meta")
    return data["token"], meta if isinstance(meta, dict) else {}


def credential_stamp(user: User, secret_key: str) -> str:
    """Short HMAC of the user's current password hash, stored in the session at sign-in.

    Changing or resetting the password changes the hash (new salt), so every session issued
    before the change stops matching and is rejected. Keyed with a purpose-specific key derived
    from SECRET_KEY (#142) so the stamp never reuses the raw session-cookie signing key.
    """
    material = user.password_hash or ""
    if user.entra_object_id:
        material += f"|entra:{user.entra_tenant_id}:{user.entra_object_id}"
    # The counter advances on authenticator changes and account disablement. It never
    # resets on reactivation, even for accounts without an authenticator or password.
    if getattr(user, "mfa_counter", 0):
        material += f"|mfa:{user.mfa_counter}"
    return hmac.new(_credential_stamp_key(secret_key), material.encode(), hashlib.sha256).hexdigest()[:32]


SIGN_IN_METHODS = ("password", "entra")

SID_KEY = "sid"
STARTED_KEY = "at"
# #341: a session ends this long after sign-in however busy it is (the 8-hour idle limit is the cookie's max_age).
SESSION_ABSOLUTE_SECONDS = 24 * 3600


def end_session(db: Session, request: Request) -> None:
    """Record this session's id as ended (sign-out), so a copy of the cookie stops working (#341).

    The row only needs to outlast the longest a session can live, so it expires after the absolute age. Rows past
    their expiry are pruned here. A cookie from before this change has no id and cannot be recorded.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    sid = request.session.get(SID_KEY)
    now = utcnow()
    db.query(EndedSession).filter(EndedSession.expires_at < now).delete(synchronize_session=False)
    if isinstance(sid, str) and sid:
        db.execute(
            pg_insert(EndedSession)
            .values(sid=sid, expires_at=now + timedelta(seconds=SESSION_ABSOLUTE_SECONDS))
            .on_conflict_do_nothing(index_elements=[EndedSession.sid])
        )
    db.commit()


def consume_review_export(db: Session, binding: str) -> bool:
    """Atomically retire an Entra export confirmation across all web workers before issuing evidence.

    An export is a short-lived, single-use grant within the browser session. Its prefix cannot occur
    in a URL-safe browser session ID. Keep only the binding digest for the five-minute confirmation
    period plus another five minutes for clock skew. As with password checks, call before writing.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    sid = "review:" + base64.urlsafe_b64encode(bytes.fromhex(binding)).decode("ascii")
    now = utcnow()
    db.query(EndedSession).filter(EndedSession.expires_at < now, EndedSession.sid.startswith("review:")).delete(
        synchronize_session=False)
    accepted = db.scalar(
        pg_insert(EndedSession).values(sid=sid, expires_at=now + timedelta(minutes=10))
        .on_conflict_do_nothing(index_elements=[EndedSession.sid]).returning(EndedSession.sid)
    )
    db.commit()
    return accepted is not None


def session_expired(db: Session, request: Request) -> bool:
    """True when this session was signed out, or is older than the absolute limit (#341).

    A cookie from before this change has neither an id nor a start time: it keeps working, and gets a start time
    now, so it too ends within the absolute limit.
    """
    sid = request.session.get(SID_KEY)
    if isinstance(sid, str) and sid and db.get(EndedSession, sid) is not None:
        return True
    started = request.session.get(STARTED_KEY)
    if not isinstance(started, int):
        request.session[STARTED_KEY] = int(time.time())
        return False
    return time.time() - started > SESSION_ABSOLUTE_SECONDS


def start_session(request: Request, user: User, via: str | None = None) -> None:
    """Begin a fresh session for ``user`` (call after authentication or after an own-password change).

    ``via`` records how the person signed in ("password" or "entra"). When it is omitted for the
    same user (a re-stamp after changing the password) the session keeps its method.
    """
    same_user = request.session.get("uid") == user.id
    csrf = request.session.get("csrf") if same_user else None
    previous = request.session.get("via") if same_user else None
    # A re-stamp (``via`` omitted, same user) keeps the authenticator mark (2.18.0): changing your own password
    # must not undo the code step you passed.
    kept_mfa = bool(request.session.get(MFA_MARK)) if same_user and via is None else False
    method = via or (previous if previous in SIGN_IN_METHODS else "password")
    if method not in SIGN_IN_METHODS:
        raise ValueError(method)
    request.session.clear()
    request.session["uid"] = user.id
    request.session[SID_KEY] = secrets.token_urlsafe(18)  # #341: lets sign-out end this session on the server
    request.session[STARTED_KEY] = int(time.time())       # #341: the absolute age limit counts from here
    request.session["cred"] = credential_stamp(user, request.app.state.settings.secret_key)
    request.session["via"] = method
    if csrf:
        request.session["csrf"] = csrf  # same user re-stamped: keep forms already open working
    if kept_mfa:
        request.session[MFA_MARK] = True


MFA_MARK = "mfa"            # set on a password session once the authenticator code step passed (2.18.0)
PENDING_KEY = "mfa_pending"  # a half-signed-in session: the password was right, the code is still to come
PENDING_SECONDS = 300


def mark_mfa(request: Request) -> None:
    """Record on the current session that the authenticator code step passed."""
    request.session[MFA_MARK] = True


def start_pending(request: Request, user: User, next_url: str) -> None:
    """After a right password, for an account that needs the code step: a session holding only the pending
    account, the time and its stamp, never ``uid``, so every page but the code pages refuses it."""
    request.session.clear()
    request.session[PENDING_KEY] = {"uid": user.id, "at": int(time.time()),
                                    "cred": credential_stamp(user, request.app.state.settings.secret_key),
                                    "next": next_url}


def pending_user(request: Request) -> User | None:
    """The account a half-signed-in session is for, while it is fresh (PENDING_SECONDS), active, its stamp
    still matches and password sign-in is still allowed for it; otherwise None (and the pending state goes)."""
    from app.platform.services import sso

    data = request.session.get(PENDING_KEY)
    user = None
    if isinstance(data, dict) and isinstance(data.get("uid"), int) and isinstance(data.get("at"), int) \
            and isinstance(data.get("cred"), str):
        if 0 <= time.time() - data["at"] <= PENDING_SECONDS:
            candidate = request.state.db.get(User, data["uid"])
            if candidate is not None and candidate.is_active and hmac.compare_digest(
                    data["cred"], credential_stamp(candidate, request.app.state.settings.secret_key)) \
                    and sso.password_allowed(sso.current_policy(request.app), candidate):
                user = candidate
    if user is None:
        request.session.pop(PENDING_KEY, None)
    return user


def pending_next(request: Request) -> str:
    data = request.session.get(PENDING_KEY)
    value = data.get("next") if isinstance(data, dict) else None
    return value if isinstance(value, str) else "/"


def session_allowed(request: Request, user: User) -> bool:
    """Does the sign-in policy still allow this session's method? (Microsoft sign-in, 2.2.0.)

    A password session ends once password sign-in is switched off, unless the user is a
    break-glass admin; a Microsoft session ends once Microsoft sign-in is switched off.
    Sessions from before 2.2.0 carry no method and count as password sessions.
    """
    from app.platform.services import sso

    policy = sso.current_policy(request.app)
    if request.session.get("via") == "entra":
        return sso.entra_session_allowed(policy, user)  # 3.7.0 (#493): and the person's tenant is still listed
    if not sso.password_allowed(policy, user):
        return False
    # 2.18.0: a password session needs the authenticator mark when the account has an app or the admin's
    # setting requires one, so switching the requirement on ends password sessions that never passed a code.
    from app.platform.services import local_mfa

    return bool(request.session.get(MFA_MARK)) or not local_mfa.needs_code(request.app, user)


def current_user(request: Request) -> User:
    """Dependency: the signed-in, active user, or 401. HTML routes turn 401 into a redirect."""
    user_id = request.session.get("uid")
    if not user_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required")
    db: Session = request.state.db
    user = db.get(User, user_id)
    stamp = request.session.get("cred")
    if (
        user is None
        or not user.is_active
        or not isinstance(stamp, str)
        or not hmac.compare_digest(stamp, credential_stamp(user, request.app.state.settings.secret_key))
        or not session_allowed(request, user)
        or session_expired(db, request)
    ):
        request.session.clear()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in required")
    # 2.44.0: a person limited by tag sees only their part of the register for the rest of this request.
    from app.platform.services import access

    access.install(db, user)
    return user


def require_role(minimum: str) -> Callable[[User], User]:
    """Dependency factory: `Depends(require_role("editor"))`. Roles ascend staff < viewer < editor < admin."""
    if minimum not in ROLES:
        raise ValueError(minimum)

    def _dep(user: User = Depends(current_user)) -> User:
        if user.role not in ROLES or ROLES.index(user.role) < ROLES.index(minimum):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return user

    _dep.minimum_role = minimum  # type: ignore[attr-defined]
    return _dep
