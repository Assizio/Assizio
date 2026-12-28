"""The subject-access export of one person (issue #498): everything the register holds about them, as one Excel workbook.

Why a workbook: an administrator can open it with no tools, hand it over as one file, and the report exports already write
Excel safely (``XlsxWriter``, every value written as text so no cell can be a formula). One sheet per kind of record, in
the order of the map in docs/HOUSEKEEPING-SPEC.md, and a first sheet that says what the file is and lists every kind with
its row count. Credentials are never exported (only whether a password or authenticator exists, through the sign-in row).
"""
from __future__ import annotations

import io
import re
from datetime import date

from sqlalchemy.orm import Session

from app.models import User
from app.platform.services import access
from app.platform.services.pseudonymise import Ident, Section, ident_of, section_of, stored_kinds
from app.register.services import person_erasure

MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
OPTIONS = {"strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False, "in_memory": True}
MAX_CELL = 32000  # Excel holds 32,767 characters in a cell
NOT_INCLUDED = (
    "Not included: text that mentions the person only by name inside someone else's note, comment or asset name "
    "(it cannot be found reliably); data held in Microsoft 365, the connected tools and other systems; credentials "
    "(password and authenticator secrets are never exported); backups.",
)


def _kinds_in_order():
    kinds = person_erasure.all_kinds()
    person = [k for k in kinds if k.key == "person"]
    return person + [k for k in kinds if k.key != "person"]


def sections_for(db: Session, person: User) -> tuple[Ident, list[Section]]:
    with access.unlimited(db):
        ident = ident_of(db, person, ref="export")
        return ident, [section_of(db, ident, kind) for kind in stored_kinds(db, _kinds_in_order())]


def sheet_name(index: int, title: str) -> str:
    clean = re.sub(r"[\[\]:*?/\\']", " ", title).strip()
    return f"{index:02d} {clean}"[:31].rstrip()


def build(db: Session, person: User, today: date) -> bytes:
    import xlsxwriter

    ident, sections = sections_for(db, person)
    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, OPTIONS)
    bold = book.add_format({"bold": True})
    about = book.add_worksheet("About this export")
    about.set_column(0, 0, 44)
    about.set_column(1, 1, 90)
    lines = [("Subject access export", ""), ("Person", f"{person.display_name} ({person.email})"),
             ("Prepared on", today.isoformat()), ("", ""), *[("", n) for n in NOT_INCLUDED], ("", ""),
             ("Kind of record", "Rows")]
    for r, (a, b) in enumerate(lines):
        about.write_string(r, 0, a, bold if r in (0, len(lines) - 1) else None)
        about.write_string(r, 1, b, bold if r == len(lines) - 1 else None)
    r = len(lines)
    for index, section in enumerate(sections, start=1):
        about.write_string(r, 0, section.title)
        about.write_string(r, 1, str(len(section.rows)) + (" (the first rows only: more exist)" if section.truncated else ""))
        r += 1
        if not section.rows:
            continue
        sheet = book.add_worksheet(sheet_name(index, section.title))
        for c, header in enumerate(section.headers):
            sheet.write_string(0, c, header, bold)
        for row_no, row in enumerate(section.rows, start=1):
            for c, value in enumerate(row):
                sheet.write_string(row_no, c, value[:MAX_CELL])
        sheet.freeze_panes(1, 0)
    book.close()
    return buffer.getvalue()
