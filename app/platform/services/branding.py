"""Branding: the organisation's name, logos, favicon, accent colour and sign-in message (FINAL, 1.2.0; narrowed 3.5.0).

Assizio is the product and its identity is fixed: the name comes from app/product.py, the fonts, the neutral
colours and the Assizio logo from the design system (docs/DESIGN.md). An organisation customises only lightly: its
name, a logo for light and dark backgrounds, a favicon, one accent colour and a message on the sign-in page.
Product renaming, font choices, secondary and tertiary colours, footer text and branding packs were removed in
3.5.0 (#417). Stored values for those are ignored when loading and dropped on the next save.

Security notes
- Colours are written into a stylesheet, so only ``#rrggbb`` is ever accepted (re.fullmatch,
  so no trailing newline gets through) and every value is re-checked when the stylesheet is
  built, even though it came from the database. Anything looser would be CSS injection.
- The stylesheet holds custom properties only. Every value in it is a hex colour, an rgba()
  built from integers or a fixed string from this module. No user text reaches it.
- Uploads are identified by their content, never by file name or Content-Type, and stored
  under a random name in DATA_DIR/branding (0700, files 0600). SVG is refused with a
  DOCTYPE or ENTITY declaration and must parse with an <svg> root in the SVG namespace.
  SVG can still hold script, so app/platform/routes/branding_assets.py serves it with a sandbox CSP.

Status colours (crit, warn, ok, info, idle) are deliberately not brandable: they are fixed Aurora
tokens in app/static/css/app.css, and this stylesheet never emits them.

Aurora (2.24.0): the primary colour is the brand. The stylesheet emits --brand and the accent shades
derived from it (accent, hover, ink, tints, text on the accent) for light and dark as light-dark()
pairs, all computed here so tests can prove every text pair readable over random palettes. The
illustration glow stays Aurora violet whatever the brand (DESIGN.md 8a); it is set in app.css and never
emitted here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.product import DEFAULT_PRODUCT_NAME
from app.platform.services import app_settings

log = logging.getLogger("assizio.branding")

SETTING_KEY = "branding"

# ---------------------------------------------------------------------------- defaults
NEUTRAL_PRIMARY = "#6a48b9"    # Aurora violet, oklch(0.50 0.17 293): white on it 6.4:1

# ---------------------------------------------------------------------------- limits
TEXT_LIMITS = {  # field -> (min, max) characters after trimming
    "organisation_name": (0, 100),
    "login_message": (0, 500),
}
TEXT_LABELS = {
    "organisation_name": "Organisation name",
    "login_message": "Sign-in message",
}
COLOUR_FIELDS = ("primary",)
COLOUR_LABELS = {"primary": "Primary colour"}
IMAGE_FIELDS = ("logo_light", "logo_dark", "favicon")
FILE_LABELS = {
    "logo_light": "Logo for light backgrounds",
    "logo_dark": "Logo for dark backgrounds",
    "favicon": "Favicon",
}
SIZE_CAPS = {"logo_light": 512 * 1024, "logo_dark": 512 * 1024, "favicon": 128 * 1024}
IMAGE_TYPES = ("png", "webp", "svg")
CONTENT_TYPES = {"png": "image/png", "webp": "image/webp", "svg": "image/svg+xml"}
MIN_CONTRAST = 4.5

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")
# woff2 stays in the pattern only so prune_files() still deletes font files uploaded before 3.5.0.
FILE_NAME_RE = re.compile(r"[0-9a-f]{32}\.(png|webp|svg|woff2)")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # tab, LF and CR are checked separately
_SVG_NS_ROOT = "{http://www.w3.org/2000/svg}svg"
_XML_DECL_RE = re.compile(r"<\?xml\s[^>]*\?>")


class BrandingError(ValueError):
    """A branding value, upload or pack that cannot be accepted; the message is shown to the admin."""


@dataclass(frozen=True)
class Branding:
    """Every customisable setting, with the Assizio defaults.

    logo_light is shown on light backgrounds (the sign-in panel); logo_dark on dark ones
    (the sidebar, which uses the primary colour in both themes). Either may be None, in
    which case templates show the Assizio logo. Image fields hold a stored file name or None.
    """

    organisation_name: str = ""
    login_message: str = ""
    primary: str = NEUTRAL_PRIMARY
    logo_light: str | None = None
    logo_dark: str | None = None
    favicon: str | None = None

    # ---- template helpers
    @property
    def version(self) -> str:
        """Short hash of every field: the cache key in /branding.css?v=..."""
        blob = json.dumps(asdict(self), sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()[:16]

    @property
    def css_url(self) -> str:
        return f"/branding.css?v={self.version}"

    @property
    def logo_light_url(self) -> str | None:
        return file_url(self.logo_light)

    @property
    def logo_dark_url(self) -> str | None:
        return file_url(self.logo_dark)

    @property
    def favicon_url(self) -> str | None:
        return file_url(self.favicon)

    @property
    def favicon_type(self) -> str | None:
        return CONTENT_TYPES.get(_ext(self.favicon)) if self.favicon else None

    @property
    def product_name(self) -> str:
        """Always Assizio (app/product.py). Kept as a property so templates and emails read the name from one place;
        there is no setting behind it (3.5.0, #417)."""
        return DEFAULT_PRODUCT_NAME

    @property
    def organisation_or_default(self) -> str:
        """For help text that needs the organisation: its name, else "your organisation"."""
        return self.organisation_name or "your organisation"

    def stored_files(self) -> set[str]:
        """Every stored file name this branding refers to."""
        names = {getattr(self, f) for f in IMAGE_FIELDS}
        return {n for n in names if n and FILE_NAME_RE.fullmatch(n)}


DEFAULTS = Branding()


def file_url(name: str | None) -> str | None:
    """Public URL of a stored branding file, or None."""
    return f"/branding/files/{name}" if name else None


def _ext(name: str | None) -> str:
    return name.rsplit(".", 1)[-1] if name and "." in name else ""


# ---------------------------------------------------------------------------- colours
def normalise_colour(value: str, label: str = "Colour") -> str:
    """'#RRGGBB' (surrounding spaces allowed) to lower case; anything else raises BrandingError."""
    text = (value or "").strip()
    if not HEX_RE.fullmatch(text):
        raise BrandingError(f"{label} must be a hex colour such as #1e293b (a # and six digits 0-9 or a-f).")
    return text.lower()


def _rgb(hex_colour: str) -> tuple[int, int, int]:
    h = hex_colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{max(0, min(255, round(c))):02x}" for c in rgb)


def relative_luminance(hex_colour: str) -> float:
    """WCAG 2 relative luminance of an sRGB colour."""

    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = _rgb(hex_colour)
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(a: str, b: str) -> float:
    """WCAG contrast ratio between two hex colours, 1 to 21."""
    la, lb = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _ratio_text(ratio: float) -> str:
    """Rounded down, so 4.49 never reads as 4.5."""
    return f"{math.floor(ratio * 100) / 100:.2f}:1"


def contrast_problems(primary: str) -> list[str]:
    """The readability rule for the accent colour (white text on it); empty when it passes."""
    ratio = contrast_ratio("#ffffff", primary)
    if ratio < MIN_CONTRAST:
        return [f"White text on the primary colour has a contrast ratio of {_ratio_text(ratio)}; "
                f"it needs at least {MIN_CONTRAST}:1."]
    return []


def _mix(a: str, b: str, t: float) -> str:
    """Colour t of the way from a to b (0 = a, 1 = b)."""
    r1, g1, b1 = _rgb(a)
    r2, g2, b2 = _rgb(b)
    return _hex((r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t))


def _ensure_contrast(fg: str, bg: str, target: float, toward: str) -> str:
    """fg, moved toward `toward` in small steps until it reaches `target` against bg (or reaches `toward`)."""
    for step in range(51):
        candidate = _mix(fg, toward, step / 50)
        if contrast_ratio(candidate, bg) >= target:
            return candidate
    return toward


def _rgba(hex_colour: str, alpha: float) -> str:
    r, g, b = _rgb(hex_colour)
    return f"rgba({r}, {g}, {b}, {alpha:g})"


# ---- OKLab / OKLCH (Bjorn Ottosson's reference matrices), so shades are mixed the way the stylesheet's
# color-mix(in oklab, ...) mixes them and the dark accent is the brand at oklch lightness 0.80.
def _to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _from_linear(c: float) -> float:
    return 12.92 * c if c <= 0.0031308 else 1.055 * (max(c, 0.0) ** (1 / 2.4)) - 0.055


def hex_to_oklab(hex_colour: str) -> tuple[float, float, float]:
    r, g, b = (_to_linear(v / 255) for v in _rgb(hex_colour))
    l_ = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m_ = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s_ = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_,
        1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_,
        0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_,
    )


def _oklab_to_linear(lab: tuple[float, float, float]) -> tuple[float, float, float]:
    L, a, b = lab
    l_ = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
        -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
        -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_,
    )


def oklab_to_hex(lab: tuple[float, float, float]) -> str:
    r, g, b = _oklab_to_linear(lab)
    return _hex((_from_linear(r) * 255, _from_linear(g) * 255, _from_linear(b) * 255))


def oklch_to_hex(L: float, C: float, h: float) -> str:
    """An OKLCH colour as #rrggbb, reducing chroma until it fits sRGB (as browsers map out-of-gamut colours)."""
    for _ in range(60):
        lab = (L, C * math.cos(math.radians(h)), C * math.sin(math.radians(h)))
        if all(-0.0005 <= c <= 1.0005 for c in _oklab_to_linear(lab)):
            return oklab_to_hex(lab)
        C *= 0.95
    return oklab_to_hex((L, 0.0, 0.0))


def hex_to_oklch(hex_colour: str) -> tuple[float, float, float]:
    L, a, b = hex_to_oklab(hex_colour)
    return L, math.hypot(a, b), math.degrees(math.atan2(b, a)) % 360


def mix_oklab(a: str, b: str, t: float) -> str:
    """color-mix(in oklab, a, b t): the colour t of the way from a to b."""
    l1, a1, b1 = hex_to_oklab(a)
    l2, a2, b2 = hex_to_oklab(b)
    return oklab_to_hex((l1 + (l2 - l1) * t, a1 + (a2 - a1) * t, b1 + (b2 - b1) * t))


# Fixed Aurora neutrals the accent pairs are checked against (the token values in app.css as hex).
LIGHT_SURFACE = "#ffffff"
LIGHT_BG = oklch_to_hex(0.985, 0.005, 300)
DARK_SURFACE = oklch_to_hex(0.225, 0.04, 295)
DARK_BG = oklch_to_hex(0.185, 0.035, 295)
DARK_RAIL = oklch_to_hex(0.165, 0.03, 295)
LIGHT_INK_TARGET = oklch_to_hex(0.2, 0.05, 293)   # what light shades darken toward
DARK_ON_ACCENT = oklch_to_hex(0.22, 0.06, 293)    # text on the dark accent
NEAR_WHITE = oklch_to_hex(0.98, 0.0, 0)


def accent_tokens(primary: str) -> dict[str, tuple[str, str]]:
    """The accent shades derived from the brand colour: {token: (light, dark)}, every value #rrggbb.

    Light: the accent is the brand itself (contrast_problems() already requires white text on it at
    4.5:1); ink, hover and tints follow the Aurora token rules, then ink is darkened if needed so it
    reads at 4.5:1 on the strongest tint. Dark: the brand at oklch lightness 0.80 with 60% of its
    chroma, lightened if needed until it reads at 4.5:1 as text on the dark surface and on its own
    strongest tint and carries the dark text on the accent at 4.5:1.
    """
    p = _safe_colour(primary, NEUTRAL_PRIMARY)
    black, white = "#000000", "#ffffff"
    # light theme
    tint_l = mix_oklab(LIGHT_SURFACE, p, 0.11)
    tint_strong_l = mix_oklab(LIGHT_SURFACE, p, 0.18)
    ink_l = mix_oklab(p, LIGHT_INK_TARGET, 0.22)
    ink_l = _ensure_contrast(ink_l, tint_strong_l, MIN_CONTRAST, black)
    hover_l = _ensure_contrast(mix_oklab(p, LIGHT_INK_TARGET, 0.14), white, MIN_CONTRAST, black)
    # dark theme
    L, C, h = hex_to_oklch(p)
    accent_d = oklch_to_hex(0.80, C * 0.6, h)
    for step in range(51):
        candidate = _mix(accent_d, white, step / 50)
        tint_d = mix_oklab(DARK_SURFACE, candidate, 0.20)
        tint_strong_d = mix_oklab(DARK_SURFACE, candidate, 0.30)
        if (contrast_ratio(candidate, DARK_SURFACE) >= MIN_CONTRAST
                and contrast_ratio(candidate, tint_strong_d) >= MIN_CONTRAST
                and contrast_ratio(DARK_ON_ACCENT, candidate) >= MIN_CONTRAST):
            accent_d = candidate
            break
    else:
        accent_d = white
        tint_d = mix_oklab(DARK_SURFACE, white, 0.20)
        tint_strong_d = mix_oklab(DARK_SURFACE, white, 0.30)
    hover_d = mix_oklab(accent_d, NEAR_WHITE, 0.14)
    return {
        "--accent": (p, accent_d),
        "--accent-hover": (hover_l, hover_d),
        "--accent-ink": (ink_l, accent_d),
        "--accent-tint": (tint_l, tint_d),
        "--accent-tint-strong": (tint_strong_l, tint_strong_d),
        "--on-accent": (white, DARK_ON_ACCENT),
    }


def tokens(branding: Branding) -> dict[str, dict[str, str]]:
    """The accent custom properties for a branding: {"light": {...}, "dark": {...}}, plus the shared ones.

    "light" also carries the token that does not change with the theme (--brand).
    tests/test_branding_foundation.py checks every text pair over random palettes in both themes.
    """
    p = _safe_colour(branding.primary, NEUTRAL_PRIMARY)
    pairs = accent_tokens(p)
    light = {"--brand": p, **{k: v[0] for k, v in pairs.items()}}
    dark = {k: v[1] for k, v in pairs.items()}
    return {"light": light, "dark": dark}


def _safe_colour(value: Any, default: str) -> str:
    """A stored colour re-checked before it goes into CSS; the default if it is not #rrggbb."""
    if isinstance(value, str) and HEX_RE.fullmatch(value):
        return value.lower()
    return default


def stylesheet(branding: Branding) -> str:
    """The generated /branding.css: the accent custom properties as light-dark() pairs."""
    toks = tokens(branding)
    out = ["/* Generated from the branding settings. Custom properties only. */"]

    # One block: light-dark() follows color-scheme, which app.css sets from the system or html[data-theme].
    values = {}
    for key, light in toks["light"].items():
        dark = toks["dark"].get(key)
        values[key] = f"light-dark({light}, {dark})" if dark else light
    body = "\n".join(f"  {k}: {v};" for k, v in values.items())
    out.append(f":root {{\n{body}\n}}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------- text
def clean_text(value: str | None, field_name: str) -> str:
    """Trim and check a text field's length and characters; raises BrandingError."""
    label = TEXT_LABELS[field_name]
    low, high = TEXT_LIMITS[field_name]
    text = (value or "").strip()
    if field_name == "login_message":
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        bad = _CONTROL_RE.search(text) or "\t" in text
    else:
        bad = _CONTROL_RE.search(text) or any(c in text for c in "\t\r\n")
    if bad:
        raise BrandingError(f"{label} contains characters that are not allowed.")
    if len(text) < low:
        raise BrandingError(f"{label} is required.")
    if len(text) > high:
        raise BrandingError(f"{label} must be at most {high} characters (it has {len(text)}).")
    return text


# ---------------------------------------------------------------------------- files
def branding_dir(settings: Settings, create: bool = False) -> Path:
    """DATA_DIR/branding. With create=True it is made 0700; raises BrandingError if it is unsafe."""
    path = settings.resolved_data_dir() / "branding"
    if path.is_symlink():
        raise BrandingError("The branding folder is a symbolic link; refusing to use it.")
    if create:
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise BrandingError(f"Could not create the branding folder ({exc.strerror}). Check DATA_DIR.") from exc
    if path.exists():
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BrandingError("The branding folder must be a directory owned by the app and private (mode 0700).")
    return path


def file_path(settings: Settings, name: str) -> Path | None:
    """Path of a stored file if the name is well formed and the file is a regular file; else None."""
    if not isinstance(name, str) or not FILE_NAME_RE.fullmatch(name):
        return None
    try:
        path = branding_dir(settings) / name
        info = path.lstat()
    except (BrandingError, OSError):
        return None
    return path if stat.S_ISREG(info.st_mode) else None


def _svg_problem(data: bytes) -> str | None:
    """None if `data` is an acceptable SVG; else the reason it is not."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "is not a PNG, WebP or UTF-8 SVG image"
    text = text.removeprefix("\ufeff")
    if "\x00" in text:
        return "is not a PNG, WebP or UTF-8 SVG image"
    lowered = text.lower()
    if "<!doctype" in lowered or "<!entity" in lowered:
        return "is an SVG with a DOCTYPE or ENTITY declaration, which is not accepted (remove the <!DOCTYPE ...> line)"
    rest = text.lstrip()
    match = _XML_DECL_RE.match(rest)
    if match:
        rest = rest[match.end():].lstrip()
    while rest.startswith("<!--"):
        end = rest.find("-->")
        if end < 0:
            return "is not a valid SVG image"
        rest = rest[end + 3:].lstrip()
    if not re.match(r"<svg[\s>/]", rest):
        return "is not a PNG, WebP or SVG image (an SVG must start with an <svg> element)"
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "is not a valid SVG image (it is not well-formed XML)"
    if root.tag != _SVG_NS_ROOT:
        return 'is not a valid SVG image (the <svg> element needs xmlns="http://www.w3.org/2000/svg")'
    return None


def sniff(data: bytes, field_name: str) -> str:
    """The file type ('png', 'webp' or 'svg') for an upload to `field_name`, judged by content only.

    Raises BrandingError for an empty, oversized or wrong-type file.
    """
    label = FILE_LABELS[field_name]
    cap = SIZE_CAPS[field_name]
    if not data:
        raise BrandingError(f"{label}: the file is empty.")
    if len(data) > cap:
        raise BrandingError(f"{label}: the file is larger than {cap // 1024} KB.")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    problem = _svg_problem(data)
    if problem:
        raise BrandingError(f"{label}: the file {problem}.")
    return "svg"


def _write_file(settings: Settings, data: bytes, ext: str) -> str:
    """Store bytes under a new random name in the branding folder (0600); returns the name."""
    directory = branding_dir(settings, create=True)
    name = f"{secrets.token_hex(16)}.{ext}"
    try:
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except OSError as exc:
        raise BrandingError(f"Could not save the file ({exc.strerror}). Check that DATA_DIR is writable.") from exc
    return name


# #139 (3.12.0): a replaced file is kept this long after it stopped being used, so a page rendered just before the
# save still loads its logo. The time each file was first found unused is kept beside the files, in RETIRED_FILE.
PRUNE_GRACE = timedelta(hours=1)
RETIRED_FILE = "retired.json"


def _read_retired(directory: Path) -> dict[str, float]:
    try:
        raw = json.loads((directory / RETIRED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: float(v) for k, v in raw.items()
            if isinstance(k, str) and FILE_NAME_RE.fullmatch(k) and isinstance(v, (int, float))}


def _write_retired(directory: Path, retired: dict[str, float]) -> None:
    path = directory / RETIRED_FILE
    try:
        if not retired:
            path.unlink(missing_ok=True)
            return
        temp = directory / f".{RETIRED_FILE}.{os.getpid()}"
        temp.write_text(json.dumps(retired, sort_keys=True), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        log.warning("could not record retired branding files")


def prune_files(db: Session, settings: Settings, now: datetime | None = None) -> int:
    """Delete stored files the saved branding has not used for PRUNE_GRACE (call after commit). A file found unused
    for the first time is only noted; a later prune (the next save or reset) deletes it once the grace has passed.
    Returns how many were deleted."""
    try:
        directory = branding_dir(settings)
    except BrandingError:
        return 0
    if not directory.is_dir():
        return 0
    stamp = (now or datetime.now(timezone.utc)).timestamp()
    keep = load(db, settings, check_files=False).stored_files()
    before = _read_retired(directory)
    retired: dict[str, float] = {}
    removed = 0
    for entry in directory.iterdir():
        if not FILE_NAME_RE.fullmatch(entry.name) or entry.name in keep or not (entry.is_symlink() or entry.is_file()):
            continue
        since = before.get(entry.name, stamp)
        if stamp - since < PRUNE_GRACE.total_seconds():
            retired[entry.name] = since
            continue
        try:
            entry.unlink()
            removed += 1
        except OSError:
            retired[entry.name] = since
            log.warning("could not delete old branding file %s", entry.name)
    if retired != before:
        _write_retired(directory, retired)
    return removed


# ---------------------------------------------------------------------------- load and save
def _from_stored(raw: Any, settings: Settings, check_files: bool) -> Branding:
    """A Branding from a stored dict, falling back per field to the default for anything invalid."""
    raw = raw if isinstance(raw, dict) else {}
    values: dict[str, Any] = {}
    # Only the kept fields are read: product_name, footer_text, secondary, tertiary and the font fields stored by
    # earlier versions are ignored (3.5.0, #417), whatever they hold.
    for name in TEXT_LIMITS:
        try:
            values[name] = clean_text(raw.get(name) if isinstance(raw.get(name), str) else "", name)
        except BrandingError:
            pass
    for name in COLOUR_FIELDS:
        try:
            values[name] = normalise_colour(raw.get(name) if isinstance(raw.get(name), str) else "")
        except BrandingError:
            pass

    def stored_ok(value: Any, allowed: tuple[str, ...]) -> bool:
        if not isinstance(value, str) or not FILE_NAME_RE.fullmatch(value) or _ext(value) not in allowed:
            return False
        return not check_files or file_path(settings, value) is not None

    for name in IMAGE_FIELDS:
        value = raw.get(name)
        values[name] = value if stored_ok(value, IMAGE_TYPES) else None
    return replace(DEFAULTS, **values)


def load(db: Session, settings: Settings, check_files: bool = True) -> Branding:
    """The saved branding (invalid stored values fall back to defaults; removed fields are ignored)."""
    return _from_stored(app_settings.get(db, SETTING_KEY), settings, check_files)


def for_request(request: Request) -> Branding:
    """load() once per request, cached on request.state. Never raises: a database error gives the defaults."""
    cached = getattr(request.state, "branding", None)
    if isinstance(cached, Branding):
        return cached
    settings = request.app.state.settings
    db = getattr(request.state, "db", None)
    try:
        branding = load(db, settings) if db is not None else _from_stored(None, settings, False)
    except SQLAlchemyError:
        log.warning("branding: could not read settings; using defaults", exc_info=True)
        if db is not None:
            db.rollback()
        branding = _from_stored(None, settings, False)
    request.state.branding = branding
    return branding


def _to_stored(branding: Branding) -> dict[str, Any]:
    return asdict(branding)


def save(db: Session, branding: Branding, actor: str, summary: str = "Branding changed") -> bool:
    """Store a validated Branding (audited, flushed). The caller commits, then calls prune_files()."""
    return app_settings.set(db, SETTING_KEY, _to_stored(branding), actor, summary)


def reset(db: Session, actor: str) -> bool:
    """Back to the Assizio defaults (audited, flushed). The caller commits, then calls prune_files()."""
    return app_settings.set(db, SETTING_KEY, None, actor, "Branding reset to the Assizio defaults")


def _validate_values(values: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """Text and colour fields from the form; appends messages to `errors`, returns the clean values."""
    clean: dict[str, Any] = {}
    for name in TEXT_LIMITS:
        raw = values.get(name, "")
        try:
            clean[name] = clean_text(raw if isinstance(raw, str) else "", name)
        except BrandingError as exc:
            errors.append(str(exc))
    for name in COLOUR_FIELDS:
        raw = values.get(name, "")
        try:
            clean[name] = normalise_colour(raw if isinstance(raw, str) else "", COLOUR_LABELS[name])
        except BrandingError as exc:
            errors.append(str(exc))
    if all(name in clean for name in COLOUR_FIELDS):
        errors.extend(contrast_problems(clean["primary"]))
    return clean


def _truthy(value: str | None) -> bool:
    """Checkbox parsing through services.assets.form_bool ('on', '1', 'true', 'yes' are ticked)."""
    from app.register.services.assets import form_bool

    return form_bool(value)


def apply_form(
    db: Session,
    settings: Settings,
    form: dict[str, str],
    uploads: dict[str, bytes],
    actor: str,
) -> list[str]:
    """Validate the admin branding form and save it. Returns error messages; [] means saved (flushed).

    form: organisation_name, login_message, primary, and remove_logo_light / remove_logo_dark /
    remove_favicon ticks. Any other field (a product name, fonts, a footer) is ignored.
    uploads: bytes by field name (logo_light, logo_dark, favicon); an empty value means no file
    chosen. Nothing is written unless every check passes.
    The caller commits, then calls prune_files() to delete replaced files.
    """
    current = load(db, settings)
    errors: list[str] = []
    clean = _validate_values(form, errors)
    pending: dict[str, tuple[bytes, str]] = {}
    for name in IMAGE_FIELDS:
        data = uploads.get(name) or b""
        if not data:
            continue
        try:
            pending[name] = (data, sniff(data, name))
        except BrandingError as exc:
            errors.append(str(exc))
    for name in IMAGE_FIELDS:
        remove = _truthy(form.get(f"remove_{name}"))
        if remove and (uploads.get(name) or b""):
            errors.append(f"{FILE_LABELS[name]}: choose a new file or tick Remove, not both.")
        elif name not in pending:
            clean[name] = None if remove else getattr(current, name)
    if errors:
        return errors
    try:
        for name, (data, ext) in pending.items():
            clean[name] = _write_file(settings, data, ext)
    except BrandingError as exc:
        return [str(exc)]
    save(db, Branding(**clean), actor)
    return []


def field_names() -> tuple[str, ...]:
    """Every Branding field, in declaration order."""
    return tuple(f.name for f in fields(Branding))
