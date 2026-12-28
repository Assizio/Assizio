"""Field-level source provenance for Asset Details rails (DDR-031, #963).

Reads existing ``Asset.attributes["field_sources"]``, ``Asset.attributes["owner_from_directory"]``,
``Asset.source``, and ``SourceRecord`` timestamps/match methods (no schema migration required).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app import constants
from app.connectors.services import sightings
from app.models import Asset, SourceRecord, utcnow

_EXTRA_SOURCE_LABELS: dict[str, str] = {
    "manual": "Manual edit",
    "csv": "CSV import",
    "dell_warranty": "Dell warranty",
    "lenovo_warranty": "Lenovo warranty",
    "hp_warranty": "HP warranty",
    "entra": "Microsoft Entra",
    "directory": "Microsoft Entra",
}

_CONNECTOR_OWNED_DEFAULTS = (
    "hostname",
    "serial_number",
    "os_name",
    "manufacturer",
    "model",
    "ip_addresses",
    "mac_addresses",
)


def _source_label(source: str) -> str:
    return sightings.TOOL_LABELS.get(source) or _EXTRA_SOURCE_LABELS.get(source) or source.replace("_", " ").title()


def _relative_age(when: datetime | None, now: datetime) -> str:
    if when is None:
        return ""
    delta_secs = max(0, int((now - when).total_seconds()))
    if delta_secs < 60:
        return "just now"
    mins = delta_secs // 60
    if mins < 60:
        return f"{mins}m ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 30:
        return f"{days}d ago"
    return when.strftime("%-d %b %Y")


def build_asset_provenance(
    asset: Asset,
    records: list[SourceRecord] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Return quiet per-field provenance labels and hover details for an asset's Details rail."""
    now = now or utcnow()
    attrs = asset.attributes or {}
    field_sources: dict[str, str] = dict(attrs.get("field_sources") or {})
    latest_by_source: dict[str, SourceRecord] = {}
    for rec in records or ():
        prev = latest_by_source.get(rec.source)
        rec_ts = rec.last_seen or rec.synced_at
        prev_ts = (prev.last_seen or prev.synced_at) if prev is not None else None
        if prev is None or (rec_ts is not None and (prev_ts is None or rec_ts > prev_ts)):
            latest_by_source[rec.source] = rec

    def _entry(source_key: str) -> dict[str, Any]:
        if source_key == "manual":
            updated = asset.updated_at.strftime("%d %b %Y, %H:%M UTC") if asset.updated_at else ""
            detail = "Manual edit · pinned against automatic overwrite" + (f" · updated {updated}" if updated else "")
            return {"short": "Manual edit · pinned", "detail": detail, "pinned": True, "source": "manual"}
        label = _source_label(source_key)
        rec = latest_by_source.get(source_key)
        when = (rec.last_seen or rec.synced_at) if rec is not None else asset.last_seen
        age = _relative_age(when, now)
        short = f"{label} · {age}" if age else label
        detail_parts = [f"Source: {label}"]
        if when is not None:
            detail_parts.append(f"Synced {when.strftime('%d %b %Y, %H:%M UTC')}")
        if rec is not None and rec.matched_on:
            matched_label = constants.MATCHED_ON_LABELS.get(rec.matched_on, rec.matched_on)
            detail_parts.append(f"Matched on {matched_label}")
        return {"short": short, "detail": " · ".join(detail_parts), "pinned": False, "source": source_key}

    out: dict[str, dict[str, Any]] = {}

    # 1. Explicit per-field sources recorded by reconcile / edit / warranty lookup.
    for field, source_key in field_sources.items():
        if not source_key:
            continue
        out[field] = _entry(str(source_key))

    # 2. Owner provenance from directory sync or manual pin.
    if "owner_id" in out and "owner" not in out:
        out["owner"] = out["owner_id"]
    elif "owner" not in out and attrs.get("owner_from_directory") and asset.owner_id:
        out["owner"] = _entry("entra")

    # 3. Fallback connector provenance for populated technical fields when Asset.source is a connector.
    if asset.source and asset.source not in ("manual", "csv"):
        for field in _CONNECTOR_OWNED_DEFAULTS:
            if field in out:
                continue
            val = getattr(asset, field, None)
            if val:
                out[field] = _entry(asset.source)

    return out
