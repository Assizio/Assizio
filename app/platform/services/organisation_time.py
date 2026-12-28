"""One calendar per managed register. Database timestamps remain naive UTC."""
import os
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.models import utcnow


def zone() -> ZoneInfo:
    return ZoneInfo(os.environ.get("ASSIZIO_TIME_ZONE", "Europe/London"))


def local_date(now: datetime | None = None) -> date:
    return (now or utcnow()).replace(tzinfo=UTC).astimezone(zone()).date()


def catch_up() -> timedelta:
    minutes = int(os.environ.get("ASSIZIO_CATCH_UP_MINUTES", "120"))
    if not 0 <= minutes <= 720:
        raise ValueError("ASSIZIO_CATCH_UP_MINUTES must be between 0 and 720")
    return timedelta(minutes=minutes)
