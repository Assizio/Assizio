"""Microsoft Intune connector (kind 'intune').

Reads managed devices and optionally their discovered apps from Microsoft Graph.
See the v1.0 detectedApp and managedDevice listings and Intune Discovered Apps
coverage table. The report can lag device check-in by several days.
Requires an Intune licence in the tenant.
"""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import quote, urlsplit

from app import constants
from app.connectors.base import (
    ConnectorCapabilities,
    SEEN_WITHIN_FIELD,
    BearerHeaders,
    Connector,
    ConnectorError,
    DiscoveredDevice,
    DiscoveredSoftware,
    FieldSpec,
    HttpClient,
    SyncLimitError,
    clean_guid,
    normalise_mac,
    parse_ts,
    raise_for_status,
)
from app.connectors.entra import TokenCache, follow_next_links, get_token_info, require

TOKEN_SCOPE = "https://graph.microsoft.com/.default"
MANAGED_DEVICES_URL = "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices"
DETECTED_APPS_URL = "https://graph.microsoft.com/v1.0/deviceManagement/detectedApps"
ALLOWED_HOST = "graph.microsoft.com"
MOBILE_OS = {"ios", "ipados", "android"}


# Graph's detectedApp.platform and managedDevice.operatingSystem use different vocabularies.
_APP_OS = {
    "windows": "windows", "ios": "ios", "macos": "macos",
    "androiddeviceadministrator": "android", "androidworkprofile": "android",
    "androiddedicatedandfullymanaged": "android",
}
_DEVICE_OS = {"windows": "windows", "ios": "ios", "ipados": "ios", "macos": "macos", "android": "android"}


def _text(value) -> str:
    return value.strip() if isinstance(value, str) and "\x00" not in value else ""


def _coverage(row: dict) -> tuple[str | None, bool]:
    """Personal, work-profile and co-managed devices can report only some classes of app."""
    platform = _DEVICE_OS.get(_text(row.get("operatingSystem")).lower())
    agent = _text(row.get("managementAgent")).lower()
    full = (platform is not None and platform != "android"
            and _text(row.get("managedDeviceOwnerType")).lower() == "company"
            and agent in {"mdm", "easmdm", "intuneclient", "easintuneclient"}
            and _text(row.get("deviceEnrollmentType")).lower() != "windowscomanagement")
    return platform, full


class _Listing:
    """Keep Graph continuations on the same collection, including the same app ID."""

    def __init__(self, http: HttpClient, url: str):
        self.http = http
        self.path = urlsplit(url).path

    def get(self, url, **kwargs):
        link = urlsplit(url)
        if link.path != self.path or link.fragment:
            raise ConnectorError("Graph changed the collection during paging.")
        response = self.http.get(url, **kwargs)
        if response.status_code != 200:
            raise_for_status(response, "Intune listing")
            raise ConnectorError("Intune returned an incomplete response.")
        return response


class IntuneConnector(Connector):
    kind = "intune"
    label = "Microsoft Intune"
    # 3.10.0 (#520 Slice 1C, Scalability Contract #1): what this connector brings; coverage gaps and the endpoint
    # software rollup read this, never the vendor's name.
    capabilities = ConnectorCapabilities(provides=frozenset({"assets", "software_inventory"}),
                                         coverage_role="inventory_source")
    fields = (
        FieldSpec("tenant_id", "Tenant ID"),
        FieldSpec("client_id", "Application (client) ID"),
        FieldSpec(
            "client_secret",
            "Client secret",
            secret=True,
            help=(
                "App registration with application permission DeviceManagementManagedDevices.Read.All "
                "(admin consent). The tenant needs an Intune licence."
            ),
        ),
        FieldSpec("discovered_apps", "Import discovered apps", required=False, choices=("no", "yes"), help=(
            "Off by default. Intune can take up to seven days to refresh its report. "
            "Coverage varies by platform, ownership and enrolment. See sync runs for the last complete import."
        )),
        SEEN_WITHIN_FIELD,
    )

    def __init__(self, settings: dict, secrets: dict, client: HttpClient | None = None):
        super().__init__(settings, secrets, client)
        self._token: TokenCache | None = None
        self.provides_software = settings.get("discovered_apps") == "yes"
        self._devices: dict[str, tuple[str | None, bool]] | None = None

    # ------------------------------------------------------------- auth
    def _get_token(self) -> str:
        """Current access token; refreshed shortly before it expires (entra.TokenCache)."""
        if self._token is None:
            settings = require(self.settings, ("tenant_id", "client_id"))
            secret = require(self.secrets, ("client_secret",))["client_secret"]
            self._token = TokenCache(lambda: get_token_info(
                self.http, settings["tenant_id"], settings["client_id"], secret, TOKEN_SCOPE))
        return self._token()

    def _auth_headers(self) -> BearerHeaders:
        """Headers that carry a current token on every request, even across a long paged sync."""
        self._get_token()  # fail early (and before any paging) if the credentials are wrong
        return BearerHeaders(self._get_token)

    # -------------------------------------------------------------- data
    def fetch_devices(self) -> Iterator[DiscoveredDevice]:
        self._devices = None
        self.inventory_complete = False
        devices = {}
        headers = self._auth_headers()
        for row in self._listing(MANAGED_DEVICES_URL, headers):
            device = _map_device(row)
            # Match the SourceRecord.external_id limit applied by reconciliation.
            if self.provides_software and _text(device.external_id) and len(device.external_id) <= 200:
                coverage = _coverage(row)
                if devices.setdefault(device.external_id, coverage) != coverage:
                    devices[device.external_id] = (None, False)
            yield device
        self._devices = devices

    def _listing(self, url: str, headers: BearerHeaders) -> Iterator[dict]:
        try:
            yield from follow_next_links(_Listing(self.http, url), url, headers, ALLOWED_HOST, strict=True)
        except ValueError:
            raise ConnectorError("Invalid Graph continuation.") from None

    def fetch_software(self) -> Iterator[DiscoveredSoftware]:
        """Publish only confirmed Intune links. A missing link can affect any device in the tenant."""
        self.inventory_complete = False
        self.inventory_scope = set()
        self.inventory_omissions = ()
        self.inventory_additive = False
        if not self.provides_software:
            return
        if self._devices is None:
            raise ConnectorError("Read Intune managed devices before discovered apps.")

        eligible = {key for key, (_, full) in self._devices.items() if full}
        reasons = set()
        if any(platform for platform, _ in self._devices.values()):
            try:
                yield from self._applications(self._auth_headers(), reasons)
            except SyncLimitError:
                raise  # The shared sync deadline and response limits apply to the whole run.
            except ConnectorError as exc:
                reasons.add(f"Intune discovered apps incomplete. {exc}")
        # Missing app pages can affect every device. A limited device with positive rows
        # also needs additive publication because its unseen classes cannot be closed.
        self.inventory_additive = bool(reasons) or not self.inventory_scope <= eligible
        if len(eligible) != len(self._devices):
            reasons.add("Limited platform, ownership or enrolment coverage.")
        if not self.inventory_additive:
            self.inventory_scope = eligible
        self.inventory_omissions = tuple(sorted(reasons))
        self.inventory_complete = True

    def _applications(self, headers: BearerHeaders, reasons: set[str]) -> Iterator[DiscoveredSoftware]:
        seen = {}
        for app in self._listing(DETECTED_APPS_URL, headers):
            app_id = _text(app.get("id"))
            title = _text(app.get("displayName"))
            platform = _text(app.get("platform"))
            count = app.get("deviceCount")
            if not app_id or app_id in {".", ".."} or not title:
                reasons.add("Missing application identifier or title.")
                continue
            if any(app.get(key) is not None and not isinstance(app[key], str) for key in ("publisher", "version")):
                reasons.add("Invalid publisher or version.")
                continue
            publisher = _text(app.get("publisher")) or None
            version = _text(app.get("version")) or None
            signature = (title, publisher, version, platform, count)
            if app_id in seen:
                if seen[app_id] != signature:
                    reasons.add("Application changed during paging.")
                continue
            seen[app_id] = signature
            family = _APP_OS.get(platform.lower())
            if not family:
                reasons.add("Unsupported application platform.")
                continue
            url = f"{DETECTED_APPS_URL}/{quote(app_id, safe='')}/managedDevices"
            linked = set()
            for row in self._listing(url, headers):
                key = _text(row.get("id"))
                if key in linked:
                    continue
                linked.add(key)
                if key not in self._devices or self._devices[key][0] != family:
                    reasons.add("Managed device relationship outside the listed platform or device scope.")
                    continue
                self.inventory_scope.add(key)
                # Graph supplies no app observation timestamp. lastSyncDateTime belongs to the device.
                yield DiscoveredSoftware(self.kind, publisher, title, version, key,
                                         application_id=app_id, platform=platform)
            if type(count) is not int or len(linked) != count:
                reasons.add("Managed device relationships do not match the application device count.")

    def test(self) -> str:
        headers = self._auth_headers()
        resp = self.http.get(MANAGED_DEVICES_URL, headers=headers, params={"$top": 1})
        raise_for_status(resp, "Managed device list")
        return "Connected: Microsoft Graph (Intune) reachable"


def _map_device(row: dict) -> DiscoveredDevice:
    serial = _text(row.get("serialNumber")) or None
    if serial and serial.lower() in constants.PLACEHOLDER_SERIALS:
        serial = None

    macs: list[str] = []
    for value in (row.get("wiFiMacAddress"), row.get("ethernetMacAddress")):
        mac = normalise_mac(value)
        if mac and mac not in macs:
            macs.append(mac)

    manufacturer = _text(row.get("manufacturer")) or None
    model = _text(row.get("model")) or None
    os_name = _text(row.get("operatingSystem")) or None
    os_version = _text(row.get("osVersion")) or None
    if os_version == "0.0.0.0":
        os_version = None
    extra = {
        "compliance_state": row.get("complianceState"),
        "is_encrypted": row.get("isEncrypted"),
        "management_agent": row.get("managementAgent"),
        "owner_type": row.get("managedDeviceOwnerType"),
        "enrolled": row.get("enrolledDateTime"),
    }
    for out_key, src_key in (
        ("join_type", "joinType"),
        ("jailbroken", "jailBroken"),
        ("enrollment_type", "deviceEnrollmentType"),
        ("sku_family", "skuFamily"),
    ):
        val = row.get(src_key)
        if val not in (None, ""):
            extra[out_key] = val
    if os_name and os_name.lower() in MOBILE_OS:
        extra["form"] = "mobile"

    return DiscoveredDevice(
        source="intune",
        external_id=row.get("id") or "",
        hostname=_text(row.get("deviceName")) or None,
        serial_number=serial,
        entra_device_id=clean_guid(row.get("azureADDeviceId")),
        mac_addresses=macs,
        manufacturer=manufacturer,
        model=model,
        os_name=os_name,
        os_version=os_version,
        last_seen=parse_ts(row.get("lastSyncDateTime")),
        assigned_user_email=_text(row.get("userPrincipalName")) or None,
        is_virtual=bool(model) and "virtual" in model.lower(),
        extra=extra,
    )
