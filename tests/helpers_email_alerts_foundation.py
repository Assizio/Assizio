"""Core helpers for tests, shared with ee/tests/test_email_alerts_foundation.py."""

from __future__ import annotations

import pytest

from app.platform.services import mail


ACTOR = "admin@example.test"


# ------------------------------------------------------------------ helpers
class Outbox:
    """Stands in for the SMTP server: records (to, subject, text) and can refuse some recipients."""

    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []
        self.refuse: set[str] = set()

    def factory(self, config, context):
        outbox = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def ehlo(self):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                import smtplib

                if to_addrs[0] in outbox.refuse:
                    raise smtplib.SMTPRecipientsRefused({to_addrs[0]: (550, b"no")})
                outbox.sent.append((to_addrs[0], str(msg["Subject"]), msg.get_body(("plain",)).get_content()))

        return Conn()

    def to(self, address: str) -> list[tuple[str, str, str]]:
        return [m for m in self.sent if m[0] == address]


@pytest.fixture
def outbox(monkeypatch, db, settings):
    box = Outbox()
    monkeypatch.setattr(mail, "smtp_factory", box.factory)
    form = {"transport": "smtp", "from_address": "assets@example.org", "smtp_host": "relay.example.org",
            "smtp_security": "none", "smtp_port": "25"}
    assert mail.save(db, settings.encryption_key, form, ACTOR) == []
    db.commit()
    return box
