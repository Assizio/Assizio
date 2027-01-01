"""Recognise pasted credentials in otherwise public labels and metadata."""
from __future__ import annotations

import re

CREDENTIAL_ASSIGNMENT = re.compile(
    r"\b(?:password|(?:client[_ -]?)?secret|(?:(?:access|refresh|api|session|id)[_ -]?)?token|"
    r"""(?:api|private|access|secret)[_ -]?key)["']?\s*[:=]""",
    re.IGNORECASE,
)

_FORBIDDEN_VALUE_RE = re.compile(
    r"(-----BEGIN [A-Z0-9 _-]+-----|"
    r"(?<![A-Za-z0-9-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*|"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}|"
    r"[A-Za-z0-9_~.-]{3}[78]Q~[A-Za-z0-9_~.-]{20,}|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github[_]pat_[A-Za-z0-9_]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}|sk-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"glpat-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{35})\b|"
    r"https?://[^/\s:@]+:[^/\s@]+@|"
    r"[?&#](?:client_secret|access_token|refresh_token|id_token|api_key|apikey|sig|password|secret)=)",
    re.I,
)


def looks_secret_value(value: str) -> bool:
    return bool(_FORBIDDEN_VALUE_RE.search(value))
