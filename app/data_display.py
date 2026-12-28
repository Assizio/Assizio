"""Formatting and Jinja registration for the shared data displays (DDR-005)."""

import re
from datetime import UTC, date, datetime, timedelta

from jinja2 import Environment

from app.connectors import display

_MONTHS = ("January", "February", "March", "April", "May", "June",
           "July", "August", "September", "October", "November", "December")


def register_data_displays(env: Environment) -> None:
    """Keep display_now in the caller's render context, never in a cached environment."""
    env.globals.update(
        IMPORT_LABELS=display.IMPORT_LABELS,
        MICROSOFT_KINDS=display.MICROSOFT_KINDS,
        CONNECTOR_ICONS=display.CONNECTOR_ICONS,
        CONNECTOR_LOGOS=display.CONNECTOR_LOGOS,
        import_key=import_key,
        display_time=display_time,
        display_count=display_count,
        count_name=count_name,
        data_destination=destination,
    )


def import_key(status: str | None) -> str:
    """Reject prose. A new machine key must remain neutral until reviewed."""
    if status is None:
        return "unknown"
    if not isinstance(status, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", status):
        raise ValueError("Expected an import state key")
    return status


def _utc(value: datetime) -> datetime:
    # Assizio stores naive UTC. Never interpret a naive instant as local time.
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _relative(delta: timedelta) -> str:
    seconds = abs(delta) // timedelta(seconds=1)
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if seconds >= size:
            count = seconds // size
            phrase = f"{count:,} {unit}" + ("s" if count != 1 else "")
            return f"{phrase} ago" if delta.days >= 0 else f"in {phrase}"
    return "Now"


def display_time(dt: date | None, style: str, reference: datetime | None) -> tuple[str, str, str | None] | None:
    """Return (machine, summary, detail). The caller decides freshness independently."""
    if style not in ("concise", "relative"):
        raise ValueError("Unknown timestamp style")
    if dt is None:
        return None
    if isinstance(dt, datetime):
        dt = _utc(dt)
    elif not isinstance(dt, date):
        raise ValueError("Expected a date or datetime")
    month = _MONTHS[dt.month - 1]
    short = f"{dt.day} {month[:3]} {dt.year:04}"
    if not isinstance(dt, datetime):
        return dt.isoformat(), short, None
    detail = f"{dt.day} {month} {dt.year:04}, {dt:%H:%M:%S} UTC"
    if style == "relative" and isinstance(reference, datetime):
        label = _relative(_utc(reference) - dt)
    else:
        label = f"{short}, {dt:%H:%M}"
    return dt.isoformat() + "Z", label, detail


def display_count(n: int | None) -> str:
    if n is None:
        return "Unavailable"
    if type(n) is not int or n < 0:
        raise ValueError("Expected a non-negative count")
    return f"{n:,}"


def destination(href: str | None, label: str) -> str | None:
    """Only accept server-built local paths, preserving the original query pairs."""
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Missing subject")
    if href is not None and (
        not isinstance(href, str) or not href.startswith("/") or href.startswith("//")
        or "\\" in href or re.search(r"[\s\x00-\x1f\x7f]", href)
    ):
        raise ValueError("Expected a local destination")
    return href


def count_name(n: int, label: str) -> str:
    """Accept a subject or a full name with the same count. Keep the visible count in the name."""
    number = display_count(n)
    label = label.strip()
    prefix, _, subject = label.partition(" ")
    if re.fullmatch(r"[\d,]+", prefix):
        if prefix not in (number, str(n)) or not subject.strip():
            raise ValueError("Expected the same count and a subject")
        label = subject.strip()
    return f"{number} {label}"
