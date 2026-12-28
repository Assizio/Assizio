"""Built-in list of common IT and security vendors, used to pre-fill supplier details.

The list lives in app/data/vendors.json and is read once. It works offline: nothing is
fetched at run time. Every entry was checked when the list was compiled (see the
"checked" date in the file); suppliers' details change, so a person confirms the
pre-filled values before saving.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DATA_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "vendors.json"
PUBLIC_FIELDS = ("key", "name", "website", "privacy_url", "trust_url", "country", "certifications", "description")


@lru_cache(maxsize=1)
def _load() -> dict[str, dict]:
    if not DATA_FILE.exists():
        return {}
    raw = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    entries = {}
    for item in raw.get("vendors", []):
        key = str(item.get("key") or "").strip()
        if key:
            entries[key] = {field: item.get(field) for field in (*PUBLIC_FIELDS, "aliases")}
    return entries


def checked_on() -> str | None:
    """The date the list was last checked, from the data file."""
    if not DATA_FILE.exists():
        return None
    return json.loads(DATA_FILE.read_text(encoding="utf-8")).get("checked")


def get(key: str) -> dict | None:
    """One catalogue entry (public fields only), or None."""
    entry = _load().get(key)
    return {field: entry.get(field) for field in PUBLIC_FIELDS} if entry else None


def search(query: str, limit: int = 8) -> list[dict]:
    """Entries whose name or alias matches ``query``: prefix matches first, then substring matches."""
    needle = query.strip().lower()
    if len(needle) < 2:
        return []
    prefix, contains = [], []
    for entry in _load().values():
        names = [entry["name"], *(entry.get("aliases") or [])]
        lowered = [n.lower() for n in names if n]
        if any(n.startswith(needle) for n in lowered):
            prefix.append(entry)
        elif any(needle in n for n in lowered):
            contains.append(entry)
    ranked = sorted(prefix, key=lambda e: e["name"].lower()) + sorted(contains, key=lambda e: e["name"].lower())
    return [{field: e.get(field) for field in PUBLIC_FIELDS} for e in ranked[:limit]]
