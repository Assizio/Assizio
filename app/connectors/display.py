"""Shared connector labels and marks. Safe to load without routes or a database."""

from collections.abc import Iterator, Mapping
from functools import cache
from pathlib import Path
from types import MappingProxyType

IMPORT_LABELS = MappingProxyType({
    "current": "Current", "delayed": "Delayed", "failed": "Failed", "partial": "Partial",
    "running": "Running", "never": "Never run", "unknown": "Unknown"
})

# Two-letter tile fallbacks for connectors without a mark.
CONNECTOR_TILES = MappingProxyType({
    "defender": "DF", "intune": "IN", "tenable": "TN", "snow": "SN", "vcenter": "VC",
    "configmgr": "CM", "azure": "AZ", "aws": "AW", "okta": "OK", "google_workspace": "GW",
    "jamf": "JP", "fleetdm": "FL", "crowdstrike": "CS",
})

# DDR-001, #171 and #1001. Every connector uses the register's own sprite icon: no vendor logo ships without the
# owner's written permission. Microsoft products keep theirs even if a brand file is present. See docs/design-decisions/DDR-001.md.
MICROSOFT_KINDS = ("defender", "intune", "configmgr", "azure")
CONNECTOR_ICONS = MappingProxyType({
    "defender": "shield", "intune": "phone", "configmgr": "desktop", "azure": "cloud", "aws": "cloud",
    "okta": "cloud", "google_workspace": "cloud", "jamf": "desktop", "fleetdm": "desktop", "crowdstrike": "shield",
    "tenable": "network", "snow": "licence", "vcenter": "vm"
})


@cache
def _marks(folders: tuple[tuple[str, Path], ...]) -> dict[str, str]:
    return {
        kind: f"/static/{mount}/brands/{kind}.svg" for mount, folder in folders for kind in CONNECTOR_TILES
        if kind not in MICROSOFT_KINDS and kind in ("tenable", "vcenter", "snow")
        and (folder / "brands" / f"{kind}.svg").is_file()
    }


class _Logos(Mapping[str, str]):
    """Vendor marks ship with the paid connectors that need them (#1007). Core alone has none and shows the tile.

    Read on use, never on import: finding the extensions imports ee, which may itself be importing this module.
    """

    def _found(self) -> dict[str, str]:
        from app.platform import extensions

        return _marks(tuple(extensions.load().static_dirs()))

    def __getitem__(self, kind: str) -> str:
        return self._found()[kind]

    def __iter__(self) -> Iterator[str]:
        return iter(self._found())

    def __len__(self) -> int:
        return len(self._found())


CONNECTOR_LOGOS = _Logos()
