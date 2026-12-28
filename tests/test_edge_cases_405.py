"""#405: edge-case crashes and small bugs found in the full review.

Core's tests. Those that need ee/ are in ee/tests/test_edge_cases_405.py.
"""

from __future__ import annotations

import io
import struct
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models import EmailLog, StockTakeItem, User, utcnow
from app.platform.services import backup_seal, mail
from app.register.services import stocktake
from app.reporting.services import report_export
from tests.test_mail_foundation import smtp_form  # noqa: F401


# ---------------------------------------------------------------- 1. XLSX
@pytest.mark.parametrize("title,expected", [
    ("'Quarterly'", "Quarterly"), ("???", "Report"), ("  ", "Report"), ("History", "Report"),
    ("history", "Report"), ("", "Report"), ("a/b:c", "a b c"), ("x" * 40, "x" * 31), ("'" + "x" * 30 + "' tail", "x" * 30),
])
def test_the_worksheet_name_is_one_excel_accepts(title, expected):
    assert report_export.sheet_name(title) == expected


def test_a_money_cell_is_written_as_a_number_with_its_currency_format():
    class Sheet:
        def __init__(self):
            self.calls = []

        def write_number(self, r, c, value, fmt=None):
            self.calls.append(("number", value, fmt))

        def write_string(self, r, c, text, fmt=None):
            self.calls.append(("string", text, fmt))

    sheet, seen = Sheet(), []
    report_export._xlsx_cell(sheet, 1, 1, "money", (Decimal("12.50"), "GBP"), None, None, None,
                             lambda currency: seen.append(currency) or "fmt-" + currency)
    assert sheet.calls == [("number", 12.5, "fmt-GBP")] and seen == ["GBP"]


# ---------------------------------------------------------------- 3. mail headers
@pytest.mark.parametrize("bad", ["\x85", " ", " "])
def test_a_sender_name_with_a_unicode_line_separator_is_refused(db, settings, bad):
    errors = mail.save(db, settings.encryption_key, smtp_form(from_name=f"Asset{bad}Register"), "admin@example.test")
    assert any("sender name" in e for e in errors)


# ---------------------------------------------------------------- 4. stock-take scanning
def _open_stock_take(db):
    admin = db.query(User).filter_by(email="admin@example.test").one()
    return admin, stocktake.start(db, admin, None)


def test_a_typed_tag_in_lower_case_finds_the_asset(db, make_asset):
    asset = make_asset(name="Laptop", category="hardware")
    db.commit()
    admin, st = _open_stock_take(db)
    found, newly = stocktake.record_seen(db, admin, st, asset.asset_tag.lower(), "https://register.example")
    assert found.id == asset.id and newly


def test_a_double_scan_at_the_same_moment_is_not_a_server_error(db, make_asset, monkeypatch):
    asset = make_asset(name="Laptop", category="hardware")
    db.commit()
    admin, st = _open_stock_take(db)
    assert stocktake.record_seen(db, admin, st, asset.asset_tag, "https://register.example")[1] is True
    real = db.query

    def blind(*entities, **kw):  # the "already seen?" check misses, as it does when two scans race
        if entities and entities[0] is StockTakeItem:
            return SimpleNamespace(filter=lambda *a, **k: SimpleNamespace(first=lambda: None))
        return real(*entities, **kw)

    monkeypatch.setattr(db, "query", blind)
    found, newly = stocktake.record_seen(db, admin, st, asset.asset_tag, "https://register.example")
    monkeypatch.undo()
    assert found.id == asset.id and newly is False
    assert db.query(StockTakeItem).filter_by(stock_take_id=st.id).count() == 1  # and the session still works


# ---------------------------------------------------------------- 6. backup decryption
def test_a_low_order_key_in_a_backup_header_is_a_format_error_not_a_crash():
    private = backup_seal.X25519PrivateKey.generate()
    header = backup_seal.MAGIC + b"\x00" * 32 + b"\x00" * 16 + backup_seal.key_id(private.public_key())
    assert len(header) == backup_seal.HEADER_LEN
    with pytest.raises(backup_seal.BackupFormatError):
        backup_seal.open_sealed(io.BytesIO(header + struct.pack(">I", 32) + b"\x00" * 32), io.BytesIO(), private)


# ---------------------------------------------------------------- 7. the email log page
def test_opening_the_email_log_keeps_the_purge(admin_client, db):
    db.add(EmailLog(created_at=utcnow() - timedelta(days=400), template_key="test", recipient="a@example.org",
                    subject="old", transport="smtp", status="sent", actor="x"))
    db.commit()
    assert admin_client.get("/admin/email/log").status_code == 200
    db.expire_all()
    assert db.query(EmailLog).count() == 0
