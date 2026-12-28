"""Category icons on the asset list (2.40.0, FINAL; docs/SIDE-PANELS-SPEC.md, design calls 16 to 18).

- A category's icon is a key from ICONS, a fixed list in code. Every save checks the key with clean_icon(), so an
  upload, a path or free text can never be stored. The key only ever becomes a sprite fragment through ICONS.
- A stored key that is not in the list (a database edited by hand) shows the tag icon.
- Subtype icons apply only to the built-in Hardware category, matched on the subtype trimmed, with runs of spaces
  made single and compared without case. Anything else shows the category's icon.
- One ink colour for every icon (3 Dec 2026): nothing here carries a colour.
"""
from __future__ import annotations

import re

DEFAULT = "tag"

# key -> (label shown on the category form, sprite symbol id). Order is the order of the choice on the form.
ICONS: dict[str, tuple[str, str]] = {
    "tag": ("Tag", "i-tag"),
    "chip": ("Hardware", "i-chip"),
    "laptop": ("Laptop", "i-laptop"),
    "desktop": ("Desktop", "i-desktop"),
    "server": ("Server", "i-server"),
    "network": ("Network device", "i-network"),
    "phone": ("Mobile phone", "i-phone"),
    "tablet": ("Tablet", "i-tablet"),
    "app": ("Application", "i-app"),
    "layers": ("Virtual machine", "i-layers"),
    "cloud": ("Cloud", "i-cloud"),
    "database": ("Data", "i-database"),
    "file": ("Document", "i-file"),
    "building": ("Building", "i-building"),
    "people": ("People", "i-people"),
    "orgs": ("Organisations", "i-orgs"),
    "key": ("Key", "i-key"),
    "shield": ("Shield", "i-shield"),
    "crystal": ("Crystal", "i-crystal"),
    "register": ("Cube", "i-register"),
    "planet": ("Planet", "i-planet"),
    "report": ("Chart", "i-report"),
    "inbox": ("Mailbox (tray)", "i-inbox"),  # issue #271: legacy Mailbox icon
    "mail": ("Mailbox", "i-mail"),
    "vm": ("Virtual machine", "i-vm"),
    "sharepoint": ("SharePoint site", "i-sharepoint"),
    "cert": ("Certificate", "i-cert"),
    "globe": ("Domain name", "i-globe"),
    "contract": ("Contract", "i-contract"),
    "person": ("Person", "i-person"),
    "licence": ("Licence", "i-licence"),
    "cluster": ("Cluster", "i-cluster"),
}

# Each built-in category's icon (migrations 0029, 0033, 0034, 0039, 0040, 0080).
BUILT_IN: dict[str, str] = {
    "information": "database",
    "hardware": "chip",
    "software": "app",
    "virtual": "vm",
    "cloud_service": "cloud",
    "facility": "building",
    "personnel": "person",
    "record": "file",
    "supplier": "orgs",
    "certificate": "cert",
    "intangible": "crystal",
    "enterprise_app": "app",      # 2.45.0 (migration 0033)
    "ai_agent": "crystal",
    "sharepoint_site": "sharepoint",    # 2.46.0 (migration 0034; standardised in 0080)
    "service_account": "key",     # 2.52.0 (migration 0039)
    "mailbox": "mail",            # migration 0040 (standardised in 0080)
}

SUBTYPE_CATEGORY = "hardware"
# Hardware subtype, normalised (see normalise_subtype) -> icon key.
SUBTYPE_ICONS: dict[str, str] = {
    "laptop": "laptop",
    "desktop": "desktop",
    "server": "server",
    "network device": "network",
    "mobile device": "phone",
    "tablet": "tablet",
}
# Category-scoped subtype overrides (e.g. Domain name under certificate -> globe).
CATEGORY_SUBTYPE_ICONS: dict[str, dict[str, str]] = {
    SUBTYPE_CATEGORY: SUBTYPE_ICONS,
    "certificate": {
        "domain name": "globe",
        "domain": "globe",
        "tls certificate": "cert",
    },
}

_SPACES = re.compile(r"\s+")


class IconError(ValueError):
    """A submitted icon that is not in ICONS; the message is safe to show to the admin."""


def clean_icon(raw: object) -> str:
    """The submitted icon key, checked against ICONS. A blank choice means the default; anything else raises."""
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        return DEFAULT
    if value not in ICONS:
        raise IconError("Choose an icon from the list.")
    return value


def stored(key: object) -> str:
    """A stored key as shown: itself when it is in ICONS, otherwise the default."""
    return key if isinstance(key, str) and key in ICONS else DEFAULT


def symbol(key: object) -> str:
    """The sprite symbol id for a stored key (the default's for anything unknown)."""
    return ICONS[stored(key)][1]


def normalise_subtype(subtype: object) -> str:
    return _SPACES.sub(" ", subtype.strip()).casefold() if isinstance(subtype, str) else ""


def icon_for(category_icon: object, category: str | None, subtype: object) -> str:
    """The icon key a row shows: a category subtype's own icon when it has one, otherwise the category's."""
    subtypes = CATEGORY_SUBTYPE_ICONS.get(category or "")
    if subtypes:
        own = subtypes.get(normalise_subtype(subtype))
        if own:
            return own
    return stored(category_icon)


def choices() -> list[tuple[str, str, str]]:
    """(key, label, symbol id) for the category form's icon choice, in order."""
    return [(key, label, sid) for key, (label, sid) in ICONS.items()]
