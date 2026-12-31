"""The encryption keyring (2.50.0; docs/HOSTING-READINESS-SPEC.md, design calls 13 to 15): app/platform/services/keyring.py.

Every stored secret is a Fernet token made with the current key and readable with any key in the ring. These tests
pin the ring format, the start-up check, the inventory of stored tokens, the all-or-nothing rotation and its CLI,
that nothing outside the keyring builds a Fernet, and that no log record carries a key or a secret.

Core's tests. Those that need ee/ are in ee/tests/test_keyring.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken

from app.models import AppSetting
from app.platform.services import keyring, sso
from tests.template_files import product_code  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]


ACTOR = "admin@example.test"


REFUSED_CHECK = ("ENCRYPTION_KEY cannot decrypt this register's stored check value: it is not the key this register's "
                 "secrets were stored with. Put the right key back (or the old one in ENCRYPTION_OLD_KEYS).")


def gen() -> str:
    return Fernet.generate_key().decode()


# ------------------------------------------------------------------ the ring format
def test_keys_of_keeps_order_and_drops_blanks_and_repeats():
    assert keyring.keys_of(" A ,, B,A, ,C ") == ["A", "B", "C"]
    assert keyring.keys_of("") == []
    assert keyring.keys_of(None) == []


def test_join_puts_the_current_key_first_and_nothing_without_one():
    assert keyring.join("NEW", "OLD1,OLD2") == "NEW,OLD1,OLD2"
    assert keyring.join("NEW", "OLD,NEW,,OLD2") == "NEW,OLD,OLD2"
    assert keyring.join("", "OLD") == ""
    assert keyring.join("  ", "OLD") == ""


def test_fernet_encrypts_with_the_first_key_and_reads_with_any_key_in_the_ring():
    first, second = gen(), gen()
    token = keyring.fernet(f"{first},{second}").encrypt(b"plain").decode()
    assert Fernet(first.encode()).decrypt(token.encode()) == b"plain"
    with pytest.raises(InvalidToken):
        Fernet(second.encode()).decrypt(token.encode())
    older = Fernet(second.encode()).encrypt(b"older").decode()
    assert keyring.fernet(f"{first},{second}").decrypt(older.encode()) == b"older"


def test_an_empty_or_malformed_ring_cannot_make_a_fernet():
    with pytest.raises(ValueError, match="^no encryption key$"):
        keyring.fernet("")
    with pytest.raises(ValueError):
        keyring.fernet("not-a-key")
    with pytest.raises(ValueError):
        keyring.fernet(f"{gen()},not-a-key")


def test_validate_names_each_malformed_key_by_position():
    good = gen()
    assert keyring.validate(f"{good},{gen()}") == []
    assert keyring.validate("") == ["ENCRYPTION_KEY is not set."]
    assert keyring.validate(f"bad-current,{good}") == ["ENCRYPTION_KEY is not a valid key (32 bytes, url-safe base64)."]
    assert keyring.validate(f"{good},bad-old,{gen()}") == [
        "key 1 in ENCRYPTION_OLD_KEYS is not a valid key (32 bytes, url-safe base64)."]


# ------------------------------------------------------------------ the start-up check
def test_check_writes_the_check_value_once_and_refuses_a_ring_that_cannot_read_it(app, settings):
    ring = settings.encryption_key
    with app.state.session_factory() as db:
        db.query(AppSetting).filter(AppSetting.key == keyring.CHECK_SETTING).delete()
        db.commit()
        assert keyring.check(db, ring) == []  # writes it on this first use
        db.commit()
    with app.state.session_factory() as db:
        first = db.get(AppSetting, keyring.CHECK_SETTING).value
        assert keyring.fernet(ring).decrypt(first.encode()) == keyring.CHECK_PLAINTEXT
        assert keyring.check(db, ring) == []  # passes on the next call
        db.commit()
        assert db.get(AppSetting, keyring.CHECK_SETTING).value == first
        assert keyring.check(db, gen()) == [REFUSED_CHECK]  # a ring without the key that wrote it


def test_check_with_write_off_never_writes(app, settings):
    with app.state.session_factory() as db:
        db.query(AppSetting).filter(AppSetting.key == keyring.CHECK_SETTING).delete()
        db.commit()
        assert keyring.check(db, settings.encryption_key, write=False) == []
        db.commit()
    with app.state.session_factory() as db:
        assert db.get(AppSetting, keyring.CHECK_SETTING) is None


# ------------------------------------------------------------------ what may build a Fernet, and logs
def test_nothing_outside_the_keyring_builds_a_fernet():
    offenders = []
    for path in product_code(".py"):
        name = path.relative_to(ROOT).as_posix()
        if name == "app/platform/services/keyring.py":
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if "Fernet(" in line:
                offenders.append(f"{name}:{number}")
    assert offenders == []


def test_the_first_check_value_is_refused_when_the_key_cannot_read_a_stored_secret(app, settings):
    """#351: a wrong key at the first start must not be locked in as the check value."""
    ring = settings.encryption_key
    with app.state.session_factory() as db:
        db.query(AppSetting).filter(AppSetting.key == keyring.CHECK_SETTING).delete()
        assert sso.save(db, ring, {
            "client_secret": "sso-secret-8c7d",
            "tenant_id": "11111111-2222-3333-4444-555555555555",
            "client_id": "66666666-7777-8888-9999-aaaaaaaaaaaa",
            "redirect_base": "https://org.example",
            "password_sign_in": "on",
            "_checkboxes": "1",
        }, ACTOR) == []
        db.commit()
        problems = keyring.check(db, gen())
        assert len(problems) == 1 and "cannot decrypt the secrets already stored" in problems[0]
        db.commit()
        assert db.get(AppSetting, keyring.CHECK_SETTING) is None  # nothing was locked in
        assert keyring.check(db, ring) == []  # the right key writes it
        db.commit()
        assert db.get(AppSetting, keyring.CHECK_SETTING).value


def test_concurrent_first_start_checks_do_not_raise_integrity_error(app, settings):
    """#457: multiple workers calling keyring.check() concurrently on a fresh DB insert via ON CONFLICT DO NOTHING."""
    import threading

    ring = settings.encryption_key
    with app.state.session_factory() as db:
        db.query(AppSetting).filter(AppSetting.key == keyring.CHECK_SETTING).delete()
        db.commit()

    barrier = threading.Barrier(4)
    results: list[list[str]] = []
    errors: list[Exception] = []

    def worker_start() -> None:
        try:
            with app.state.session_factory() as db:
                barrier.wait(timeout=10)
                problems = keyring.check(db, ring)
                db.commit()
                results.append(problems)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker_start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    assert results == [[], [], [], []]


def test_check_rereads_and_verifies_when_another_worker_won_the_insert(app, settings, monkeypatch):
    """#457: if another worker inserted CHECK_SETTING with a different key first, the loser re-reads and fails."""
    other_ring = gen()
    with app.state.session_factory() as db:
        db.query(AppSetting).filter(AppSetting.key == keyring.CHECK_SETTING).delete()
        db.commit()

    real_get = None
    injected = False

    with app.state.session_factory() as db:
        real_get = db.get

        def racing_get(entity, ident, **kwargs):
            nonlocal injected
            res = real_get(entity, ident, **kwargs)
            if entity is AppSetting and ident == keyring.CHECK_SETTING and not injected and not kwargs.get("populate_existing"):
                injected = True
                with app.state.session_factory() as other:
                    assert keyring.check(other, other_ring) == []
                    other.commit()
                return None  # simulate having read None before the other worker committed
            return res

        monkeypatch.setattr(db, "get", racing_get)
        assert keyring.check(db, settings.encryption_key) == [REFUSED_CHECK]
