"""External support and feedback links (Wave 10, Item 3).

Assizio does not embed a vendor helpdesk. Instead, Help and guidance points people to:
- Public issue reporting (GitHub Issues bug form)
- Public feature requests (GitHub Issues feature/idea form)
- Private support (optional, configured via ``SUPPORT_URL`` and/or ``SUPPORT_EMAIL``)

All external URLs are strictly validated to ``https://`` (never ``javascript:`` or arbitrary
schemes), and email addresses reject whitespace and control characters.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

REPORT_PROBLEM_URL = "https://github.com/Assizio/Assizio/issues/new?template=bug.yml"
FEATURE_REQUEST_URL = "https://github.com/Assizio/Assizio/issues/new?template=idea.yml"

_EMAIL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._+-]*[A-Za-z0-9])?@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BAD_URL_CHARS_RE = re.compile(r"[\s<>\"'\\]")


def clean_support_url(raw: str | None) -> str:
    """Return a validated ``https://`` support URL, or ``""`` when unset or unsafe."""
    value = (raw or "").strip()
    if not value or len(value) > 500 or _CONTROL_RE.search(value) or _BAD_URL_CHARS_RE.search(value):
        return ""
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        return ""
    if port is not None and not (1 <= port <= 65535):
        return ""
    return value


def clean_support_email(raw: str | None) -> str:
    """Return a validated plain support email address, or ``""`` when unset or invalid."""
    value = (raw or "").strip()
    if not value or len(value) > 254 or _CONTROL_RE.search(value) or ".." in value:
        return ""
    return value if _EMAIL_RE.match(value) else ""


def external_links(settings: Any = None) -> dict[str, str]:
    """External support and feedback links safe to render in templates."""
    support_url = clean_support_url(getattr(settings, "support_url", ""))
    support_email = clean_support_email(getattr(settings, "support_email", ""))
    return {
        "report_problem_url": REPORT_PROBLEM_URL,
        "feature_request_url": FEATURE_REQUEST_URL,
        "private_support_url": support_url,
        "private_support_email": support_email,
    }
