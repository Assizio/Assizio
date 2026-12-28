"""CSV export neutralisation, upload parsing and pending-import storage (app/platform/services/csvio.py)."""
from __future__ import annotations

import csv
import io
import os
import time
from datetime import date

import pytest

from app.platform.services import csvio
from app.platform.services.csvio import CsvImportError, neutralise, parse_upload, to_csv


@pytest.mark.parametrize("value", ["=1+1", "+cmd", "-2+3", "@SUM(A1)", "\tx", "\rx", '=HYPERLINK("http://x")'])
def test_formula_cells_get_a_leading_quote(value):
    assert neutralise(value) == "'" + value


@pytest.mark.parametrize(
    ("value", "expected"),
    [("Laptop", "Laptop"), (None, ""), (True, "Yes"), (False, "No"), (-5, -5), (2.5, 2.5),
     (date(2026, 11, 18), "2026-11-18"), (["a", "=b"], "a, =b")],
)
def test_other_values(value, expected):
    assert neutralise(value) == expected


@pytest.mark.parametrize("lead", [" ", "\n", "\u00a0", "'", "' '"])
@pytest.mark.parametrize("sign", ["=", "+", "-", "@", "\t", "\r"])
def test_leading_space_or_quotes_do_not_disarm_the_guard(lead, sign):
    assert neutralise(f"{lead}{sign}text") == f"'{lead}{sign}text"


@pytest.mark.parametrize("value", ["Laptop", "a=b", "1-2", "mail@example.test", "'quoted'", " spaced", "two\tcolumns", ""])
def test_ordinary_text_is_left_alone(value):
    assert neutralise(value) == value


def test_list_joined_then_guarded():
    assert neutralise(["=a", "b"]) == "'=a, b"


def test_to_csv_neutralises_every_cell_and_has_bom():
    text = to_csv(["name", "=hdr"], [["=evil()", 3], ["ok", None]])
    assert text.startswith("\ufeff")
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    assert rows == [["name", "'=hdr"], ["'=evil()", "3"], ["ok", ""]]


def test_parse_round_trip_and_case_insensitive_header():
    data = to_csv(["Tag", "Name"], [["HW-000001", "=not a formula now"]]).encode()
    rows = parse_upload(data, ["tag", "name"])
    assert rows == [{"tag": "HW-000001", "name": "=not a formula now"}]


def test_parse_pads_short_rows_and_skips_blank_lines():
    rows = parse_upload(b"tag,name\r\nHW-1\r\n\r\n,,\r\n", ["tag", "name"])
    assert rows == [{"tag": "HW-1", "name": ""}]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "empty"),
        (b"tag,bogus\r\n", "Unknown column"),
        ("tag\r\n\u00e9".encode("latin-1"), "UTF-8"),
        (b"x" * (csvio.MAX_UPLOAD_BYTES + 1), "5 MB"),
    ],
)
def test_parse_rejects_bad_files(data, message):
    with pytest.raises(CsvImportError, match=message):
        parse_upload(data, ["tag", "name"])


def test_parse_rejects_rows_with_extra_cells():
    with pytest.raises(CsvImportError, match="Row 2 has 3 cells"):
        parse_upload(b"tag,name\r\nHW-1,Dell, Latitude\r\n", ["tag", "name"])
    # trailing empty cells (common from spreadsheets) are fine
    assert parse_upload(b"tag,name\r\nHW-1,Dell,,\r\n", ["tag", "name"]) == [{"tag": "HW-1", "name": "Dell"}]


def test_parse_rejects_too_many_rows():
    data = ("tag\r\n" + "x\r\n" * (csvio.MAX_IMPORT_ROWS + 1)).encode()
    with pytest.raises(CsvImportError, match="more than"):
        parse_upload(data, ["tag"])


def test_pending_store_load_discard():
    session: dict = {}
    token = csvio.store_pending(session, b"tag\r\nHW-1\r\n")
    assert session[csvio.SESSION_KEY] == token
    assert csvio.load_pending(session, token) == b"tag\r\nHW-1\r\n"
    csvio.discard_pending(session, token)
    assert csvio.SESSION_KEY not in session
    assert csvio.load_pending({csvio.SESSION_KEY: token}, token) is None


def test_pending_token_must_belong_to_the_session_and_be_well_formed():
    mine: dict = {}
    token = csvio.store_pending(mine, b"data")
    assert csvio.load_pending({}, token) is None  # another user's session
    assert csvio.load_pending({csvio.SESSION_KEY: "../../etc/passwd"}, "../../etc/passwd") is None
    csvio.discard_pending(mine, token)


def test_new_upload_replaces_the_previous_one():
    session: dict = {}
    first = csvio.store_pending(session, b"one")
    second = csvio.store_pending(session, b"two")
    assert first != second
    assert csvio.load_pending({csvio.SESSION_KEY: first}, first) is None
    assert csvio.load_pending(session, second) == b"two"
    csvio.discard_pending(session, second)


def test_pending_upload_expires():
    session: dict = {}
    token = csvio.store_pending(session, b"old")
    path = csvio._pending_dir() / f"{token}.csv"
    stale = time.time() - csvio.PENDING_MAX_AGE - 5
    os.utime(path, (stale, stale))
    assert csvio.load_pending(session, token) is None
    assert not path.exists()
