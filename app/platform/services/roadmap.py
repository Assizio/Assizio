"""The roadmap in the register (2.35.0, FINAL; docs/WHATS-NEW-SPEC.md, docs/ROADMAP-LOGO-SPEC.md): what is coming,
from a snapshot.

app/data/roadmap.json is written at release time by dev/roadmap_snapshot.py from the GitHub issues labelled
customer-visible, and ships with the release: the app never calls GitHub and holds no token. ``parse`` accepts only
the keys and values the page shows (an allow-list): anything else refuses the whole file, so a snapshot that picked
up more than it should can never reach the page. From 2.49.0 only Next and Planned items are shown (Considering is
left off), so a file holding a Considering item is refused too.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

log = logging.getLogger(__name__)

DATA = Path(__file__).resolve().parents[2] / "data" / "roadmap.json"
STATUSES = ("Next", "Planned")  # the order items are listed in within a phase (2.49.0: Considering left off)
TOP_KEYS = frozenset({"taken_on", "phases"})
PHASE_KEYS = frozenset({"number", "name", "items"})
ITEM_KEYS = frozenset({"title", "status", "wording"})
HOSTING_PHASE = 1  # the theme about the hosted service (PHASE_NAMES in dev/roadmap_snapshot.py)
MAX_TITLE = 200
MAX_NAME = 100
MAX_PARAGRAPHS = 6
MAX_PARAGRAPH = 1000
MAX_ITEMS = 200
MAX_PHASES = 20


class RoadmapError(ValueError):
    """The snapshot has a key, value or size the page does not accept."""


@dataclass(frozen=True)
class Item:
    title: str
    status: str
    wording: tuple[str, ...]

    @property
    def badge(self) -> str:
        """The CSS class of the status badge: status-next or status-planned (not plain "next", which the help
        pages' Next links already use)."""
        return "status-" + self.status.lower()


@dataclass(frozen=True)
class Phase:
    number: int
    name: str
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Roadmap:
    taken_on: date
    phases: tuple[Phase, ...]

    @property
    def counts(self) -> dict[str, int]:
        """Items per status, in STATUSES order."""
        counts = {status: 0 for status in STATUSES}
        for phase in self.phases:
            for item in phase.items:
                counts[item.status] += 1
        return counts

    @property
    def empty(self) -> bool:
        return not any(phase.items for phase in self.phases)


def without_hosting(data: Roadmap) -> Roadmap:
    """The roadmap for a register we do not host (#1006): the hosted service's own theme is left off."""
    return replace(data, phases=tuple(phase for phase in data.phases if phase.number != HOSTING_PHASE))


def _keys(raw: object, allowed: frozenset[str], where: str) -> dict:
    if not isinstance(raw, dict):
        raise RoadmapError(f"{where} must be an object")
    if set(raw) != allowed:
        raise RoadmapError(f"{where} must have exactly the keys {sorted(allowed)}")
    return raw


def _text(value: object, cap: int, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RoadmapError(f"{where} must be some text")
    if len(value) > cap:
        raise RoadmapError(f"{where} is longer than {cap} characters")
    return " ".join(value.split())


def parse(data: object) -> Roadmap:
    """The roadmap the page shows. Raises RoadmapError on anything outside the allow-list."""
    top = _keys(data, TOP_KEYS, "the snapshot")
    try:
        ok = isinstance(top["taken_on"], str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", top["taken_on"], re.ASCII)
        taken_on = date.fromisoformat(top["taken_on"]) if ok else None
    except ValueError:
        taken_on = None
    if taken_on is None:
        raise RoadmapError("taken_on must be a date such as 2026-12-02")
    if not isinstance(top["phases"], list) or len(top["phases"]) > MAX_PHASES:
        raise RoadmapError(f"phases must be a list of at most {MAX_PHASES}")
    phases, total, numbers = [], 0, set()
    for n, raw_phase in enumerate(top["phases"], 1):
        raw = _keys(raw_phase, PHASE_KEYS, f"phase {n}")
        number = raw["number"]
        if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= 99 or number in numbers:
            raise RoadmapError(f"phase {n} needs its own number from 1 to 99")
        numbers.add(number)
        name = _text(raw["name"], MAX_NAME, f"phase {number} name")
        if not isinstance(raw["items"], list):
            raise RoadmapError(f"phase {number} items must be a list")
        items = []
        for m, raw_item in enumerate(raw["items"], 1):
            item = _keys(raw_item, ITEM_KEYS, f"phase {number} item {m}")
            if item["status"] not in STATUSES:
                raise RoadmapError(f"phase {number} item {m} has a status outside {', '.join(STATUSES)}")
            wording = item["wording"]
            if not isinstance(wording, list) or len(wording) > MAX_PARAGRAPHS:
                raise RoadmapError(f"phase {number} item {m} wording must be a list of at most {MAX_PARAGRAPHS}")
            items.append(Item(_text(item["title"], MAX_TITLE, f"phase {number} item {m} title"), item["status"],
                              tuple(_text(p, MAX_PARAGRAPH, f"phase {number} item {m} wording") for p in wording)))
        total += len(items)
        if total > MAX_ITEMS:
            raise RoadmapError(f"the snapshot holds more than {MAX_ITEMS} items")
        phases.append(Phase(number, name, tuple(items)))
    return Roadmap(taken_on, tuple(phases))


def load(path: Path | None = None) -> tuple[Roadmap | None, str]:
    """(roadmap, problem). A file that cannot be read or is refused gives (None, a short problem) and is logged."""
    path = path or DATA
    try:
        return parse(json.loads(path.read_text(encoding="utf-8"))), ""
    except (OSError, ValueError) as exc:
        log.error("the roadmap could not be read from %s: %s", path, exc)
        return None, "The roadmap could not be read."
