"""Time-based one-time passwords for authenticator apps (2.18.0, FINAL).

RFC 6238 (TOTP) over RFC 4226 (HOTP): HMAC-SHA-1, 6 digits, a 30-second step from the Unix epoch, and a
160-bit secret (RFC 4226 recommends 160 bits). Google's Key Uri Format says Google Authenticator ignores the
algorithm parameter, so SHA-1 is the choice every app supports. verify() accepts the current step and one
step back (OWASP: "at most one previous step for network delay") and only a step later than the last one
accepted, so a code works once (RFC 6238: the verifier MUST NOT accept the second attempt of the OTP).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from urllib.parse import quote, urlencode

from app.product import DEFAULT_PRODUCT_NAME

SECRET_BYTES = 20  # 160 bits
STEP_SECONDS = 30
DIGITS = 6
WINDOW_BACK = 1    # steps before the current one that still count


def new_secret() -> bytes:
    return secrets.token_bytes(SECRET_BYTES)


def to_base32(secret: bytes) -> str:
    """The secret as an authenticator app takes it: Base32, upper case, no padding."""
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def from_base32(text: str) -> bytes:
    """The secret back from to_base32() text. Raises ValueError for anything else."""
    cleaned = (text or "").strip().upper()
    if not cleaned or len(cleaned) > 64 or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567" for c in cleaned):
        raise ValueError("not a Base32 secret")
    return base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))


def step_at(now: float) -> int:
    return int(now // STEP_SECONDS)


def code_at(secret: bytes, step: int) -> str:
    """The code for one time step (RFC 4226 section 5.3 dynamic truncation, DIGITS digits)."""
    digest = hmac.new(secret, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** DIGITS)).zfill(DIGITS)


def looks_like_code(code: str) -> bool:
    code = (code or "").replace(" ", "")
    return len(code) == DIGITS and code.isascii() and code.isdigit()


def verify(secret: bytes, code: str, now: float, last_step: int | None) -> int | None:
    """The step the code belongs to when it is right and newer than ``last_step``, else None."""
    code = (code or "").replace(" ", "")
    if not looks_like_code(code):
        return None
    current = step_at(now)
    for step in range(current, current - WINDOW_BACK - 1, -1):
        if last_step is not None and step <= last_step:
            continue
        if hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def provisioning_uri(issuer: str, account: str, secret: bytes) -> str:
    """``otpauth://totp/Issuer:account?secret=...&issuer=Issuer`` (the label prefix and the issuer parameter
    together, as the Key Uri Format recommends); SHA-1, 6 digits and 30 seconds are the defaults it states."""
    issuer = " ".join(str(issuer or "").replace(":", " ").split()) or DEFAULT_PRODUCT_NAME
    account = " ".join(str(account or "").split())
    label = quote(issuer, safe="") + ":" + quote(account, safe="@")
    return f"otpauth://totp/{label}?" + urlencode({"secret": to_base32(secret), "issuer": issuer}, quote_via=quote)


def qr_data_uri(uri: str) -> str:
    """The provisioning URI as an SVG QR code in a ``data:`` URI (the page's CSP allows ``img-src data:``).

    Black on a white square with segno's quiet zone, so it scans on the dark theme too (a transparent
    background put black modules on a dark card)."""
    import segno

    return segno.make(uri, error="m").svg_data_uri(scale=4, dark="#000", light="#fff")


def grouped(secret_b32: str) -> str:
    """The Base32 secret in groups of four, for typing in by hand."""
    return " ".join(secret_b32[i:i + 4] for i in range(0, len(secret_b32), 4))
