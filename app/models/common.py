"""Time helpers shared by every models module."""

from __future__ import annotations

from datetime import date, datetime, timezone


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # stored naive UTC


def today_utc() -> date:
    """Today's date in UTC (2.12.0 review fix): every page, export and API answer uses the same day,
    whatever the host's time zone, as the stored timestamps do."""
    return utcnow().date()
