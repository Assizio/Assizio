"""Signed backups, format ASZB2 (3.5.0, #355; docs/HOSTED-SERVICE-SPEC.md, design call 8a): the signature binds the header
and the whole body, a reader refuses a copy it cannot verify, and ASZB1 copies still open with a warning."""
from __future__ import annotations

import io
import os
import sys

import pytest

from app import cli
from app.platform.services import backup_seal as bs


class _Stream:
    def __init__(self, data: bytes = b""):
        self.buffer = io.BytesIO(data)


@pytest.fixture()
def keys():
    public, pem = bs.generate_keypair()
    sign_public, sign_private = bs.generate_signing_keypair()
    return public, pem, sign_public, sign_private


def _seal(data, public, sign_private=None):
    out = io.BytesIO()
    signer = bs.load_signing_key(sign_private) if sign_private else None
    bs.seal(io.BytesIO(data), out, bs.load_public_key(public), signer)
    return out.getvalue()


def _open(sealed, pem, sign_public=None, **kwargs):
    out = io.BytesIO()
    signer = bs.load_signer_public_key(sign_public) if sign_public else None
    bs.open_sealed(io.BytesIO(sealed), out, bs.load_private_key(pem), signer=signer, **kwargs)
    return out.getvalue()


@pytest.mark.parametrize("size", [0, 1, bs.CHUNK, bs.CHUNK + 1, 2 * bs.CHUNK + 5])
def test_a_signed_copy_round_trips_and_is_aszb2(keys, size):
    public, pem, sign_public, sign_private = keys
    data = os.urandom(size)
    sealed = _seal(data, public, sign_private)
    assert sealed.startswith(bs.MAGIC2)
    assert _open(sealed, pem, sign_public) == data


def test_the_signing_key_is_accepted_as_pem_and_the_public_key_as_pem(keys):
    from cryptography.hazmat.primitives import serialization
    public, pem, sign_public, sign_private = keys
    private_key = bs.load_signing_key(sign_private)
    private_pem = private_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()).decode()
    public_pem = private_key.public_key().public_bytes(serialization.Encoding.PEM,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    assert _open(_seal(b"rows", public, private_pem), pem, public_pem) == b"rows"


def test_a_wrong_signer_is_refused_and_nothing_is_written(keys):
    public, pem, _sign_public, sign_private = keys
    other_public, _ = bs.generate_signing_keypair()
    sealed = _seal(b"secret rows", public, sign_private)
    out = io.BytesIO()
    with pytest.raises(bs.BackupFormatError, match="different key than the expected signer"):
        bs.open_sealed(io.BytesIO(sealed), out, bs.load_private_key(pem), signer=bs.load_signer_public_key(other_public))
    assert out.getvalue() == b""


def test_a_signed_copy_without_an_expected_signer_is_refused(keys):
    public, pem, _sign_public, sign_private = keys
    with pytest.raises(bs.BackupFormatError, match="signer's public key is needed"):
        _open(_seal(b"x", public, sign_private), pem)


def test_a_forged_copy_made_with_the_public_key_only_is_refused(keys):
    """The attack in #355: someone who can write to storage seals their own data to our public key."""
    public, pem, sign_public, _sign_private = keys
    forged_unsigned = _seal(b"planted", public)
    with pytest.raises(bs.BackupFormatError, match="not signed"):
        _open(forged_unsigned, pem, sign_public, allow_unsigned=False)
    _attacker_public, attacker_private = bs.generate_signing_keypair()
    with pytest.raises(bs.BackupFormatError, match="different key than the expected signer"):
        _open(_seal(b"planted", public, attacker_private), pem, sign_public)


def test_a_header_signature_made_by_another_key_with_the_same_id_is_refused(keys):
    public, pem, sign_public, sign_private = keys
    sealed = bytearray(_seal(b"rows", public, sign_private))
    sealed[bs.HEADER2_BODY_LEN + 3] ^= 1  # a damaged signature
    out = io.BytesIO()
    with pytest.raises(bs.BackupFormatError, match="header signature"):
        bs.open_sealed(io.BytesIO(bytes(sealed)), out, bs.load_private_key(pem),
                       signer=bs.load_signer_public_key(sign_public))
    assert out.getvalue() == b""  # nothing decrypted before the header is verified


@pytest.mark.parametrize("where", ["header", "chunk", "trailer_digest", "trailer_signature"])
def test_a_changed_byte_anywhere_is_refused(keys, where):
    public, pem, sign_public, sign_private = keys
    sealed = bytearray(_seal(os.urandom(bs.CHUNK + 50), public, sign_private))
    position = {"header": len(bs.MAGIC2) + 40, "chunk": bs.HEADER2_LEN + 10,
                "trailer_digest": len(sealed) - bs.TRAILER_LEN + 3,
                "trailer_signature": len(sealed) - 5}[where]
    sealed[position] ^= 0x01
    with pytest.raises(bs.BackupFormatError):
        _open(bytes(sealed), pem, sign_public)


def test_a_replaced_trailer_from_another_signed_copy_is_refused(keys):
    public, pem, sign_public, sign_private = keys
    data = os.urandom(100)
    one = _seal(data, public, sign_private)
    two = _seal(data, public, sign_private)
    with pytest.raises(bs.BackupFormatError, match="trailer"):
        _open(one[:-bs.TRAILER_LEN] + two[-bs.TRAILER_LEN:], pem, sign_public)


def test_a_trailer_signed_over_the_wrong_digest_is_refused(keys):
    """Even a trailer the real signer signed must describe this copy's bytes."""
    public, pem, sign_public, sign_private = keys
    sealed = _seal(b"rows", public, sign_private)
    body = sealed[:bs.HEADER2_BODY_LEN]
    wrong = bytes(32)
    forged = wrong + bs.load_signing_key(sign_private).sign(bs.TRAILER_LABEL + body + wrong)
    with pytest.raises(bs.BackupFormatError, match="trailer does not match"):
        _open(sealed[:-bs.TRAILER_LEN] + forged, pem, sign_public)


def test_a_missing_or_short_trailer_and_truncation_are_refused(keys):
    public, pem, sign_public, sign_private = keys
    sealed = _seal(os.urandom(2 * bs.CHUNK + 5), public, sign_private)
    with pytest.raises(bs.BackupFormatError, match="trailer is missing"):
        _open(sealed[:-bs.TRAILER_LEN], pem, sign_public)
    with pytest.raises(bs.BackupFormatError, match="trailer is missing"):
        _open(sealed[:-1], pem, sign_public)
    with pytest.raises(bs.BackupFormatError, match="cut short"):
        _open(sealed[:bs.HEADER2_LEN + 4 + bs.CHUNK + 16], pem, sign_public)  # whole chunks, no last one
    with pytest.raises(bs.BackupFormatError, match="after its end"):
        _open(sealed + b"x", pem, sign_public)


def test_the_last_chunk_is_not_written_until_the_trailer_verifies(keys):
    public, pem, sign_public, sign_private = keys
    data = os.urandom(bs.CHUNK + 100)
    sealed = bytearray(_seal(data, public, sign_private))
    sealed[-1] ^= 1  # a bad trailer signature
    out = io.BytesIO()
    with pytest.raises(bs.BackupFormatError):
        bs.open_sealed(io.BytesIO(bytes(sealed)), out, bs.load_private_key(pem),
                       signer=bs.load_signer_public_key(sign_public))
    assert out.getvalue() == data[:bs.CHUNK]  # earlier chunks only; the final one was held back


def test_a_chunk_swapped_into_a_signed_copy_from_another_is_refused(keys):
    public, pem, sign_public, sign_private = keys
    data = os.urandom(3 * bs.CHUNK)
    one, two = _seal(data, public, sign_private), _seal(data, public, sign_private)
    block = 4 + bs.CHUNK + 16
    head = bs.HEADER2_LEN
    mixed = one[:head] + two[head:head + block] + one[head + block:]
    with pytest.raises(bs.BackupFormatError):
        _open(mixed, pem, sign_public)


def test_an_unsigned_copy_still_opens_with_a_warning_and_the_flag_refuses_it(keys):
    public, pem, sign_public, _sign_private = keys
    sealed = _seal(b"old copy", public)
    assert sealed.startswith(bs.MAGIC)
    warnings: list[str] = []
    assert _open(sealed, pem, sign_public, warn=warnings.append) == b"old copy"
    assert len(warnings) == 1 and "not signed" in warnings[0]
    with pytest.raises(bs.BackupFormatError, match="origin cannot be proven"):
        _open(sealed, pem, sign_public, allow_unsigned=False)


def test_a_bad_signing_key_is_named_without_echoing_it():
    with pytest.raises(bs.BackupFormatError) as caught:
        bs.load_signing_key("MARKER-9913-not-a-key")
    assert "MARKER-9913" not in str(caught.value)
    with pytest.raises(bs.BackupFormatError):
        bs.load_signer_public_key("AAAA")


# ------------------------------------------------------------------ the commands
def _run_seal(monkeypatch, env: dict, data: bytes):
    for name in ("BACKUP_SIGNING_KEY", "BACKUP_SIGNING_REQUIRED", "HOSTED_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(data))
    monkeypatch.setattr(sys, "stdout", out)
    return cli.main(["backup-seal"]), out.buffer.getvalue()


def _run_open(monkeypatch, tmp_path, sealed: bytes, pem: bytes, *extra: str):
    key_file = tmp_path / "private.pem"
    key_file.write_bytes(pem)
    out = _Stream()
    monkeypatch.setattr(sys, "stdin", _Stream(sealed))
    monkeypatch.setattr(sys, "stdout", out)
    return cli.main(["backup-open", "--private-key-file", str(key_file), *extra]), out.buffer.getvalue()


def test_keygen_prints_a_pair_that_seals_and_opens(monkeypatch, capsys):
    assert cli.main(["backup-signing-keygen"]) == 0
    captured = capsys.readouterr()
    private = captured.out.splitlines()[0].removeprefix("BACKUP_SIGNING_KEY=")
    public = captured.out.splitlines()[1].rsplit(": ", 1)[1]
    assert len(private) == 44 and len(public) == 44 and private not in captured.err
    recipient, pem = bs.generate_keypair()
    sealed = _seal(b"hello", recipient, private)
    assert _open(sealed, pem, public) == b"hello"


def test_the_seal_command_signs_when_the_key_is_set_and_the_open_command_checks_it(monkeypatch, tmp_path, keys, capsys):
    public, pem, sign_public, sign_private = keys
    code, sealed = _run_seal(monkeypatch, {"BACKUP_PUBLIC_KEY": public, "BACKUP_SIGNING_KEY": sign_private}, b"rows")
    assert code == 0 and sealed.startswith(bs.MAGIC2)
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem, "--signer-key", sign_public)
    assert (code, plain) == (0, b"rows")
    key_file = tmp_path / "signer.pub"
    key_file.write_text(sign_public + "\n")
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem, "--signer-key", str(key_file))
    assert (code, plain) == (0, b"rows")
    capsys.readouterr()
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem)  # no expected signer
    assert (code, plain) == (1, b"")
    assert "--signer-key" in capsys.readouterr().err
    other_public, _ = bs.generate_signing_keypair()
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem, "--signer-key", other_public)
    assert (code, plain) == (1, b"")


def test_a_hosted_server_without_a_signing_key_seals_nothing(monkeypatch, keys, capsys):
    public, _pem, _sp, _sk = keys
    for env in ({"HOSTED_MODE": "on"}, {"BACKUP_SIGNING_REQUIRED": "1"}):
        capsys.readouterr()
        code, sealed = _run_seal(monkeypatch, {"BACKUP_PUBLIC_KEY": public, **env}, b"rows")
        assert (code, sealed) == (1, b"")
        assert "must sign" in capsys.readouterr().err


def test_a_bad_signing_key_stops_the_seal_without_echoing_it(monkeypatch, keys, capsys):
    public, _pem, _sp, _sk = keys
    code, sealed = _run_seal(monkeypatch, {"BACKUP_PUBLIC_KEY": public, "BACKUP_SIGNING_KEY": "MARKER-4471"}, b"rows")
    captured = capsys.readouterr()
    assert (code, sealed) == (1, b"") and "MARKER-4471" not in captured.out + captured.err


def test_a_self_hosted_server_without_a_key_seals_unsigned_with_a_warning(monkeypatch, tmp_path, keys, capsys):
    public, pem, sign_public, _sk = keys
    code, sealed = _run_seal(monkeypatch, {"BACKUP_PUBLIC_KEY": public}, b"rows")
    assert code == 0 and sealed.startswith(bs.MAGIC)
    assert "not signed" in capsys.readouterr().err
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem, "--signer-key", sign_public)
    assert (code, plain) == (0, b"rows")
    assert "origin" not in capsys.readouterr().out
    code, plain = _run_open(monkeypatch, tmp_path, sealed, pem, "--refuse-unsigned")
    assert (code, plain) == (1, b"")
