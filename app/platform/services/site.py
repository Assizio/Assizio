"""Organisation-wide settings that several features share (2.17.0, FINAL).

The register address is the public address people use to reach the register, such as
https://assets.example.org. Email alerts link to it, and the password reset email will build its link
from it: a link that a request from anyone can trigger must never take its address from the request's
Host header (OWASP Forgot Password Cheat Sheet), so it comes from this stored value only.
"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.platform.services import app_settings

REGISTER_ADDRESS_KEY = "site.register_address"
MAX_ADDRESS = 200

# A scheme, a host name or address, an optional port and an optional plain path: no user name,
# query, fragment or anything a template could be tricked with.
_ADDRESS_RE = re.compile(r"^(https?)://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")


def register_address(db: Session) -> str:
    """The stored register address without a trailing slash, or "" when none is set (or it is malformed)."""
    value = app_settings.get(db, REGISTER_ADDRESS_KEY, "")
    if not isinstance(value, str) or len(value) > MAX_ADDRESS or not _ADDRESS_RE.fullmatch(value):
        return ""
    return value


def address_problem(value: str, https_only: bool) -> str | None:
    """Why ``value`` cannot be the register address, or None. Blank is allowed (no address)."""
    if not value:
        return None
    match = _ADDRESS_RE.fullmatch(value) if len(value) <= MAX_ADDRESS else None
    if match is None:
        return ("The register's address must be a plain web address such as https://assets.example.org, "
                "without a user name, a query or anything after the path.")
    if https_only and match.group(1) != "https":
        return ("The register's address must start with https:// while the register sends secure cookies "
                "(SESSION_HTTPS_ONLY).")
    return None


def save_register_address(db: Session, value: str, https_only: bool, actor: str) -> list[str]:
    """Validate and store the register address. Returns problems; on none it has audited and flushed."""
    value = str(value or "").strip().rstrip("/")
    problem = address_problem(value, https_only)
    if problem:
        return [problem]
    app_settings.set(db, REGISTER_ADDRESS_KEY, value, actor, "Changed the register's address")
    return []
