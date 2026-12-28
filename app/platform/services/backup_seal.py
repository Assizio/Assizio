"""Backup encryption to our public key (2.51.0, #88; docs/HOSTED-SERVICE-SPEC.md, design calls 8 to 11).

The server encrypts each backup before it leaves the server, to a public key whose private half we hold offline, so
the server cannot read its own backups. Format ``ASZB1``:

- header: the magic ``ASZB1\\n``, an ephemeral X25519 public key (32 bytes), a random salt (16 bytes) and the first 8
  bytes of the SHA-256 of the recipient's public key (to say which key a copy needs);
- key: X25519 between the ephemeral private key and the recipient's public key, then HKDF-SHA256 (salt above, info
  ``assizio backup v1`` plus the key id) to a 256-bit AES-GCM key used for this one copy only;
- body: chunks of at most 1 MiB, each a 4-byte length then AES-GCM ciphertext; the nonce is the chunk's number, and the
  associated data is the whole header plus a byte saying whether the chunk is the last. Reading stops with an error
  on any changed byte, a reordered, missing or extra chunk, a copy cut short (no last chunk) or bytes after the end.

Format ``ASZB2`` (3.5.0, #355) adds who sealed it. Encryption to our public key proves nothing about the sender (anyone
holding the public key can seal a valid ``ASZB1`` copy), so each server also holds its own Ed25519 signing key
(``BACKUP_SIGNING_KEY``) and signs what it seals:

- header: the ``ASZB1`` fields with the magic ``ASZB2\\n`` and the signer's key id (first 8 bytes of the SHA-256 of its
  public key) added, then a 64-byte Ed25519 signature over the header (domain label ``assizio backup header v2``);
- body: the same chunks; the associated data is the signed header plus the last-chunk byte;
- trailer after the last chunk: a SHA-256 over the whole copy so far (header, signature and every chunk as written) and
  a signature over that digest and the header (domain label ``assizio backup trailer v2``).

What a reader guarantees (``open_sealed`` with ``signer``): the header signature is checked, against the signer key the
caller expects, before anything is decrypted, so a copy that is unsigned, signed by another key or whose header was
changed writes nothing. Every chunk is authenticated under a key only the sealer of that header could derive. The last
chunk is held back until the trailer has been read and its signature and digest verified; the copy is reported as good
only after that. Chunks before the last are written as they are read (constant memory), so a copy cut short or damaged
in the middle can have released earlier, genuine chunks of a real signed copy before the error; the caller must treat
any error as a failed restore and discard its output (the restore scripts do). ``ASZB1`` copies still open, with a
warning that their origin cannot be proven, unless the caller refuses them.

``python -m app.cli backup-seal`` encrypts standard input to standard output with ``BACKUP_PUBLIC_KEY``, signing with
``BACKUP_SIGNING_KEY``. ``python -m app.cli backup-open --private-key-file`` reverses it; it runs only where we restore,
never on a server. ``backup-signing-keygen`` makes a signing key pair.
"""
from __future__ import annotations

import base64
import hashlib
import os
import struct
from dataclasses import dataclass
from typing import BinaryIO, Callable

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"ASZB1\n"
CHUNK = 1024 * 1024
INFO = b"assizio backup v1"
HEADER_LEN = len(MAGIC) + 32 + 16 + 8
MAX_CIPHERTEXT = CHUNK + 16
MAGIC2 = b"ASZB2\n"
INFO2 = b"assizio backup v2"
HEADER2_BODY_LEN = len(MAGIC2) + 32 + 16 + 8 + 8  # without the signature
SIG_LEN = 64
HEADER2_LEN = HEADER2_BODY_LEN + SIG_LEN
TRAILER_LEN = 32 + SIG_LEN
HEADER_LABEL = b"assizio backup header v2\x00"
TRAILER_LABEL = b"assizio backup trailer v2\x00"


class BackupFormatError(Exception):
    """A copy that cannot be read: wrong key, damaged, cut short or not a backup. The message holds no key."""


def load_public_key(text: str) -> X25519PublicKey:
    """A recipient public key from its base64 raw form (44 characters) or a PEM block."""
    text = (text or "").strip()
    try:
        if text.startswith("-----BEGIN"):
            key = serialization.load_pem_public_key(text.encode())
            if not isinstance(key, X25519PublicKey):
                raise ValueError
            return key
        raw = base64.b64decode(text, validate=True)
        if len(raw) != 32:
            raise ValueError
        return X25519PublicKey.from_public_bytes(raw)
    except (ValueError, TypeError):
        raise BackupFormatError("BACKUP_PUBLIC_KEY is not an X25519 public key.") from None


def load_private_key(pem: bytes) -> X25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        raise BackupFormatError("The private key file is not an unencrypted PEM private key.") from None
    if not isinstance(key, X25519PrivateKey):
        raise BackupFormatError("The private key file is not an X25519 key.")
    return key


def _raw32(text: str, what: str) -> bytes:
    raw = base64.b64decode((text or "").strip(), validate=True)
    if len(raw) != 32:
        raise ValueError(what)
    return raw


def load_signing_key(text: str) -> Ed25519PrivateKey:
    """A signer's private key from its base64 raw seed (44 characters) or an unencrypted PEM block."""
    text = (text or "").strip()
    try:
        if text.startswith("-----BEGIN"):
            key = serialization.load_pem_private_key(text.encode(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError
            return key
        return Ed25519PrivateKey.from_private_bytes(_raw32(text, "seed"))
    except (ValueError, TypeError):
        raise BackupFormatError("BACKUP_SIGNING_KEY is not an Ed25519 private key.") from None


def load_signer_public_key(text: str) -> Ed25519PublicKey:
    """A signer's public key from its base64 raw form (44 characters) or a PEM block."""
    text = (text or "").strip()
    try:
        if text.startswith("-----BEGIN"):
            key = serialization.load_pem_public_key(text.encode())
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError
            return key
        return Ed25519PublicKey.from_public_bytes(_raw32(text, "key"))
    except (ValueError, TypeError):
        raise BackupFormatError("The signer key is not an Ed25519 public key.") from None


def signer_id(public: Ed25519PublicKey) -> bytes:
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).digest()[:8]


def key_id(public: X25519PublicKey) -> bytes:
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).digest()[:8]


def _derive(shared: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(shared)


def _nonce(n: int) -> bytes:
    return b"\x00\x00\x00\x00" + struct.pack(">Q", n)


@dataclass
class Sealed:
    plain_bytes: int
    sealed_bytes: int
    sha256: str  # of the sealed copy, so the upload can be checked


def seal(source: BinaryIO, target: BinaryIO, public: X25519PublicKey,
         signer: Ed25519PrivateKey | None = None) -> Sealed:
    """Encrypt everything ``source`` holds to ``public`` and write the copy to ``target``.

    With ``signer`` the copy is ``ASZB2`` and signed; without it, ``ASZB1`` (nobody can tell who made it)."""
    ephemeral = X25519PrivateKey.generate()
    salt = os.urandom(16)
    kid = key_id(public)
    eph_raw = ephemeral.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if signer is None:
        body = MAGIC + eph_raw + salt + kid
        header = body
        info = INFO + kid
    else:
        body = MAGIC2 + eph_raw + salt + kid + signer_id(signer.public_key())
        header = body + signer.sign(HEADER_LABEL + body)
        info = INFO2 + kid
    aead = AESGCM(_derive(ephemeral.exchange(public), salt, info))
    digest = hashlib.sha256(header)
    target.write(header)
    plain = written = 0
    written += len(header)
    n = 0
    current = source.read(CHUNK)
    while True:
        following = source.read(CHUNK) if current else b""
        last = not following
        ciphertext = aead.encrypt(_nonce(n), current, body + (b"\x01" if last else b"\x00"))
        block = struct.pack(">I", len(ciphertext)) + ciphertext
        target.write(block)
        digest.update(block)
        plain += len(current)
        written += len(block)
        n += 1
        if last:
            break
        current = following
    if signer is not None:
        total = digest.digest()
        trailer = total + signer.sign(TRAILER_LABEL + body + total)
        target.write(trailer)
        digest.update(trailer)
        written += len(trailer)
    return Sealed(plain, written, digest.hexdigest())


def _verify(public: Ed25519PublicKey, signature: bytes, message: bytes, what: str) -> None:
    try:
        public.verify(signature, message)
    except InvalidSignature:
        raise BackupFormatError(f"The copy's {what} signature does not match the expected signer.") from None


def open_sealed(source: BinaryIO, target: BinaryIO, private: X25519PrivateKey, *,
                signer: Ed25519PublicKey | None = None, allow_unsigned: bool = True,
                warn: Callable[[str], None] | None = None) -> int:
    """Decrypt a copy made by ``seal`` to ``target``; returns the plain size. Raises BackupFormatError.

    ``signer`` is the public key of the server that should have sealed the copy. An ``ASZB2`` copy needs it and is
    refused without it (a signature nobody checks proves nothing). An ``ASZB1`` copy carries no signature: it opens
    only when ``allow_unsigned`` is true, and ``warn`` is then told that its origin cannot be proven."""
    magic = source.read(len(MAGIC))
    if magic == MAGIC2:
        signed = True
    elif magic == MAGIC:
        signed = False
    else:
        raise BackupFormatError("This is not an encrypted backup (wrong header).")
    head_len = HEADER2_LEN if signed else HEADER_LEN
    rest = source.read(head_len - len(MAGIC))
    header = magic + rest
    if len(header) != head_len:
        raise BackupFormatError("This is not an encrypted backup (wrong header).")
    if signed:
        if signer is None:
            raise BackupFormatError("This copy is signed; the signer's public key is needed to open it (--signer-key).")
        body, signature = header[:HEADER2_BODY_LEN], header[HEADER2_BODY_LEN:]
        if body[len(MAGIC) + 56:] != signer_id(signer):
            raise BackupFormatError("This copy was signed by a different key than the expected signer.")
        _verify(signer, signature, HEADER_LABEL + body, "header")
        info_prefix = INFO2
    else:
        if not allow_unsigned:
            raise BackupFormatError("This copy is not signed (format ASZB1), so its origin cannot be proven; refused.")
        body = header
        info_prefix = INFO
    eph_raw = body[len(MAGIC):len(MAGIC) + 32]
    salt = body[len(MAGIC) + 32:len(MAGIC) + 48]
    kid = body[len(MAGIC) + 48:len(MAGIC) + 56]
    if kid != key_id(private.public_key()):
        raise BackupFormatError("This copy was encrypted to a different key.")
    if not signed and warn is not None:
        warn("WARNING: this copy is not signed (format ASZB1). It is intact, but nothing proves which server made it.")
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(eph_raw))
    except ValueError as exc:  # a low-order point: the header is not one this key sealed (#405)
        raise BackupFormatError("The copy is damaged (the key exchange failed).") from exc
    aead = AESGCM(_derive(shared, salt, info_prefix + kid))
    digest = hashlib.sha256(header)
    n = plain = 0
    while True:
        size_bytes = source.read(4)
        if len(size_bytes) != 4:
            raise BackupFormatError("The copy is cut short.")
        (size,) = struct.unpack(">I", size_bytes)
        if size < 16 or size > MAX_CIPHERTEXT:
            raise BackupFormatError("The copy is damaged (impossible chunk size).")
        ciphertext = source.read(size)
        if len(ciphertext) != size:
            raise BackupFormatError("The copy is cut short.")
        digest.update(size_bytes + ciphertext)
        chunk = None
        for flag in (b"\x00", b"\x01"):
            try:
                chunk = aead.decrypt(_nonce(n), ciphertext, body + flag)
                last = flag == b"\x01"
                break
            except InvalidTag:
                continue
        if chunk is None:
            raise BackupFormatError("The copy is damaged or was changed.")
        n += 1
        plain += len(chunk)
        if not last:
            target.write(chunk)
            continue
        if signed:
            assert signer is not None
            trailer = source.read(TRAILER_LEN)
            if len(trailer) != TRAILER_LEN:
                raise BackupFormatError("The copy is cut short (its signed trailer is missing).")
            total, trailer_sig = trailer[:32], trailer[32:]
            if total != digest.digest():
                raise BackupFormatError("The copy is damaged or was changed (its trailer does not match).")
            _verify(signer, trailer_sig, TRAILER_LABEL + body + total, "trailer")  # only now may the last chunk go out
        if source.read(1):
            raise BackupFormatError("The copy has bytes after its end.")
        target.write(chunk)
        return plain


def generate_keypair() -> tuple[str, bytes]:
    """(public key in base64, private key PEM) for tests and for making our real key offline (docs/DEPLOY.md)."""
    private = X25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes(serialization.Encoding.Raw,
                                                                serialization.PublicFormat.Raw)).decode()
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return public, pem


def generate_signing_keypair() -> tuple[str, str]:
    """(public key, private key), both base64 raw (44 characters), for ``backup-signing-keygen`` and tests."""
    private = Ed25519PrivateKey.generate()
    seed = base64.b64encode(private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                  serialization.NoEncryption())).decode()
    public = base64.b64encode(private.public_key().public_bytes(serialization.Encoding.Raw,
                                                                serialization.PublicFormat.Raw)).decode()
    return public, seed
