"""Report exports (2.48.0, FINAL; docs/REPORTS-DASHBOARDS-SPEC.md, design call 10): CSV, XLSX, branded HTML and PDF.

Safety rules, each tested in tests/test_report_export.py:
- CSV: every text cell goes through ``csvio.neutralise``, so a cell beginning with =, +, - or @ is written as text.
- XLSX: text is written with ``write_string`` on a workbook opened with strings_to_formulas, strings_to_urls and
  strings_to_numbers off; numbers, money and dates are written as numbers and dates. No cell is ever a formula or link.
- HTML and PDF: one autoescaped template; the logo is embedded from the stored branding file, never fetched.
- PDF: WeasyPrint renders that HTML with ``RegisterFetcher``, which serves the app's own fonts from disk and the data
  URL of the embedded logo, and stops the render (FatalURLFetchingError) for any other address: no network, no
  ``file://``, nothing named by data.
"""
from __future__ import annotations

import base64
import io
import threading
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.platform.services import csvio


class _NotAvailable:
    """A value the viewer may not see: shown as "Not available", never matched by a condition."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "NOT_AVAILABLE"

    def __bool__(self) -> bool:
        return False


NOT_AVAILABLE = _NotAvailable()
NOT_AVAILABLE_TEXT = "Not available"


STATIC_DIR = Path(__file__).resolve().parents[2] / "static"
STATIC_SCHEME = "assizio-static:"
FONT_FILES = {"fonts/host-grotesk-latin.woff2", "fonts/host-grotesk-latin-ext.woff2", "fonts/reddit-mono-latin.woff2",
              "fonts/reddit-mono-latin-ext.woff2"}
LOGO_TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "svg": "image/svg+xml", "webp": "image/webp"}
# APPSEC-005 (#494): in-request PDF rendering is bounded. A report with more rows than PDF_MAX_ROWS is refused as PDF only
# (409; XLSX, CSV and HTML are unaffected), and at most PDF_MAX_CONCURRENT PDFs render at once per web process; another
# request is answered 503 with Retry-After at once instead of queueing.
PDF_MAX_ROWS = 2000
PDF_MAX_CONCURRENT = 2
PDF_RETRY_AFTER_SECONDS = 10
_PDF_SLOTS = threading.BoundedSemaphore(PDF_MAX_CONCURRENT)


class PdfBusy(Exception):
    """Every PDF render slot is in use."""


FORMATS = ("html", "pdf", "xlsx", "csv")
MEDIA_TYPES = {"html": "text/html; charset=utf-8", "pdf": "application/pdf",
               "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "csv": "text/csv; charset=utf-8"}


def _money(amount: Any, currency: str) -> str:
    amount = Decimal(str(amount))
    symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(currency)
    return f"{symbol}{amount:,.2f}" if symbol else f"{currency} {amount:,.2f}"


def display(kind: str, value: Any) -> str:
    """Text for a cell or total, the same on the page, in CSV and in HTML and PDF."""
    if value is NOT_AVAILABLE:
        return NOT_AVAILABLE_TEXT
    if value is None or value == "":
        return ""
    if isinstance(value, dict):  # money totals per currency
        return "; ".join(_money(amount, currency) for currency, amount in value.items())
    if isinstance(value, tuple):  # money cell
        return _money(value[0], value[1])
    if kind == "bool" or isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, datetime):
        return value.strftime("%-d %b %Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%-d %b %Y")
    if isinstance(value, list):
        if len(value) <= 3:
            return ", ".join(str(v) for v in value)
        return ", ".join(str(v) for v in value[:3]) + f" and {len(value) - 3} more"
    if isinstance(value, Decimal):
        return f"{value:,.2f}" if value != value.to_integral() else f"{int(value):,}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def _header(result: Any) -> list[str]:
    return [c.label for c in result.columns]


def _text_rows(result: Any) -> list[list[str]]:
    """The export's lines as text: group headings, rows, subtotals and the grand total."""
    out: list[list[str]] = []
    width = len(result.columns)
    for line in result.lines:
        if line.kind == "row":
            out.append([display(col.kind, value) for col, value in zip(result.columns, line.cells)])
        elif line.kind == "group":
            out.append([("  " * line.level) + f"{line.label} ({line.count})"] + [""] * (width - 1))
        else:
            label = "Grand total" if line.kind == "total" else f"Subtotal: {line.label}"
            totals = "; ".join(f"{name}: {display('number', value)}" for name, value in zip(result.total_labels,
                                                                                            line.totals))
            out.append([label, totals or f"Count: {line.count}"] + [""] * max(0, width - 2))
    return out


# ------------------------------------------------------------------ CSV (unbranded)
def to_csv(result: Any) -> str:
    """csvio.to_csv neutralises every cell, as every other CSV export of the register does."""
    return csvio.to_csv(_header(result), _text_rows(result))


# ------------------------------------------------------------------ XLSX
WORKBOOK_OPTIONS = {"strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False,
                    "constant_memory": True}  # in_memory would switch constant_memory off (#494)


def sheet_name(title: str) -> str:
    """A worksheet name Excel accepts (#405): at most 31 characters, none of the characters [ ] : * ? / or a backslash, no apostrophe at either end,
    not blank, and not "History", which Excel keeps for itself."""
    name = (title or "").translate({ord(c): " " for c in "[]:*?/\\"}).strip().strip("'").strip()[:31]
    name = name.strip().strip("'").strip()  # cutting to 31 may leave a new edge
    return "Report" if not name or name.lower() == "history" else name


def to_xlsx(result: Any, title: str) -> bytes:
    import xlsxwriter

    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, WORKBOOK_OPTIONS)
    sheet = book.add_worksheet(sheet_name(title))
    currency_formats: dict[str, Any] = {}

    def money_in(currency: str):
        """The number format of one currency (£, €, $ or the code), made once."""
        if currency not in currency_formats:
            symbol = {"GBP": "£", "EUR": "€", "USD": "$"}.get(currency)
            prefix = symbol or '"' + "".join(ch for ch in str(currency) if ch.isalnum()) + ' "'
            currency_formats[currency] = book.add_format({"num_format": f"{prefix}#,##0.00"})
        return currency_formats[currency]

    bold = book.add_format({"bold": True})
    day = book.add_format({"num_format": "d mmm yyyy"})
    stamp = book.add_format({"num_format": "d mmm yyyy hh:mm"})
    money = book.add_format({"num_format": "#,##0.00"})
    for col, name in enumerate(_header(result)):
        sheet.write_string(0, col, name, bold)
    r = 1
    for line in result.lines:
        if line.kind == "row":
            for col, (column, value) in enumerate(zip(result.columns, line.cells)):
                _xlsx_cell(sheet, r, col, column.kind, value, day, stamp, money, money_in)
        elif line.kind == "group":
            sheet.write_string(r, 0, ("  " * line.level) + f"{line.label} ({line.count})", bold)
        else:
            label = "Grand total" if line.kind == "total" else f"Subtotal: {line.label}"
            sheet.write_string(r, 0, label, bold)
            for i, (name, value) in enumerate(zip(result.total_labels, line.totals)):
                sheet.write_string(r, 1 + 2 * i, name, bold)
                _xlsx_cell(sheet, r, 2 + 2 * i, "total", value, day, stamp, money, money_in)
        r += 1
    sheet.freeze_panes(1, 0)
    book.close()
    return buffer.getvalue()


def _xlsx_cell(sheet, r: int, c: int, kind: str, value: Any, day, stamp, money, money_in=None) -> None:
    if isinstance(value, tuple) and len(value) == 2 and money_in is not None:  # a money cell: a number, not text
        try:
            sheet.write_number(r, c, float(Decimal(str(value[0]))), money_in(value[1]))
            return
        except (ArithmeticError, ValueError):
            pass
    if value is None or value is NOT_AVAILABLE or isinstance(value, (dict, list, tuple, str)):
        text = NOT_AVAILABLE_TEXT if value is NOT_AVAILABLE else display(kind, value)
        sheet.write_string(r, c, text)
    elif isinstance(value, bool):
        sheet.write_string(r, c, "Yes" if value else "No")
    elif isinstance(value, datetime):
        sheet.write_datetime(r, c, value, stamp)
    elif isinstance(value, date):
        sheet.write_datetime(r, c, datetime(value.year, value.month, value.day), day)
    elif isinstance(value, (int, float, Decimal)):
        sheet.write_number(r, c, float(value), money if isinstance(value, Decimal) else None)
    else:
        sheet.write_string(r, c, str(value))


# ------------------------------------------------------------------ HTML and PDF
# The product's own logo for report headers (2.49.0, docs/ROADMAP-LOGO-SPEC.md design call 9): the 2x PNG, because
# WeasyPrint draws the SVG's gradients but not its blur filter, so the star's glow came out as a hard disc.
PRODUCT_LOGO_PNG = STATIC_DIR / "brand" / "assizio-lockup-light@2x.png"


def logo_data_url(settings, branding) -> str | None:
    """The logo for a report header as a data URL, read from disk: the organisation's stored light logo when one is
    set (services/branding.file_path checks the name), else the Assizio lockup."""
    from app.platform.services import branding as branding_service

    name = getattr(branding, "logo_light", None)
    if not name:
        return "data:image/png;base64," + base64.b64encode(PRODUCT_LOGO_PNG.read_bytes()).decode("ascii")
    path = branding_service.file_path(settings, name)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if path is None or ext not in LOGO_TYPES:
        return None
    return f"data:{LOGO_TYPES[ext]};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def to_html(templates, *, result: Any, title: str, branding, logo: str | None, generated: datetime,
            viewer_name: str, for_pdf: bool = False) -> str:
    template = templates.get_template("exports/report.html")
    return template.render(result=result, title=title, branding=branding, logo=logo, generated=generated,
                           viewer_name=viewer_name, display=display, for_pdf=for_pdf, lines=result.lines,
                           static=STATIC_SCHEME)


def _fetcher_class():
    from weasyprint.urls import FatalURLFetchingError, URLFetcher, URLFetcherResponse

    class RegisterFetcher(URLFetcher):
        """Serves the app's own fonts from disk and the embedded logo's data URL; refuses everything else."""

        def fetch(self, url, headers=None):  # noqa: D401 - WeasyPrint's signature
            if isinstance(url, str) and url.startswith(STATIC_SCHEME):
                name = url[len(STATIC_SCHEME):].lstrip("/")
                if name in FONT_FILES:
                    data = (STATIC_DIR / name).read_bytes()
                    return URLFetcherResponse(url, data, {"Content-Type": "font/woff2"})
            if isinstance(url, str) and url.startswith("data:image/"):
                return super().fetch(url, headers)
            raise FatalURLFetchingError("The report refers to something outside the register.")

    return RegisterFetcher


def fetcher():
    return _fetcher_class()(timeout=1, allowed_protocols=("data",))


def to_pdf(html: str) -> bytes:
    """Render the HTML as a PDF, if one of the PDF_MAX_CONCURRENT render slots is free. The routes are synchronous, so
    each runs on its own worker thread and this semaphore is what bounds the renders. It never waits: it refuses with
    PdfBusy, and the slot is always given back, including when the render fails."""
    if not _PDF_SLOTS.acquire(blocking=False):
        raise PdfBusy("Too many PDFs are being made at the moment.")
    try:
        from weasyprint import HTML

        return HTML(string=html, base_url=STATIC_SCHEME + "/", url_fetcher=fetcher()).write_pdf()
    finally:
        _PDF_SLOTS.release()
