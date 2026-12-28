"""QR labels (#95, docs/RECS-LABELS-SPEC.md calls 8 to 12): presets, the short link in the QR code, and the label
sheet as HTML for the preview and as a PDF made by WeasyPrint. The QR code is drawn by segno as inline SVG, so the PDF
fetches nothing; the fonts come from the app's own files (services/report_export).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from markupsafe import Markup, escape
from sqlalchemy.orm import Session

from app.models import Asset, LabelPreference, User, utcnow
from app.reporting.services import report_export

MAX_LABELS = 1000
FIELDS = {"name": "Name", "organisation": "Organisation", "serial": "Serial number", "location": "Location"}
DEFAULT_FIELDS = ["name", "organisation"]


@dataclass(frozen=True)
class Preset:
    key: str
    name: str
    page_w: float   # mm
    page_h: float
    label_w: float
    label_h: float
    cols: int
    rows: int
    gap_x: float = 0.0
    gap_y: float = 0.0
    max_fields: int = 4
    note: str = ""

    @property
    def per_page(self) -> int:
        return self.cols * self.rows

    @property
    def sheet(self) -> bool:
        return self.per_page > 1

    @property
    def left(self) -> float:
        """The grid is centred across the page."""
        return round((self.page_w - (self.cols * self.label_w + (self.cols - 1) * self.gap_x)) / 2, 2)

    @property
    def top(self) -> float:
        return round((self.page_h - (self.rows * self.label_h + (self.rows - 1) * self.gap_y)) / 2, 2)


PRESETS: dict[str, Preset] = {
    "avery_l7160": Preset("avery_l7160", "Avery L7160 (A4, 21 per sheet, 63.5 by 38.1 mm)", 210, 297, 63.5, 38.1, 3, 7,
                          gap_x=2.54),
    "avery_l7651": Preset("avery_l7651", "Avery L7651 (A4, 65 per sheet, 38.1 by 21.17 mm)", 210, 297, 38.1, 21.17, 5,
                          13, gap_x=2.52, max_fields=0,
                          note="Only the QR code and the tag fit on these labels."),
    "brother_dk22205": Preset("brother_dk22205", "Brother DK-22205 (62 mm roll, cut at 29 mm)", 62, 29, 62, 29, 1, 1),
    "dymo_99012": Preset("dymo_99012", "DYMO 99012 (36 by 89 mm)", 89, 36, 89, 36, 1, 1),
}
DEFAULT_PRESET = "avery_l7160"


def short_url(base_url: str, tag: str) -> str:
    """What the QR code holds (call 8): the register's address and /a/ with the tag."""
    return f"{(base_url or '').rstrip('/')}/a/{quote(tag, safe='')}"


def qr_svg(url: str) -> Markup:
    import segno

    return Markup(segno.make(url, error="m").svg_inline(scale=1, border=0, dark="#000", light="#fff",
                                                        omitsize=True, svgclass="qr"))


def clean_fields(values) -> list[str]:
    return [f for f in FIELDS if f in set(values or [])]


def preference(db: Session, user: User) -> tuple[str, list[str]]:
    row = db.get(LabelPreference, user.id)
    if row is None or row.preset not in PRESETS:
        return DEFAULT_PRESET, list(DEFAULT_FIELDS)
    return row.preset, clean_fields(row.fields)


def save_preference(db: Session, user: User, preset: str, fields) -> None:
    if preset not in PRESETS:
        return
    row = db.get(LabelPreference, user.id) or LabelPreference(user_id=user.id)
    row.preset, row.fields, row.updated_at = preset, clean_fields(fields), utcnow()
    db.add(row)
    db.flush()


@dataclass
class Label:
    tag: str
    url: str  # "" with no register address saved: the label prints without a QR code (#1008)
    lines: list[str]


def labels_for(assets: list[Asset], preset: Preset, fields: list[str], base_url: str, organisation: str) -> list[Label]:
    keep = clean_fields(fields)[:preset.max_fields]
    out = []
    for a in assets:
        values = {"name": a.name or "", "organisation": organisation or "", "serial": a.serial_number or "",
                  "location": a.location.name if a.location is not None else ""}
        link = short_url(base_url, a.asset_tag) if base_url else ""
        out.append(Label(a.asset_tag, link, [values[f] for f in keep if values[f]]))
    return out


def sheet_html(labels: list[Label], preset: Preset, start: int = 1, for_pdf: bool = True) -> str:
    """The labels laid out on pages of ``preset``, starting at position ``start`` on the first sheet (call 10)."""
    start = max(1, min(int(start or 1), preset.per_page)) if preset.sheet else 1
    cells: list[Label | None] = [None] * (start - 1) + list(labels)
    pages = [cells[i:i + preset.per_page] for i in range(0, len(cells), preset.per_page)] or [[]]
    qr_mm = round(min(preset.label_h - 4, preset.label_w * (0.45 if preset.max_fields else 0.55)), 2)
    css = f"""
@font-face {{ font-family: "Host Grotesk"; src: url("{report_export.STATIC_SCHEME}fonts/host-grotesk-latin.woff2") format("woff2"); }}
@font-face {{ font-family: "Reddit Mono"; src: url("{report_export.STATIC_SCHEME}fonts/reddit-mono-latin.woff2") format("woff2"); }}
@page {{ size: {preset.page_w}mm {preset.page_h}mm; margin: 0; }}
body {{ margin: 0; font-family: "Host Grotesk", sans-serif; color: #000; }}
.page {{ position: relative; width: {preset.page_w}mm; height: {preset.page_h}mm; page-break-after: always; overflow: hidden; }}
.page:last-child {{ page-break-after: auto; }}
.label {{ position: absolute; width: {preset.label_w}mm; height: {preset.label_h}mm; box-sizing: border-box;
  padding: 2mm; display: flex; gap: 2mm; align-items: center; overflow: hidden; }}
.label svg.qr {{ width: {qr_mm}mm; height: {qr_mm}mm; flex: none; }}
.label .text {{ min-width: 0; font-size: 7pt; line-height: 1.2; }}
.label .tag {{ font-family: "Reddit Mono", monospace; font-weight: 600; font-size: 8pt; }}
.label .line {{ overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }}
"""
    if not for_pdf:
        css += ".page { outline: 1px solid #999; margin: 0 0 6mm; } .label { outline: 1px dashed #bbb; }\n"
    parts = [f"<!doctype html><html lang=\"en-GB\"><head><meta charset=\"utf-8\"><title>Labels</title><style>{css}</style>"
             "</head><body>"]
    for page in pages:
        parts.append('<div class="page">')
        for i, cell in enumerate(page):
            if cell is None:
                continue
            col, row = i % preset.cols, i // preset.cols
            x = round(preset.left + col * (preset.label_w + preset.gap_x), 2)
            y = round(preset.top + row * (preset.label_h + preset.gap_y), 2)
            lines = "".join(f'<div class="line">{escape(t)}</div>' for t in cell.lines)
            parts.append(f'<div class="label" style="left:{x}mm;top:{y}mm">{qr_svg(cell.url) if cell.url else ""}'
                         f'<div class="text"><div class="tag">{escape(cell.tag)}</div>{lines}</div></div>')
        parts.append("</div>")
    parts.append("</body></html>")
    return "".join(parts)


def pdf(labels: list[Label], preset: Preset, start: int = 1) -> bytes:
    return report_export.to_pdf(sheet_html(labels, preset, start, for_pdf=True))


def filename(now: datetime | None = None) -> str:
    return f"labels-{(now or utcnow()):%Y%m%d-%H%M}.pdf"


__all__ = ["MAX_LABELS", "FIELDS", "DEFAULT_FIELDS", "Preset", "PRESETS", "DEFAULT_PRESET", "short_url", "qr_svg",
           "clean_fields", "preference", "save_preference", "Label", "labels_for", "sheet_html", "pdf", "filename"]
