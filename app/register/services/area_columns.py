"""The columns each asset area leaves out of its page (2.51.0 or later, Task X3; docs/PEOPLE-AREAS-SPEC.md call 10).

An area page is the All assets list with the area's categories and its own default columns. Hardware shows every
column; the other areas leave out the columns that do not apply to what they hold. The names are the classes of the
asset list's columns without the ``c-`` prefix (assets_list.html), so a column goes with its header and its cells.
"""
from __future__ import annotations

HIDDEN: dict[str, frozenset[str]] = {
    "hardware": frozenset(),
    "software": frozenset({"warranty", "tools", "health"}),
    "cloud": frozenset({"warranty", "tools", "health"}),
    "identities": frozenset({"warranty", "tools", "health"}),
    "data": frozenset({"warranty", "tools", "health"}),
    "other": frozenset({"tools", "health"}),
}


def hidden_for(area: str | None) -> frozenset[str]:
    """The columns an area's page leaves out: none for All assets (area None) or for an unknown area."""
    return HIDDEN.get(area or "", frozenset())
