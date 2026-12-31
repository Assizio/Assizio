"""CSV helpers for exports and the two-step asset import.

Security notes
- Spreadsheet formula injection: any exported text cell whose first non-blank,
  non-quote character is = + - @ tab or carriage return is prefixed with a single
  quote, so Excel shows it as text (a leading space or newline does not disarm it).
  Numbers and dates are written as-is (a negative number is not a formula).
- Pending imports: the dry run stores the uploaded CSV in a private temp directory
  under a random token, and only the token goes into the session. The apply step
  accepts a token only if it equals the one in the caller's own session and matches
  the token format, so a user cannot apply someone else's upload or point the path
  outside the directory, and claims the file atomically so a double apply runs once.
  Files older than PENDING_MAX_AGE are removed; the directory holds at most
  PENDING_MAX_FILES uploads, is private (0700) and must be owned by this process.
"""

from __future__ import annotations

import csv
import io
import os
import re
import secrets
import tempfile
import time
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from pathlib import Path

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_IMPORT_ROWS = 5000
MAX_BACKGROUND_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_BACKGROUND_ROWS = 100_000
MAX_COLUMNS = 200
PENDING_MAX_AGE = 3600  # seconds
PENDING_MAX_FILES = 50  # pending uploads kept on disk
SESSION_KEY = "pending_import"
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
# Export guards any text whose formula character is preceded only by whitespace and quotes
# (a leading space or newline must not disarm the guard); import removes one quote from
# text that is one quote followed by that same pattern. Every exported guarded value
# matches the second pattern and nothing unguarded does, so round trips are exact.
_FORMULA_TAIL = r"[\s']*[=+\-@\t\r]"
_GUARDED = re.compile("^" + _FORMULA_TAIL)
_QUOTED = re.compile("^'" + _FORMULA_TAIL)


class CsvImportError(ValueError):
    """A problem with the uploaded file as a whole (size, encoding, header, row count)."""


# ------------------------------------------------------------------ export
def neutralise(value: object) -> object:
    """Cell value safe for spreadsheet apps. Text starting with a formula character gets a leading quote."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value)
    text = str(value)
    # Quotes already in front of a formula character are guarded too, so _unquote (which
    # strips exactly one quote from the same pattern) always gives the original value back.
    if _GUARDED.match(text):
        return "'" + text
    return text


def to_csv(header: Sequence[str], rows: Iterable[Sequence[object]]) -> str:
    """Render rows as CSV text (UTF-8 with BOM so Excel detects the encoding), every cell neutralised."""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([neutralise(h) for h in header])
    for row in rows:
        writer.writerow([neutralise(v) for v in row])
    return buf.getvalue()


# ------------------------------------------------------------------ import
def parse_upload(data: bytes, expected_header: Sequence[str]) -> list[dict[str, str]]:
    """Decode and parse an uploaded CSV into a list of {column: value} dicts.

    Raises CsvImportError for an oversized or non-UTF-8 file, a missing header, unknown
    or repeated columns, a cell the csv module refuses to read, or more than
    MAX_IMPORT_ROWS data rows. Column names are matched case-insensitively against
    `expected_header`; a leading quote added by `neutralise` on export is removed again
    from cell values.
    """
    if len(data) > MAX_UPLOAD_BYTES:
        raise CsvImportError("The file is larger than 5 MB.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError("The file must be UTF-8 encoded CSV.") from exc
    reader = csv.reader(io.StringIO(text))
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise CsvImportError("The file is empty.") from exc
    except csv.Error as exc:
        raise CsvImportError(f"The file could not be read as CSV: {exc}") from exc
    lookup = {h.lower(): h for h in expected_header}
    header: list[str] = []
    unknown: list[str] = []
    seen: set[str] = set()
    for name in raw_header:
        key = name.strip().lower()
        if key in seen:
            # The second copy would silently overwrite the first in the row dicts.
            raise CsvImportError(f"Duplicate column: {key or '(blank)'}.")
        seen.add(key)
        if key in lookup:
            header.append(lookup[key])
        else:
            unknown.append(name.strip())
    if unknown:
        raise CsvImportError("Unknown column(s): " + ", ".join(unknown[:10]))
    if not header:
        raise CsvImportError("The file has no recognised header row.")
    rows: list[dict[str, str]] = []
    try:
        for line in reader:
            if not any(cell.strip() for cell in line):
                continue
            if len(rows) >= MAX_IMPORT_ROWS:
                raise CsvImportError(f"The file has more than {MAX_IMPORT_ROWS} rows.")
            if len(line) > len(raw_header) and any(cell.strip() for cell in line[len(raw_header):]):
                # Extra cells usually mean an unquoted comma; refuse rather than drop data silently.
                raise CsvImportError(
                    f"Row {reader.line_num} has {len(line)} cells but the header has {len(raw_header)}."
                    " Check for unquoted commas."
                )
            cells = [_unquote(c.strip()) for c in line] + [""] * (len(header) - len(line))
            rows.append(dict(zip(header, cells[: len(header)])))
    except csv.Error as exc:
        # A cell larger than csv's field limit raises here; show it as an import
        # error on the import page, never as a 500.
        raise CsvImportError(f"The file could not be read as CSV: {exc}") from exc
    return rows


def _unquote(value: str) -> str:
    """Undo the export-side guard so a round trip keeps the value: "'=x" becomes "=x". Other quotes are kept."""
    if _QUOTED.match(value):
        return value[1:]
    return value


def parse_raw_csv(
    data: bytes,
    *,
    max_bytes: int | None = None,
    max_rows: int | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Decode any UTF-8 CSV without requiring pre-known headers (for the Wave 12 column-mapping wizard).

    Returns ``(raw_headers, raw_rows)`` with whitespace stripped and formula-export quotes undone.
    Rejects oversized files, invalid UTF-8, empty files, duplicate/blank headers, and rows with
    unexpected extra non-blank cells (unquoted commas).
    """
    byte_limit = MAX_BACKGROUND_UPLOAD_BYTES if max_bytes is None else max_bytes
    row_limit = MAX_BACKGROUND_ROWS if max_rows is None else max_rows
    if len(data) > byte_limit:
        mb = max(1, byte_limit // (1024 * 1024))
        raise CsvImportError(f"The file is larger than {mb} MB.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError("The file must be UTF-8 encoded CSV.") from exc
    reader = csv.reader(io.StringIO(text))
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise CsvImportError("The file is empty.") from exc
    except csv.Error as exc:
        raise CsvImportError(f"The file could not be read as CSV: {exc}") from exc

    if len(raw_header) > MAX_COLUMNS:
        raise CsvImportError(f"The file has more than {MAX_COLUMNS} columns.")
    headers: list[str] = []
    seen: set[str] = set()
    for name in raw_header:
        cleaned = name.strip()
        key = cleaned.lower()
        if key in seen:
            raise CsvImportError(f"Duplicate column: {key or '(blank)'}.")
        seen.add(key)
        headers.append(cleaned)
    if not any(headers):
        raise CsvImportError("The file has no recognised header row.")

    rows: list[list[str]] = []
    width = len(headers)
    try:
        for line in reader:
            if not any(cell.strip() for cell in line):
                continue
            if row_limit is not None and len(rows) >= row_limit:
                raise CsvImportError(f"The file has more than {row_limit} rows.")
            if len(line) > width and any(cell.strip() for cell in line[width:]):
                raise CsvImportError(
                    f"Row {reader.line_num} has {len(line)} cells but the header has {width}."
                    " Check for unquoted commas."
                )
            cells = [_unquote(c.strip()) for c in line[:width]] + [""] * max(0, width - len(line))
            rows.append(cells)
    except csv.Error as exc:
        raise CsvImportError(f"The file could not be read as CSV: {exc}") from exc
    return headers, rows


def apply_column_map(
    raw_headers: Sequence[str],
    raw_rows: Sequence[Sequence[str]],
    column_map: dict[str, str],
) -> list[dict[str, str]]:
    """Project raw CSV rows into ``{target_field: value}`` dicts using ``column_map`` (ignoring skipped columns)."""
    active = [(idx, target) for idx, h in enumerate(raw_headers) if (target := (column_map.get(h) or "").strip())]
    out: list[dict[str, str]] = []
    for line in raw_rows:
        row: dict[str, str] = {}
        for idx, target in active:
            row[target] = line[idx] if idx < len(line) else ""
        out.append(row)
    return out


# ------------------------------------------------------- pending uploads
PENDING_DIR: Path | None = None  # override (tests); default is <system temp>/assizio-imports
_UNSAFE_DIR = "Import storage is not safe to use."


def _pending_dir() -> Path:
    """The private directory for pending uploads, created mode 0700.

    Refuses (`CsvImportError`) a symlink, a directory owned by another user, or one
    with group/other permissions: pending uploads contain the whole register, so a
    shared or hijacked directory would leak or let others swap the file under us."""
    path = PENDING_DIR or Path(tempfile.gettempdir()) / "assizio-imports"
    if path.is_symlink():
        raise CsvImportError(_UNSAFE_DIR)
    if not path.exists():
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise CsvImportError(_UNSAFE_DIR)
    return path


def _pending_files(directory: Path) -> list[Path]:
    """Pending uploads on disk, including `.applying` claims (a crashed apply must not leak)."""
    return [p for pattern in ("*.csv", "*.applying") for p in directory.glob(pattern)]


def _purge_old(directory: Path) -> None:
    cutoff = time.time() - PENDING_MAX_AGE
    for item in _pending_files(directory):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            pass


def _enforce_cap(directory: Path) -> None:
    """Keep at most PENDING_MAX_FILES pending uploads, deleting the oldest first."""

    def _mtime(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    files = _pending_files(directory)
    while len(files) >= PENDING_MAX_FILES:  # leave room for the upload being stored
        oldest = min(files, key=_mtime)
        try:
            oldest.unlink()
        except OSError:
            pass
        files.remove(oldest)


def store_pending(session: dict, data: bytes) -> str:
    """Save an uploaded file for the apply step; returns the token (also stored in the session)."""
    directory = _pending_dir()
    _purge_old(directory)
    _enforce_cap(directory)
    old = session.get(SESSION_KEY)
    if old:
        discard_pending(session, old)
    token = secrets.token_urlsafe(32)
    path = directory / f"{token}.csv"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    session[SESSION_KEY] = token
    return token


def pending_owned(session: dict, token: str) -> bool:
    """True when `token` is well formed and this session's own pending upload."""
    return bool(token) and token == session.get(SESSION_KEY) and bool(_TOKEN_RE.match(token))


def claim_pending(token: str) -> Path | None:
    """Atomically take ownership of a pending upload.

    Renames `<token>.csv` to `<token>.applying` (os.replace is atomic), so when two
    apply requests race with the same token exactly one gets a path and the other
    finds the source gone. Returns the claimed path, or None if the file is missing
    (already applied or claimed), expired, or the token is malformed."""
    if not token or not _TOKEN_RE.match(token):
        return None
    directory = _pending_dir()
    claimed = directory / f"{token}.applying"
    try:
        os.replace(directory / f"{token}.csv", claimed)
        if time.time() - claimed.stat().st_mtime > PENDING_MAX_AGE:
            claimed.unlink(missing_ok=True)
            return None
    except OSError:
        return None
    return claimed


def restore_claim(claimed: Path) -> None:
    """Give a claimed upload back (row errors: the user fixes the file, not our claim)."""
    try:
        os.replace(claimed, claimed.with_suffix(".csv"))
    except OSError:
        pass


def delete_claim(claimed: Path) -> None:
    """Remove a claimed upload once its import has been applied."""
    claimed.unlink(missing_ok=True)


def load_pending(session: dict, token: str) -> bytes | None:
    """The stored upload for `token` if it belongs to this session and has not expired, else None."""
    if not pending_owned(session, token):
        return None
    path = _pending_dir() / f"{token}.csv"
    try:
        if time.time() - path.stat().st_mtime > PENDING_MAX_AGE:
            path.unlink(missing_ok=True)
            return None
        return path.read_bytes()
    except OSError:
        return None


def discard_pending(session: dict, token: str) -> None:
    """Delete the stored upload and forget it in the session."""
    if token and _TOKEN_RE.match(token):
        (_pending_dir() / f"{token}.csv").unlink(missing_ok=True)
    if session.get(SESSION_KEY) == token:
        session.pop(SESSION_KEY, None)
