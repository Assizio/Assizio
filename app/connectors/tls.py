"""Trusting an organisation's own certificate authority for one connector (2.4.0).

On-premises servers such as vCenter usually carry a certificate from the organisation's
own CA or from vCenter's built-in one (VMCA), which no public trust store holds. An admin
pastes that CA certificate into the connector's settings; the connector then trusts that CA,
and only that CA, for its own connection. Nothing here turns verification off.

Rules (FINAL):
- Only CA certificates are accepted (basicConstraints CA:TRUE), at most MAX_CA_CERTS, at most
  MAX_CA_PEM characters, currently valid. A server's own certificate is refused: pinning a leaf
  breaks at its next renewal, and the CA stays valid across renewals.
- Text that carries a private key is refused outright, so a key pasted by mistake is never stored.
- What is stored and used is the certificates re-encoded from their parsed form, never the
  pasted text, so nothing else can ride along in the setting.
- The context is ``ssl.create_default_context(cadata=...)``: host name checking and Python's
  strict X.509 checks stay on, and the system's public CAs are not added.

Pinned server certificate (2.5.0, Configuration Manager only, ``allow_pinned=True``):
- From version 2010 Configuration Manager's administration service binds a self-signed certificate
  the site makes for itself, so there is no CA to paste. A connector that opts in accepts exactly
  one certificate that is self-signed (issuer equals subject and its signature verifies with its
  own key) and is not a CA. It becomes the only trust anchor of that connection: host name checking
  stays on, and a certificate that is not a CA cannot issue others under the strict checks, so the
  connection trusts that one certificate and nothing else (tests/test_configmgr_foundation.py
  proves a certificate signed with the pinned certificate's key is refused). When the site renews
  its certificate the connection fails with OpenSSL's reason until an admin pastes the new one.
- vCenter does not opt in: a server certificate pasted there is still refused.
"""
from __future__ import annotations

import ssl
from datetime import datetime, timezone

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import Encoding

MAX_CA_PEM = 32_000
MAX_CA_CERTS = 10


def _certificates(pem: str) -> list[x509.Certificate]:
    return x509.load_pem_x509_certificates(pem.encode("ascii"))


def _is_ca(cert: x509.Certificate) -> bool:
    try:
        return bool(cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
    except x509.ExtensionNotFound:
        return False


def _is_self_signed(cert: x509.Certificate) -> bool:
    """Issuer equals subject and the signature verifies with the certificate's own public key.

    cryptography's verify_directly_issued_by checks the signature with whatever padding the
    certificate names, so RSA-PSS certificates are recognised too (2.12.0 review fix: the old
    check assumed PKCS#1 v1.5 and refused them).
    """
    if cert.issuer != cert.subject:
        return False
    try:
        cert.verify_directly_issued_by(cert)
    except (InvalidSignature, ValueError, TypeError):
        return False
    return True


def is_pinned_server_certificate(pem: str) -> bool:
    """True when the text is exactly one self-signed certificate that is not a CA (2.5.0)."""
    text = (pem or "").strip()
    if not text or "PRIVATE KEY" in text or not text.isascii():
        return False
    try:
        certs = _certificates(text)
    except ValueError:
        return False
    return len(certs) == 1 and not _is_ca(certs[0]) and _is_self_signed(certs[0])


def ca_problems(pem: str, now: datetime | None = None, allow_pinned: bool = False) -> list[str]:
    """What is wrong with pasted CA certificate text (empty when it can be used). Blank is fine.

    With ``allow_pinned`` one self-signed server certificate is also accepted (see the docstring).
    """
    text = (pem or "").strip()
    if not text:
        return []
    if "PRIVATE KEY" in text:
        return ["The CA certificate box contains a private key. Paste only the CA certificate, and treat that key as exposed."]
    if len(text) > MAX_CA_PEM:
        return [f"The CA certificate text is longer than {MAX_CA_PEM} characters."]
    if not text.isascii():
        return ["The CA certificate must be PEM text (it starts with -----BEGIN CERTIFICATE-----)."]
    try:
        certs = _certificates(text)
    except ValueError:
        return ["The CA certificate could not be read. Paste PEM text that starts with -----BEGIN CERTIFICATE-----."]
    if len(certs) > MAX_CA_CERTS:
        return [f"Paste at most {MAX_CA_CERTS} CA certificates."]
    now = now or datetime.now(timezone.utc)
    problems: list[str] = []
    pinned = allow_pinned and len(certs) == 1 and not _is_ca(certs[0]) and _is_self_signed(certs[0])
    for cert in certs:
        name = cert.subject.rfc4514_string()[:120] or "(no subject)"
        if not pinned and not _is_ca(cert):
            if allow_pinned:
                problems.append(f"{name} is neither a CA certificate nor a self-signed server certificate. Paste the "
                                "server's own self-signed certificate on its own, or the certificate of the authority "
                                "that issued the server's certificate.")
            else:
                problems.append(f"{name} is not a CA certificate. Paste the certificate of the authority that issued "
                                "the server's certificate, not the server's own.")
        if cert.not_valid_after_utc < now:
            problems.append(f"{name} expired on {cert.not_valid_after_utc:%d %b %Y}.")
        elif cert.not_valid_before_utc > now:
            problems.append(f"{name} is not valid until {cert.not_valid_before_utc:%d %b %Y}.")
    if not problems:
        try:
            ssl.create_default_context(cadata=normalise_ca_pem(text))
        except ssl.SSLError:
            problems.append("The CA certificate could not be loaded for TLS.")
    return problems


def normalise_ca_pem(pem: str) -> str:
    """The certificates re-encoded as PEM (blank stays blank). Call only after ca_problems() is empty."""
    text = (pem or "").strip()
    if not text:
        return ""
    return "".join(cert.public_bytes(Encoding.PEM).decode("ascii") for cert in _certificates(text))


def ca_context(pem: str, allow_pinned: bool = False, now: datetime | None = None) -> ssl.SSLContext:
    """A verifying TLS context that trusts only the given certificates. ValueError if they are unusable.

    At connection time an expired or not-yet-valid CA is left out while another stored one is valid
    (2.12.0 review fix), so pasting the old and the new CA together survives the old one expiring.
    Saving still refuses expired certificates (ca_problems), and with none valid nothing connects.
    """
    text = (pem or "").strip()
    if text and "PRIVATE KEY" not in text and text.isascii() and len(text) <= MAX_CA_PEM:
        try:
            certs = _certificates(text)
        except ValueError:
            certs = []
        moment = now or datetime.now(timezone.utc)
        current = [c for c in certs if c.not_valid_before_utc <= moment <= c.not_valid_after_utc]
        if certs and current and len(current) < len(certs) and all(_is_ca(c) for c in certs):
            text = "".join(c.public_bytes(Encoding.PEM).decode("ascii") for c in current)
    problems = ca_problems(text, now=now, allow_pinned=allow_pinned)
    if problems or not text:
        raise ValueError(problems[0] if problems else "No CA certificate given.")
    return ssl.create_default_context(cadata=normalise_ca_pem(text))


def describe(pem: str) -> list[str]:
    """One line per stored certificate (subject and expiry), for the settings page."""
    text = (pem or "").strip()
    if not text:
        return []
    try:
        certs = _certificates(text)
    except ValueError:
        return []
    pinned = is_pinned_server_certificate(text)
    return [f"{c.subject.rfc4514_string()[:120]}, valid until {c.not_valid_after_utc:%d %b %Y}"
            + (" (the server's own certificate)" if pinned else "") for c in certs]
