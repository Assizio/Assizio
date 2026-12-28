"""Seeded displays using the shared template and helpers without an application session."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.constants import RATING_LABELS
from app.data_display import register_data_displays

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
APP = ROOT / "app"
NOW = datetime(2026, 12, 13, 9, 20, tzinfo=UTC)
CUTOFF = NOW - timedelta(minutes=5)
QUERY = "company=7&tag=2&tag=5&at=2026-12-13T09%3A20%3A00Z"
MISSING = "/c4/missing?" + QUERY
CHECKED = "/c4/checked?" + QUERY
REVIEW = "/c4/partial?" + QUERY
FOLLOW_UP = "/c4/follow-up?" + QUERY
LONG_NAME = ("devices requiring follow-up after the last successful import for the "
             "North and South regional service groups")
RESULTS = {MISSING: (), CHECKED: range(1, 12501), REVIEW: (41,), FOLLOW_UP: (2, 9, 17)}
VENDORS = {
    "defender": "Microsoft Defender", "intune": "Microsoft Intune",
    "configmgr": "Microsoft Configuration Manager", "azure": "Microsoft Azure",
    "tenable": "Tenable", "vcenter": "VMware vCenter", "snow": "Snow", "unmapped": "Example source",
}


def environment():
    env = Environment(loader=FileSystemLoader([APP / "templates", HERE]),
                      autoescape=True, undefined=StrictUndefined)
    env.globals.update(RATING_LABELS=RATING_LABELS, static_url=lambda path: "/static/" + path)
    register_data_displays(env)
    return env


def gallery(theme="light", density="comfortable", permitted=True):
    return environment().get_template("gallery.html").render(
        theme=theme, density=density, permitted=permitted, display_now=NOW,
        last_success=CUTOFF, attempt=NOW - timedelta(minutes=2),
        outside=CUTOFF - timedelta(microseconds=1), warning=NOW - timedelta(minutes=4),
        results_href=MISSING, checked_href=CHECKED, review_href=REVIEW, vendors=VENDORS,
        follow_up=FOLLOW_UP, long_name=LONG_NAME,
    )
