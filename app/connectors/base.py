"""Connector interface and the shared HTTP client.

A connector turns one vendor API into normalised `DiscoveredDevice` and
`DiscoveredSoftware` records. It never writes to the database; app/connectors/reconcile.py
does that, so every source follows the same matching and field-ownership rules.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import ssl
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpcore
import httpx

from app import hosting

_UTC = timezone.utc


class ConnectorError(Exception):
    """Raised for any failure talking to a vendor. The message must never contain a secret."""


# #132: what an admin reads when a connection test stops on a failure nobody planned for. The exception's class
# name is a programming detail, so it goes to the server log only.
UNEXPECTED_TEST_ERROR = "The test could not finish because of an unexpected error. The details are in the server log."


# 3.7.0 (#491, docs/CONNECTORS.md "Limits"): one sync's wall-clock deadline and the largest answer one call may bring
# back. Read here, not in app/config.py: the on-site collector carries this module without app/config.py
# (collector/build.sh), and its syncs keep the same limits.
DEFAULT_SYNC_DEADLINE_SECONDS = 10_800  # 3 hours: far longer than the largest real sync
DEFAULT_MAX_RESPONSE_MB = 256           # far above any real page (a Tenable chunk is tens of megabytes)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not (raw.isascii() and raw.isdigit()):
        return default
    return min(max(int(raw), low), high)


def sync_deadline_seconds() -> int:
    return _env_int("CONNECTOR_SYNC_DEADLINE_SECONDS", DEFAULT_SYNC_DEADLINE_SECONDS, 60, 86_400)


def max_response_bytes() -> int:
    return _env_int("CONNECTOR_MAX_RESPONSE_MB", DEFAULT_MAX_RESPONSE_MB, 1, 2_048) * 1024 * 1024


class SyncLimitError(ConnectorError):
    """A sync went past the wall-clock deadline or an answer past the size cap (#491). A ConnectorError, so every
    connector reports it as its normal failed sync, with nothing written; it carries no secret."""


def strip_nul(value):
    """``value`` with every NUL character removed from its text, however deeply nested: PostgreSQL refuses NUL in text
    and JSON, and one such value in a vendor's answer must not abort the whole sync."""
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [strip_nul(v) for v in value]
    return value


@dataclass
class DiscoveredDevice:
    source: str                       # constants.SOURCES value
    external_id: str                  # stable id in the source system
    hostname: str | None = None       # short or fully qualified name as the source reports it
    serial_number: str | None = None
    entra_device_id: str | None = None   # Entra (Azure AD) device id; Defender aadDeviceId == Intune azureADDeviceId
    bios_uuid: str | None = None         # SMBIOS / BIOS UUID (vCenter, Tenable, ConfigMgr, Azure Arc)
    cloud_instance_id: str | None = None # Cloud VM / instance id (Azure vmId / Arc / Defender vmMetadata.vmId)
    edr_agent_id: str | None = None      # Endpoint agent id (Defender machine id, etc.)
    mac_addresses: list[str] = field(default_factory=list)   # lower-case, colon separated
    ip_addresses: list[str] = field(default_factory=list)
    manufacturer: str | None = None
    model: str | None = None
    os_name: str | None = None
    os_version: str | None = None
    last_seen: datetime | None = None    # naive UTC
    assigned_user_email: str | None = None   # UPN / email of the primary user when the source knows it
    is_virtual: bool = False
    retired_in_source: bool = False      # e.g. Tenable terminated/deleted; never creates a new asset
    extra: dict = field(default_factory=dict)   # small, non-secret, JSON-serialisable (compliance state, risk, etc.)

    def __post_init__(self) -> None:
        for name in ("source", "external_id", "hostname", "serial_number", "entra_device_id",
                     "bios_uuid", "cloud_instance_id", "edr_agent_id",
                     "manufacturer", "model", "os_name", "os_version", "assigned_user_email"):
            setattr(self, name, strip_nul(getattr(self, name)))
        self.mac_addresses = strip_nul(self.mac_addresses)
        self.ip_addresses = strip_nul(self.ip_addresses)
        self.extra = strip_nul(self.extra)


@dataclass
class DiscoveredSoftware:
    source: str
    vendor: str | None
    name: str
    version: str | None
    device_external_id: str | None = None   # same value as DiscoveredDevice.external_id of that source
    last_seen: datetime | None = None
    # 2.11.0 (Defender's software inventory): "past", "upcoming" or None, and the weakness count.
    end_of_support: str | None = None
    weaknesses: int | None = None
    application_id: str | None = None
    edition: str | None = None
    platform: str | None = None
    first_seen: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("source", "vendor", "name", "version", "device_external_id", "end_of_support",
                     "application_id", "edition", "platform"):
            setattr(self, name, strip_nul(getattr(self, name)))


@dataclass
class SecurityCounts:
    """Counts for one device from one tool's sync (2.11.0): the device page shows these, never details.

    Tenable fills the four severities (open and reopened vulnerabilities); Defender fills the
    end-of-support counts and the weaknesses on installed software. Unused fields stay None.
    """

    critical: int | None = None
    high: int | None = None
    medium: int | None = None
    low: int | None = None
    eos: int | None = None            # installed software past end of support
    eos_upcoming: int | None = None   # installed software reaching end of support soon
    weaknesses: int | None = None     # Defender: weaknesses on installed software


@dataclass
class SoftwarePosture:
    """One device's endpoint software rollup from one tool's sync (3.10.0, #520 Slice 1C): counts, a few risky titles
    for triage and the link to the device's full software list in the tool. Never the full list itself.

    ``top_risky``: dicts of {name, version, reason, source}; app/connectors/services/software_posture.py keeps at most
    MAX_TOP_RISKY of them. ``link``: the device's software page in the tool, or None."""

    installed_app_count: int | None = None
    eos_software_count: int | None = None
    unapproved_software_count: int | None = None
    top_risky: list[dict] = field(default_factory=list)
    link: str | None = None


@dataclass
class FieldSpec:
    key: str
    label: str
    secret: bool = False
    required: bool = True
    help: str = ""
    choices: tuple[str, ...] = ()
    multiline: bool = False  # a textarea (2.4.0: a pasted CA certificate)
    max_length: int = 500
    # #153: True for user-chosen passwords (which may begin or end with spaces); False strips pasted API keys/secrets/URLs.
    preserve_whitespace: bool = False


# "Which tools see each asset" (2.7.0): every connector carries this setting. An asset counts as
# seen by a tool while the last sync of that tool that listed it is at most this many days old
# (app/connectors/services/sightings.py). Each tool has its own period, default 30 days (27 Nov 2026).
DEFAULT_SEEN_DAYS = 30
MAX_SEEN_DAYS = 365
SEEN_WITHIN_FIELD = FieldSpec(
    "seen_within_days", "Counts as seen for (days)", required=False, max_length=3,
    help=(f"An asset counts as seen by this tool while the last sync that listed it is at most this many "
          f"days old. Default {DEFAULT_SEEN_DAYS}."),
)


def seen_within_days(settings: Mapping | None) -> int:
    """The connector's \"seen\" period in days (DEFAULT_SEEN_DAYS when unset or invalid)."""
    raw = str((settings or {}).get(SEEN_WITHIN_FIELD.key) or "").strip()
    if raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_SEEN_DAYS:
        return int(raw)
    return DEFAULT_SEEN_DAYS


def seen_within_problems(settings: Mapping | None) -> list[str]:
    """Why the \"seen\" period on a connector form cannot be saved (empty when blank or valid)."""
    raw = str((settings or {}).get(SEEN_WITHIN_FIELD.key) or "").strip()
    if raw and not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_SEEN_DAYS):
        return [f"{SEEN_WITHIN_FIELD.label} must be a whole number from 1 to {MAX_SEEN_DAYS}."]
    return []


# Retiring machines a connector keeps missing (2.21.0, docs/CONNECTOR-ABSENCE-SPEC.md). The connectors
# with a "No longer in <source>" list (vCenter, Configuration Manager, Azure) carry both fields. The
# second stage after review can retire a machine but never delete it
# (29 Nov 2026). Off by default: nothing changes until an admin chooses it.
DEFAULT_RETIRE_AFTER_DAYS = 30
MAX_RETIRE_AFTER_DAYS = 730
RETIRE_MISSING_FIELD = FieldSpec(
    "retire_missing", "Retire machines that stay missing", required=False, choices=("no", "yes"),
    help=("After the review period and the further days below, the register retires an asset this tool still "
          "does not report, if it is in use, has no open check-out and no other tool has reported it recently. "
          "Default no: machines are only listed for review."),
)
RETIRE_AFTER_FIELD = FieldSpec(
    "retire_after_days", "Retire after a further (days)", required=False, max_length=3,
    help=(f"Days after a machine is listed for review before it is retired, when retiring is switched on. "
          f"Default {DEFAULT_RETIRE_AFTER_DAYS}."),
)


def retire_missing(settings: Mapping | None) -> bool:
    """True when the admin switched on retiring machines that stay missing."""
    return str((settings or {}).get(RETIRE_MISSING_FIELD.key) or "").strip() == "yes"


def retire_after_days(settings: Mapping | None) -> int:
    """Days after the review period before a missing machine is retired (default when unset or invalid)."""
    raw = str((settings or {}).get(RETIRE_AFTER_FIELD.key) or "").strip()
    if raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_RETIRE_AFTER_DAYS:
        return int(raw)
    return DEFAULT_RETIRE_AFTER_DAYS


def retire_problems(settings: Mapping | None) -> list[str]:
    """Why the retire fields on a connector form cannot be saved (empty when blank or valid)."""
    raw = str((settings or {}).get(RETIRE_AFTER_FIELD.key) or "").strip()
    if raw and not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_RETIRE_AFTER_DAYS):
        return [f"{RETIRE_AFTER_FIELD.label} must be a whole number from 1 to {MAX_RETIRE_AFTER_DAYS}."]
    return []


# 3.10.0 (#520 Slice 1B, Scalability Contract #1): what a connector brings to the register, declared once on its class.
CAPABILITIES = frozenset({"assets", "contracts", "software_inventory", "software_posture", "security_posture", "identity", "graph_links"})
CAPABILITY_LABELS = {"assets": "Assets", "contracts": "Contracts", "software_inventory": "Software inventory",
                     "software_posture": "Software posture", "security_posture": "Security posture",
                     "identity": "Identity", "graph_links": "Relationship links"}
assert set(CAPABILITY_LABELS) == CAPABILITIES
COVERAGE_ROLES = frozenset({"inventory_source", "security_control"})


@dataclass(frozen=True)
class ConnectorCapabilities:
    """A connector's manifest. The register reads it instead of naming vendors.

    ``provides``: what the connector brings (CAPABILITIES). ``supersedes_modules``: the optional modules
    (app/platform/services/modules.py) it runs instead of the register while it is active, so they default to off.
    ``coverage_role``: "inventory_source", "security_control" or None. ``gates``: a capability or module that applies
    only while a setting is on, ``{"manual_contracts": "sync_contracts"}``. ``required_settings``: the settings a
    connection needs, with a stored secret, before it counts as active."""

    provides: frozenset[str] = frozenset()
    supersedes_modules: frozenset[str] = frozenset()
    coverage_role: str | None = None
    gates: Mapping[str, str] = field(default_factory=dict)
    required_settings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not set(self.provides) <= CAPABILITIES:
            raise ValueError(f"Unknown capabilities: {sorted(set(self.provides) - CAPABILITIES)}")
        if self.coverage_role is not None and self.coverage_role not in COVERAGE_ROLES:
            raise ValueError(f"Unknown coverage role: {self.coverage_role}")

    @staticmethod
    def _on(value) -> bool:
        return value is True or (isinstance(value, str) and value.strip().lower() in ("true", "yes", "on", "1"))

    def _gated_on(self, name: str, settings: Mapping | None) -> bool:
        gate = self.gates.get(name)
        return gate is None or self._on((settings or {}).get(gate))

    def active(self, settings: Mapping | None, has_secret: bool) -> bool:
        """Whether a connection with these settings is connected: a stored secret and every required setting."""
        return has_secret and all(str((settings or {}).get(key) or "").strip() for key in self.required_settings)

    def provided(self, settings: Mapping | None) -> frozenset[str]:
        return frozenset(name for name in self.provides if self._gated_on(name, settings))

    def superseded(self, settings: Mapping | None) -> frozenset[str]:
        """The optional modules this connection runs, its gates applied."""
        return frozenset(name for name in self.supersedes_modules if self._gated_on(name, settings))


class Connector(ABC):
    kind: str = ""
    label: str = ""
    fields: tuple[FieldSpec, ...] = ()
    capabilities: ConnectorCapabilities = ConnectorCapabilities()
    provides_software: bool = False
    # 2.14.0: True for connectors whose address an admin types (Snow, vCenter, Configuration Manager):
    # their client checks the resolved address at connect time (GuardedBackend).
    guard_addresses: bool = False

    def __init__(self, settings: dict, secrets: dict, client: HttpClient | None = None):
        self.settings = settings
        self.secrets = secrets
        self.http = client or HttpClient()
        if self.guard_addresses and isinstance(self.http, HttpClient):
            self.http.guard_addresses()

    def close(self) -> None:
        """Release the underlying HTTP client."""
        self.http.close()

    def fetch_security_counts(self) -> dict[str, SecurityCounts] | None:
        """Per device external id, the counts for the device page (2.11.0), or None when the tool has none.

        Called by reconcile after fetch_devices (and fetch_software). A ConnectorError here never fails
        the sync: the run notes it and the previous counts stay, with their own time.
        """
        return None

    def fetch_software_posture(self) -> dict[str, SoftwarePosture] | None:
        """Per device external id, its endpoint software rollup (3.10.0, #520 Slice 1C), or None when the tool has
        none. Called by reconcile after fetch_software for a connector whose manifest provides "software_posture";
        app/connectors/services/software_posture.py stores it. A ConnectorError here never fails the sync."""
        return None

    # The software titles the register has refused (denied software requests), lower case with single spaces. Set by
    # reconcile before fetch_software for a connector that provides "software_posture", so the rollup can count them.
    unapproved_titles: frozenset[str] = frozenset()

    @classmethod
    def device_link(cls, settings: Mapping | None, external_id: str) -> str | None:
        """The page for one device's software in the tool, from the connection's non-secret settings (3.10.0, #520
        Slice 1C), or None when the tool has no such page. The asset page's posture card links here."""
        return None

    def scope_seen(self) -> dict | None:
        """What the account could see in the run that just fetched devices (#337), or None when the connector does
        not say. Called by reconcile after fetch_devices. The retire step (services/source_presence) leaves alone
        machines in a part of the source that was not seen, so losing part of a connector's permissions never
        retires that part. A ConnectorError here is handled by the connector, never fails the sync."""
        return None

    def __enter__(self) -> "Connector":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @abstractmethod
    def test(self) -> str:
        """Make the cheapest authenticated call that proves the credentials work. Return a short message."""

    @abstractmethod
    def fetch_devices(self) -> Iterator[DiscoveredDevice]:
        """Yield every device the source knows about."""

    # A software_inventory adapter sets this only after every required stream has ended.
    inventory_complete = False
    # None covers the active listing. An explicit set covers only those finished devices.
    inventory_scope: set[str] | None = None
    inventory_omissions: tuple[str, ...] = ()
    # Independent streams may contribute positive evidence without proving absence.
    inventory_additive = False
    coverage_reasons: tuple[str, ...] = ()

    def fetch_software(self) -> Iterator[DiscoveredSoftware]:
        """Yield installed software, one record per device and product. Optional."""
        return iter(())

    @classmethod
    def validate_settings(cls, settings: dict) -> list[str]:
        """Problems with the non-secret settings, checked when the form is saved (2.4.0).

        `settings` holds the stripped form values (None for blank). The default accepts
        everything; a connector overrides this to refuse values it could never use.
        """
        return []


# ------------------------------------------------------------------ helpers
_UUIDISH = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def clean_guid(value: str | None) -> str | None:
    """Return a lower-case GUID-like id, or None for blank / all-zero / malformed values."""
    if not value:
        return None
    value = value.strip().lower()
    if not _UUIDISH.match(value) or set(value) <= {"0", "-"}:
        return None
    return value


def parse_ts(value: str | int | float | None) -> datetime | None:
    """Parse ISO-8601 (trailing Z or offset) or a Unix timestamp into naive UTC. None when blank or invalid.

    Tenable mixes both: most export timestamps are ISO strings, but deleted_at is documented
    as an integer Unix timestamp. Numbers above 10**11 are taken as milliseconds.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if abs(value) > 10**11 else value
        try:
            dt = datetime.fromtimestamp(seconds, tz=_UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
        return None if dt.year < 1970 else dt
    if not isinstance(value, str):
        return None
    if value.strip().isascii() and value.strip().isdigit():
        return parse_ts(int(value.strip()))
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        # Defender returns 7 fractional digits; trim to 6.
        m = re.match(r"^(.*\.\d{6})\d*(.*)$", value.strip())
        if not m:
            return None
        try:
            dt = datetime.fromisoformat((m.group(1) + m.group(2)).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is not None:
        from datetime import timezone

        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    # Microsoft Graph/Intune (and .NET APIs) emit DateTime.MinValue (0001-01-01T00:00:00Z) for pending/unsynced
    # devices; pre-epoch sentinels (0001, 1601, 1753, 1900) are not real observation timestamps (#536).
    if dt.year < 1970:
        return None
    return dt


def normalise_mac(value: str | None) -> str | None:
    """Return aa:bb:cc:dd:ee:ff or None."""
    if not value:
        return None
    hexchars = re.sub(r"[^0-9a-fA-F]", "", value).lower()
    if len(hexchars) != 12 or set(hexchars) <= {"0"}:
        return None
    return ":".join(hexchars[i : i + 2] for i in range(0, 12, 2))


def check_base_url(url: str, allow_http: bool = False) -> str:
    """Validate an admin-supplied base URL (used by the on-prem Snow connector).

    Requires https (unless allowed), a host, no credentials, no query string and no
    fragment, and refuses link-local, loopback (including ``localhost`` and any
    ``*.localhost`` host) and other reserved literals so the connector cannot be
    pointed at cloud metadata or local services. RFC 1918 ranges stay allowed (the
    on-prem Snow server lives in one). Returns the URL without a trailing slash.
    """
    parsed = urlparse(url.strip())
    if hosting.hosted():
        allow_http = False  # 2.50.0 (#111): hosted registers never connect over plain http, whatever is stored
    if parsed.scheme not in ("https", "http") or (parsed.scheme == "http" and not allow_http):
        raise ConnectorError("Base URL must use https.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ConnectorError("Base URL must have a host and no embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ConnectorError("Base URL must not carry a query string or fragment.")
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise ConnectorError("Base URL points at a disallowed address.")
    try:
        ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        ip = None
    if ip is None:
        # Numeric forms that are not dotted quads (2130706433, 0x7f.1, 127.1, 0) are still
        # resolved to IPv4 addresses by the system resolver without any DNS lookup.
        try:
            ip = ipaddress.IPv4Address(socket.inet_aton(parsed.hostname))
        except (OSError, ValueError):
            ip = None
    if ip is not None and address_problem(ip):
        raise ConnectorError("Base URL points at a disallowed address.")
    return url.strip().rstrip("/")


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV4_COMPAT = ipaddress.IPv6Network("::/96")


def address_problem(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for an address a connector must never reach: loopback, link-local (cloud metadata at
    169.254.169.254), unspecified or multicast, also when written as an IPv4-mapped, IPv4-compatible,
    or NAT64 IPv6 address. Private ranges are allowed outside hosted mode: on-premises servers live in them.

    2.50.0 (#111): in hosted mode every address that is not globally routable is refused as well (private, shared
    100.64.0.0/10, reserved, documentation and the rest), so an admin cannot point a connector at our own network.
    On-site systems reach a hosted register through the on-site collector instead."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is a loopback address wearing IPv6 clothing
        elif ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL or ip in _IPV4_COMPAT:
            return True
    if hosting.hosted() and not ip.is_global:
        return True
    return ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast


# ------------------------------------------------------------------ connect-time address check (2.14.0)
# check_base_url only sees what the admin typed. A host name can resolve to anything, and to something
# else a second later (DNS rebinding), so for connectors whose address an admin types the name is
# resolved once more at connect time, every address it gives is checked, and the connection goes to
# the checked address. TLS still verifies the certificate against the host name. Offline tests replace
# the transport, so they never reach this.
DISALLOWED_MARK = "resolves to a disallowed address"


def _resolve(host: str, port: int) -> list[str]:
    """The addresses ``host`` resolves to, in the resolver's order, without duplicates."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class GuardedBackend(httpcore.SyncBackend):
    """httpcore's network backend with the connect-time address check. ``public_only`` (3.3.0, #370) refuses every
    address that is not globally routable, private ranges included, whatever the hosting mode."""

    def __init__(self, public_only: bool = False):
        super().__init__()
        self.public_only = public_only

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = _resolve(host, port)
        except (OSError, UnicodeError) as exc:
            raise httpcore.ConnectError(f"could not resolve the host ({type(exc).__name__})") from None
        if not addresses:
            raise httpcore.ConnectError("could not resolve the host")
        for address in addresses:  # one bad answer refuses the whole name: no mixing allowed and refused
            try:
                ip = ipaddress.ip_address(address.split("%", 1)[0])
            except ValueError:
                raise httpcore.ConnectError(f"{DISALLOWED_MARK} (unreadable answer)") from None
            mapped = getattr(ip, "ipv4_mapped", None) or ip
            if address_problem(ip) or (self.public_only and not mapped.is_global):
                raise httpcore.ConnectError(f"{DISALLOWED_MARK} ({ip})")
        last: Exception | None = None
        for address in addresses:
            try:
                return super().connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                           socket_options=socket_options)
            except httpcore.ConnectError as exc:  # try the next checked address, as create_connection would
                last = exc
        raise last  # type: ignore[misc]


# The clock the deadline reads; a test replaces it so nothing sleeps.
_clock = time.monotonic

IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS", "PUT", "DELETE"}


class BearerHeaders(Mapping):
    """Request headers whose Authorization value is fetched on every request.

    httpx reads the mapping each time a request is built, so a long sync that pages for
    longer than a token lives picks up the refreshed token instead of failing with 401.
    """

    def __init__(self, token_source, extra: dict | None = None):
        self._token_source = token_source
        self._extra = dict(extra or {})

    def _current(self) -> dict:
        return {**self._extra, "Authorization": f"Bearer {self._token_source()}"}

    def __getitem__(self, key):
        return self._current()[key]

    def __iter__(self):
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._extra) + 1

    def items(self):
        """One snapshot per call (httpx builds request headers from items())."""
        return self._current().items()


class HttpClient:
    """Thin httpx wrapper: TLS verification on, timeouts, bounded retries on 429/5xx, scrubbed errors."""

    def __init__(self, timeout: float = 60.0, max_retries: int = 4, max_sleep: float = 60.0,
                 verify: bool | ssl.SSLContext = True, deadline_seconds: float | None = None,
                 max_body_bytes: int | None = None):
        # A context (2.4.0, connectors/tls.py) narrows trust to an organisation's own CA; nothing
        # may switch verification off.
        if verify is not True and not isinstance(verify, ssl.SSLContext):
            raise ValueError("TLS verification cannot be switched off")
        if isinstance(verify, ssl.SSLContext) and (verify.verify_mode != ssl.CERT_REQUIRED or not verify.check_hostname):
            raise ValueError("TLS context must verify certificates and host names")
        # trust_env=False (2.50.0, #111): proxy settings and certificate paths in the environment are ignored, so an
        # HTTPS_PROXY cannot carry a connection past the address check below. Redirects are never followed.
        self._client = httpx.Client(timeout=timeout, verify=verify, follow_redirects=False, trust_env=False)
        # 3.7.0 (#491): the sync's deadline (CONNECTOR_SYNC_DEADLINE_SECONDS) runs from this client's first request and
        # is checked before every request, every retry and every chunk of an answer; an answer larger than
        # CONNECTOR_MAX_RESPONSE_MB is refused before anything parses it. Both end the sync as a failed one.
        if deadline_seconds is None:
            deadline_seconds = sync_deadline_seconds()
        if max_body_bytes is None:
            max_body_bytes = max_response_bytes()
        self._timeout = timeout
        self.max_retries = max_retries
        self.max_sleep = max_sleep
        self.deadline_seconds = deadline_seconds
        self.max_body_bytes = max_body_bytes
        self._started: float | None = None
        self._limit_hit: str | None = None
        self.guarded = False
        self._public_only = False
        if hosting.hosted():
            self.guard_addresses()  # hosted: every connection's resolved address is checked, cloud connectors too

    def guard_addresses(self, public_only: bool = False) -> "HttpClient":
        """Check every resolved address at connect time and connect to the checked one (2.14.0).

        httpx and httpcore expose no public setter. Verify every real pool
        before reporting success. MockTransport has no network connection.
        """
        self.guarded = False
        try:
            mounts = (t for t in self._client._mounts.values() if t is not None)
            for transport in (self._client._transport, *mounts):
                if isinstance(transport, httpx.MockTransport):
                    continue
                pool = transport._pool
                if not hasattr(pool, "_network_backend"):
                    raise AttributeError
                backend = GuardedBackend(public_only)
                pool._network_backend = backend
                if pool._network_backend is not backend:
                    raise RuntimeError
        except Exception:
            # A partially configured client must never be reused.
            with suppress(Exception):
                self.close()
            raise ConnectorError(
                "The connector network guard could not be configured. Check the installed HTTP libraries."
            ) from None
        self.guarded = True
        self._public_only = public_only
        return self

    def with_verify(self, context: ssl.SSLContext) -> "HttpClient":
        """A new client with the same timeout and retries that trusts `context` (2.4.0). Closes this one.

        It keeps the connect-time address check when this client had it (2.14.0).
        """
        replacement = HttpClient(
            timeout=self._timeout, max_retries=self.max_retries, max_sleep=self.max_sleep,
            deadline_seconds=self.deadline_seconds, max_body_bytes=self.max_body_bytes, verify=context,
        )
        replacement._started, replacement._limit_hit = self._started, self._limit_hit  # one sync, one deadline
        if self.guarded:
            replacement.guard_addresses(public_only=self._public_only)
        self.close()
        return replacement

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _limit(self, url: str, what: str, limit: str) -> SyncLimitError:
        """Remember that a limit was passed, so every later call of this sync fails the same way, and build the error."""
        self._limit_hit = f"{urlparse(url).hostname or 'the vendor'}: {what} ({limit}), so the sync was stopped."
        return SyncLimitError(self._limit_hit)

    def _check_deadline(self, url: str) -> None:
        """Raise when the sync's wall-clock deadline has passed (or an earlier call of it passed a limit)."""
        if self._limit_hit is not None:
            raise SyncLimitError(self._limit_hit)
        now = _clock()
        if self._started is None:
            self._started = now
        if now - self._started >= self.deadline_seconds:
            raise self._limit(url, f"the sync has run for more than {_duration(self.deadline_seconds)}",
                              "the limit set by CONNECTOR_SYNC_DEADLINE_SECONDS")

    def _pause(self, delay: float) -> None:
        """Sleep before a retry, never past the deadline: the check at the top of the loop then ends the sync."""
        left = self.deadline_seconds - (_clock() - (self._started if self._started is not None else _clock()))
        time.sleep(max(0.0, min(delay, left)))

    def _send(self, method: str, url: str, kwargs: dict) -> httpx.Response:
        """One call with its body read in pieces: the size cap is checked as they arrive (and against the declared
        length first), the deadline between them, so a huge or endlessly slow answer is stopped, never buffered."""
        with self._client.stream(method, url, **kwargs) as resp:
            declared = resp.headers.get("content-length", "")
            if method.upper() != "HEAD" and declared.isascii() and declared.isdigit() \
                    and int(declared) > self.max_body_bytes:
                raise self._too_big(url)
            chunks, size = [], 0
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > self.max_body_bytes:
                    raise self._too_big(url)
                self._check_deadline(url)
                chunks.append(chunk)
            resp._content = b"".join(chunks)
        return resp

    def _too_big(self, url: str) -> SyncLimitError:
        return self._limit(url, f"it sent an answer larger than {self.max_body_bytes // (1024 * 1024)} MB",
                           "the limit set by CONNECTOR_MAX_RESPONSE_MB")

    def request(self, method: str, url: str, *, secrets_to_scrub: tuple[str, ...] = (), **kwargs) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            self._check_deadline(url)  # before every call: each page of a listing and each retry is one
            try:
                resp = self._send(method, url, kwargs)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if DISALLOWED_MARK in str(exc):
                    # The connect-time address check (2.14.0): refused, never retried. The message names
                    # the host and the refused address, which the admin typed or DNS gave; no secret.
                    rule = ("private, shared, loopback, link-local or other non-public" if hosting.hosted()
                            else "loopback, link-local, unspecified or multicast")
                    raise ConnectorError(_scrub(f"{urlparse(url).hostname} {str(exc)[:120]}; connectors may not "
                                                f"reach {rule} addresses.", secrets_to_scrub)) from None
                reason = _tls_reason(exc)
                if reason:
                    # A certificate that cannot be verified will not verify on a retry either.
                    raise ConnectorError(_scrub(f"The certificate of {urlparse(url).netloc} could not be verified "
                                                f"({reason}).", secrets_to_scrub)) from None
                # A timeout, a refused or a dropped connection: idempotent methods retry with the
                # same budget as a 429, since asking twice changes nothing.
                # A POST is never retried here: the server may already have acted (an export
                # queued, a job started).
                if method.upper() in IDEMPOTENT_METHODS and attempt < self.max_retries:
                    self._pause(min(2.0 * (attempt + 1), self.max_sleep))
                    continue
                raise ConnectorError(_scrub(f"{type(exc).__name__} calling {urlparse(url).netloc}", secrets_to_scrub)) from None
            except httpx.HTTPError as exc:
                raise ConnectorError(_scrub(f"{type(exc).__name__} calling {urlparse(url).netloc}", secrets_to_scrub)) from None
            # 429 means the request was not processed, so any method may retry. A 5xx may come
            # after the server acted (for example a Tenable export was created behind a proxy
            # timeout), so only idempotent methods retry those.
            retryable = resp.status_code == 429 or (
                resp.status_code in (500, 502, 503, 504) and method.upper() in IDEMPOTENT_METHODS
            )
            if retryable and attempt < self.max_retries:
                retry_after = resp.headers.get("retry-after")
                try:
                    delay = float(retry_after) if retry_after else 2.0 * (attempt + 1)
                except ValueError:
                    delay = 2.0 * (attempt + 1)
                if delay != delay:  # NaN
                    delay = 2.0 * (attempt + 1)
                self._pause(min(max(delay, 0.0), self.max_sleep))
                continue
            return resp
        return resp  # pragma: no cover

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> httpx.Response:
        return self.request("POST", url, **kwargs)

    def close(self) -> None:
        self._client.close()


def _duration(seconds: float) -> str:
    """\"3 hours\" or \"90 minutes\" for a message."""
    if seconds >= 3600 and seconds % 3600 == 0:
        hours = int(seconds // 3600)
        return f"{hours} hour{'s' if hours != 1 else ''}"
    minutes = max(1, int(round(seconds / 60)))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def _tls_reason(exc: BaseException) -> str | None:
    """OpenSSL's reason when certificate verification caused `exc` (2.4.0), else None."""
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 10:
        if isinstance(current, ssl.SSLCertVerificationError):
            return (getattr(current, "verify_message", None) or "verification failed")[:200]
        current = current.__cause__ or current.__context__
        seen += 1
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text:
        match = re.search(r"certificate verify failed: ([^(\]]{1,160})", text)
        return match.group(1).strip() if match else "verification failed"
    return None


def _scrub(message: str, secrets_to_scrub: tuple[str, ...]) -> str:
    for s in secrets_to_scrub:
        if s:
            message = message.replace(s, "***")
    return message


def raise_for_status(resp: httpx.Response, what: str) -> None:
    """Turn an HTTP error into a ConnectorError with a safe message (status and a short reason only)."""
    if resp.status_code < 400:
        return
    hints = {
        400: "bad request",
        401: "authentication failed (check credentials and token audience)",
        403: "permission denied (check the API permissions or role)",
        404: "not found",
        429: "rate limited",
    }
    raise ConnectorError(f"{what}: HTTP {resp.status_code} {hints.get(resp.status_code, 'error')}")


def json_body(resp: httpx.Response, what: str):
    """Parse a JSON response body, or raise a ConnectorError that names the call.

    A vendor appliance behind a proxy can answer 200 with an HTML login page;
    surfacing that as "not JSON" beats an unhandled ValueError deeper in.
    """
    try:
        return resp.json()
    except ValueError:
        raise ConnectorError(f"{what} returned a response that is not JSON.") from None
