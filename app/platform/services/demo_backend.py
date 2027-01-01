"""What Microsoft 365 and the connectors answer for the demo organisation (3.11.0; app/platform/services/demo_org.py).

The demo is loaded through the register's own imports and syncs, not by writing their tables by hand, so every page
reads data shaped exactly as a real tenant and real tools would leave it. This module is the other end of those calls:

- ``MicrosoftDemo`` answers the token endpoint, Microsoft Graph (users, licences, directory roles, enterprise apps,
  AI agents, delegated grants, SharePoint sites and Microsoft 365 groups, mailbox settings and the mailbox usage report)
  and the Exchange admin API, over ``httpx.MockTransport``. Anything it does not know answers an empty list.
- ``client_factory(session_factory)`` is the app's ``entra_client_factory`` (app/main.py): a client that talks to
  ``MicrosoftDemo`` on a register ``demo-data load`` filled, while its People import names the demo tenant
  (``demo_org.TENANT_ID``), and an ordinary ``HttpClient`` otherwise. So "Import now" and the nightly imports on a demo register keep working, and
  nothing changes for a real one.
- ``connector(kind, settings, secrets)`` is the demo connector of an Intune, Defender, vCenter or Tenable connection
  whose settings carry ``DEMO_FLAG`` (app/connectors/registry.py ``build_connector``): "Sync now" and the nightly sync
  replay the demo devices instead of calling the vendor with invented credentials.

Nothing here is reachable from a request: the connections' flag and the register's marker (``SETTING``) are written
only by ``demo-data load``, and the tenant id alone, which anyone can type, switches nothing on (#1009).
"""
from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import date, datetime, timedelta

import httpx

from app.connectors import base
from app.connectors.base import DiscoveredDevice, DiscoveredSoftware, HttpClient, SecurityCounts, SoftwarePosture

from app.models import today_utc, utcnow
from app.platform.services import demo_org
from app.platform.services.demo_org import Device, Org

DEMO_FLAG = "demo_data"
SETTING = "demo_data"  # app_settings: when the demo was loaded and what it holds; written only by demo_data.load
DEMO_KINDS = ("intune", "defender", "vcenter", "tenable", "azure")
VCENTER_HOST = f"vcenter.dc.{demo_org.DOMAIN}"
REPORT_HOST = "reports.office.com"


def _h(text: str) -> int:
    """A stable small number for ``text`` (``hash`` changes from one process to the next)."""
    return int(demo_org.gid("h", text)[:8], 16)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


# ------------------------------------------------------------------ Microsoft 365
class MicrosoftDemo:
    def __init__(self, org: Org):
        self.org = org
        self.by_email = {p.email: p for p in org.people}
        self.paths = self._paths()

    def _users(self) -> list[dict]:
        held: dict[str, list[str]] = {}
        for email, sku in self.org.licences:
            held.setdefault(email, []).append(sku)
        rows = []
        for p in self.org.people:
            last = self.org.at(-p.last_sign_in_days_ago, 8)
            rows.append({
                "id": p.oid, "displayName": p.name, "mail": p.email,
                "userPrincipalName": p.email if not p.guest else p.email.replace("@", "_") + f"#EXT#@{demo_org.DOMAIN}",
                "department": p.department if not p.guest else None, "jobTitle": p.title,
                "accountEnabled": p.enabled, "userType": "Guest" if p.guest else "Member",
                "createdDateTime": _iso(self.org.at(-p.joined_days_ago)),
                "assignedLicenses": [{"skuId": sku, "disabledPlans": []} for sku in held.get(p.email, [])],
                "licenseAssignmentStates": [{"skuId": sku, "state": "Active", "assignedByGroup": None}
                                            for sku in held.get(p.email, [])],
                "signInActivity": {"lastSignInDateTime": _iso(last), "lastNonInteractiveSignInDateTime": _iso(last),
                                   "lastSuccessfulSignInDateTime": _iso(last)},
            })
        return rows

    def _site(self, group: dict) -> dict:
        name = group["site"]
        return {"id": f"harbourside.sharepoint.com,{demo_org.gid('site', name)},{demo_org.gid('web', name)}",
                "displayName": group["name"], "name": name,
                "webUrl": f"https://harbourside.sharepoint.com/sites/{name}",
                "createdDateTime": _iso(self.org.at(-900)), "lastModifiedDateTime": _iso(self.org.at(-1)),
                "isPersonalSite": False}

    def _paths(self) -> dict[str, object]:
        org, oid = self.org, (lambda email: self.by_email[email].oid)
        graph_sp = demo_org.gid("sp", "graph")
        role_user_read = demo_org.gid("role", "user.read.all")
        role_dir_rw = demo_org.gid("role", "directory.readwrite.all")
        role_mail_read = demo_org.gid("role", "mail.read")
        role_group_platform = demo_org.gid("role_group", "platform-engineering")
        fleet_app_id = demo_org.gid("app", "fleet")
        brightpay_app_id = demo_org.gid("app", "brightpay")
        zoom_app_id = demo_org.gid("app", "zoom")
        jira_app_id = demo_org.gid("app", "jira")
        payroll_reg_oid = demo_org.gid("appreg", "payroll-sync")
        fleet_reg_oid = demo_org.gid("appreg", "fleet-portal")
        priya_oid = oid(f"priya.shah@{demo_org.DOMAIN}")
        paths: dict[str, object] = {
            "/v1.0/users": self._users(),
            "/v1.0/subscribedSkus": [{"skuId": s, "skuPartNumber": part, "appliesTo": applies,
                                      "capabilityStatus": "Enabled", "prepaidUnits": {"enabled": seats},
                                      "consumedUnits": sum(1 for _, sku in org.licences if sku == s)}
                                     for s, part, _, applies, seats in demo_org.SKUS],
            "/v1.0/roleManagement/directory/roleDefinitions": [{"id": k, "displayName": v}
                                                               for k, v in demo_org.ROLE_DEFS.items()],
            "/v1.0/roleManagement/directory/roleAssignments": [
                {"id": demo_org.gid("ra", email, role), "principalId": oid(email), "roleDefinitionId": role,
                 "directoryScopeId": "/"} for email, role in org.roles] + [
                {"id": demo_org.gid("ra", "platform-eng", "sec-admin"), "principalId": role_group_platform,
                 "roleDefinitionId": "194ae4cb-b126-40b2-bd5b-6091b380977d", "directoryScopeId": "/"},
            ],
            "/v1.0/oauth2PermissionGrants": [
                {"id": demo_org.gid("grant", app_id), "clientId": app_id,
                 "consentType": "Principal" if app_id == zoom_app_id else "AllPrincipals",
                 "principalId": priya_oid if app_id == zoom_app_id else None,
                 "resourceId": graph_sp,
                 "scope": "Files.Read.All Mail.Read" if app_id == zoom_app_id else "openid profile User.Read"}
                for app_id, *_ in org.enterprise_apps],
            "/v1.0/servicePrincipals/microsoft.graph.agentIdentity": [
                {"id": agent_id, "displayName": name, "accountEnabled": True} for agent_id, name, _ in org.agents],
            f"/v1.0/servicePrincipals/{graph_sp}": {
                "id": graph_sp, "displayName": "Microsoft Graph",
                "appRoles": [
                    {"id": role_user_read, "value": "User.Read.All"},
                    {"id": role_dir_rw, "value": "Directory.ReadWrite.All"},
                    {"id": role_mail_read, "value": "Mail.Read"},
                ]},
            "/v1.0/groups": [{"id": g["id"], "displayName": g["name"]} for g in org.groups],
            "/v1.0/sites/getAllSites": [self._site(g) for g in org.groups],
            "/v1.0/applications": [
                {
                    "id": payroll_reg_oid,
                    "appId": brightpay_app_id,
                    "displayName": "Payroll Sync Automation",
                    "signInAudience": "AzureADMyOrg",
                    "web": {"redirectUris": ["https://payroll.harbourside.example/auth/callback"]},
                    "passwordCredentials": [
                        {
                            "keyId": demo_org.gid("cred", "payroll-secret-2025"),
                            "displayName": "Prod-2025",
                            "hint": "a9K",
                            "startDateTime": _iso(org.at(-370)),
                            "endDateTime": _iso(org.at(-4)),
                        },
                    ],
                    "keyCredentials": [
                        {
                            "keyId": demo_org.gid("cred", "payroll-cert-2026"),
                            "displayName": "Payroll-Cert-2026",
                            "customKeyIdentifier": "4F8A9C10D2E3F4A5B6C7D8E90123456789ABCDEF",
                            "startDateTime": _iso(org.at(-350)),
                            "endDateTime": _iso(org.at(14)),
                        },
                    ],
                },
                {
                    "id": fleet_reg_oid,
                    "appId": fleet_app_id,
                    "displayName": "Fleet Telematics Sync",
                    "signInAudience": "AzureADMyOrg",
                    "web": {"redirectUris": ["https://fleet.harbourside.example/callback"]},
                    "passwordCredentials": [
                        {
                            "keyId": demo_org.gid("cred", "fleet-secret-2026"),
                            "displayName": "Fleet-API-2026",
                            "hint": "f4Q",
                            "startDateTime": _iso(org.at(-180)),
                            "endDateTime": _iso(org.at(55)),
                        },
                    ],
                    "keyCredentials": [],
                },
            ],
            f"/v1.0/applications/{payroll_reg_oid}/owners": [{"id": priya_oid}],
            f"/v1.0/applications/{payroll_reg_oid}/federatedIdentityCredentials": [
                {
                    "id": demo_org.gid("fic", "github-payroll"),
                    "name": "github-deploy-oidc",
                    "issuer": "https://token.actions.githubusercontent.com",
                    "subject": "repo:harbourside/payroll-sync:ref:refs/heads/main",
                    "audiences": ["api://AzureADTokenExchange"],
                },
            ],
            f"/v1.0/applications/{fleet_reg_oid}/owners": [],
            f"/v1.0/applications/{fleet_reg_oid}/federatedIdentityCredentials": [],
            "/beta/reports/servicePrincipalSignInActivities": [
                {"appId": brightpay_app_id, "lastSignInActivity": {"lastSignInDateTime": _iso(org.at(-1))}},
                {"appId": fleet_app_id, "lastSignInActivity": {"lastSignInDateTime": _iso(org.at(-2))}},
                {"appId": jira_app_id, "lastSignInActivity": {"lastSignInDateTime": _iso(org.at(-1))}},
                {"appId": zoom_app_id, "lastSignInActivity": {"lastSignInDateTime": _iso(org.at(-142))}},
            ],
            "/v1.0/roleManagement/directory/roleEligibilitySchedules": [
                {"principalId": fleet_app_id, "roleDefinitionId": "194ae4cb-b126-40b2-bd5b-6091b380977d",
                 "directoryScopeId": "/"},
                {"principalId": brightpay_app_id, "roleDefinitionId": "f2ef992c-3afb-46b9-b7cf-a126ee74c451",
                 "directoryScopeId": "/"},
            ],
            f"/v1.0/groups/{role_group_platform}/members": [{"id": brightpay_app_id}, {"id": priya_oid}],
        }
        apps = []
        for app_id, name, publisher, owners, assigned in org.enterprise_apps:
            app_row = {
                "id": app_id, "appId": app_id, "displayName": name, "accountEnabled": True,
                "publisherName": publisher, "servicePrincipalType": "Application",
                "appOwnerOrganizationId": demo_org.TENANT_ID if app_id in (brightpay_app_id, fleet_app_id) else demo_org.gid("ext-tenant", name),
            }
            if name in ("Atlassian Cloud", "HubSpot", "DocuSign"):
                app_row["verifiedPublisher"] = {"displayName": publisher}
            apps.append(app_row)
            base_path = f"/v1.0/servicePrincipals/{app_id}"
            paths[base_path + "/owners"] = [{"id": oid(e)} for e in owners]
            assignments = []
            if name == "Fleet telematics portal":
                assignments = [
                    {"appRoleId": role_user_read, "resourceId": graph_sp,
                     "resourceDisplayName": "Microsoft Graph", "principalId": app_id,
                     "principalType": "ServicePrincipal"},
                    {"appRoleId": role_dir_rw, "resourceId": graph_sp,
                     "resourceDisplayName": "Microsoft Graph", "principalId": app_id,
                     "principalType": "ServicePrincipal"},
                    {"appRoleId": role_mail_read, "resourceId": graph_sp,
                     "resourceDisplayName": "Microsoft Graph", "principalId": app_id,
                     "principalType": "ServicePrincipal"},
                ]
            elif name in ("Atlassian Cloud", "Copilot workspace"):
                assignments = [
                    {"appRoleId": role_user_read, "resourceId": graph_sp,
                     "resourceDisplayName": "Microsoft Graph", "principalId": app_id,
                     "principalType": "ServicePrincipal"},
                ]
            paths[base_path + "/appRoleAssignments"] = assignments
            staff = [p for p in org.people if not p.guest][:assigned]
            paths[base_path + "/appRoleAssignedTo"] = [{"principalType": "User", "principalId": p.oid} for p in staff]
        paths["/v1.0/servicePrincipals"] = apps
        for agent_id, _, owners in org.agents:
            paths[f"/v1.0/servicePrincipals/{agent_id}/microsoft.graph.agentIdentity/owners"] = [
                {"id": oid(e)} for e in owners]
        for g in org.groups:
            paths[f"/v1.0/groups/{g['id']}/sites/root"] = self._site(g)
            paths[f"/v1.0/groups/{g['id']}/owners"] = [{"id": oid(e)} for e in g["owners"]]
            paths[f"/v1.0/groups/{g['id']}/members"] = [{"id": oid(e), "@odata.type": "#microsoft.graph.user"}
                                                        for e in g["members"]]
        return paths

    # The Exchange admin API, the mailbox purposes and the usage report.
    def _mailboxes(self) -> list[dict]:
        rows = [{"ExternalDirectoryObjectId": p.oid, "DisplayName": p.name, "UserPrincipalName": p.email,
                 "PrimarySmtpAddress": p.email, "RecipientTypeDetails": "UserMailbox", "GrantSendOnBehalfTo": []}
                for p in self.org.people if not p.guest]
        for alias, name, kind, delegates in self.org.shared_mailboxes:
            address = f"{alias}@{demo_org.DOMAIN}"
            rows.append({"ExternalDirectoryObjectId": demo_org.gid("mailbox", alias), "DisplayName": name,
                         "UserPrincipalName": address, "PrimarySmtpAddress": address, "RecipientTypeDetails": kind,
                         "GrantSendOnBehalfTo": list(delegates)})
        return rows

    def _usage_csv(self) -> bytes:
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["Report Refresh Date", "User Principal Name", "Display Name", "Is Deleted", "Deleted Date",
                         "Created Date", "Last Activity Date", "Item Count", "Storage Used (Byte)",
                         "Issue Warning Quota (Byte)", "Prohibit Send Quota (Byte)",
                         "Prohibit Send/Receive Quota (Byte)", "Deleted Item Count", "Deleted Item Size (Byte)",
                         "Deleted Item Quota (Byte)", "Has Archive", "Report Period"])
        refreshed = (self.org.today - timedelta(days=1)).isoformat()
        gb = 1024 ** 3
        for i, row in enumerate(self._mailboxes()):
            person = self.by_email.get(row["UserPrincipalName"])
            last = self.org.today - timedelta(days=person.last_sign_in_days_ago if person else 2)
            used = (3 + (i * 7) % 44) * gb if i != 5 else int(48.6 * gb)  # one mailbox close to its quota
            writer.writerow([refreshed, row["UserPrincipalName"], row["DisplayName"], "False", "",
                             (self.org.today - timedelta(days=700)).isoformat(), last.isoformat(), 1000 + i * 37,
                             used, 49 * gb, 49.5 * gb, 50 * gb, 0, 0, 30 * gb, "False", 7])
        return out.getvalue().encode()

    def handler(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "demo-token", "token_type": "Bearer",
                                             "expires_in": 3600})
        if host == "outlook.office365.com" and path.endswith("/Mailbox"):
            return httpx.Response(200, json={"value": self._mailboxes()})
        if host == REPORT_HOST:
            return httpx.Response(200, content=self._usage_csv())
        if host != "graph.microsoft.com":
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        if path == "/v1.0/groups" and "isAssignableToRole" in request.url.params.get("$filter", ""):
            return httpx.Response(200, json={"value": [
                {"id": demo_org.gid("role_group", "platform-engineering"), "displayName": "Platform Engineering"},
            ]})
        if path.startswith("/v1.0/reports/getMailboxUsageDetail"):
            return httpx.Response(302, headers={"Location": f"https://{REPORT_HOST}/data/download/demo"})
        if path.endswith("/mailboxSettings"):
            object_id = path.split("/")[3]
            shared = {demo_org.gid("mailbox", alias): kind for alias, _, kind, _ in self.org.shared_mailboxes}
            purpose = {"SharedMailbox": "shared", "RoomMailbox": "room"}.get(shared.get(object_id, ""), "user")
            return httpx.Response(200, json={"userPurpose": purpose, "timeZone": "GMT Standard Time"})
        if path == "/v1.0/sites/oneDrive.getAllSites":
            path = "/v1.0/sites/getAllSites"
        rows = self.paths.get(path)
        if isinstance(rows, dict):
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json={"value": rows or []})

    def client(self) -> HttpClient:
        http = HttpClient(max_retries=0, max_sleep=0)
        http._client = httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=False)
        return http


def demo_tenant_active(db) -> bool:
    """Whether this register was loaded by ``demo-data load`` and its People import still names the demo tenant.

    #1009: the tenant id is published with the source and an admin can type it into the People import, so on its own it
    proves nothing. The marker is written only by that command, at the end of its load."""
    from app.platform.services import app_settings
    from app.register.services import teams

    if teams.directory_config(db).tenant_id != demo_org.TENANT_ID:
        return False
    marker = app_settings.get(db, SETTING, None)
    return isinstance(marker, dict) and marker.get("tenant_id") == demo_org.TENANT_ID


def client_factory(session_factory) -> Callable[[], HttpClient]:
    """The app's ``entra_client_factory``: the demo tenant's answers on a demo register, a real client otherwise."""

    def make() -> HttpClient:
        try:
            with session_factory() as session:
                demo = demo_tenant_active(session)
        except Exception:  # noqa: BLE001 - a register that cannot say is not a demo
            demo = False
        return MicrosoftDemo(demo_org.build(today_utc())).client() if demo else HttpClient()

    return make


# ------------------------------------------------------------------ the connectors
def external_id(kind: str, device: Device) -> str:
    if kind == "vcenter":
        if device.key.startswith("esxi:"):
            return f"host:{demo_org.gid('esxi', device.key)}"
        return f"vm:{demo_org.gid('vm-uuid', device.key)}"
    if kind == "azure":
        return f"vm:{demo_org.gid('azvm-id', device.name)}"
    return demo_org.gid(kind, device.key)


def _seen(org: Org, device: Device, now: datetime) -> datetime:
    if device.assigned_to and device.assigned_to.startswith("oliver.grant@"):
        return now - timedelta(days=21, hours=3)  # the leaver's kit went quiet when he left
    return now - timedelta(hours=1 + (_h(device.key) % 20))


def _azure_cloud_devices(org: Org, now: datetime) -> list[DiscoveredDevice]:
    from app.platform import extensions

    az_helper = extensions.load().capability("connectors.azure_helpers")
    az = org.azure
    if not az or not callable(az_helper):
        return []
    azure = az_helper()
    sub = az["subscription_id"]
    loc = az["location"]
    out: list[DiscoveredDevice] = []
    out.append(azure._cloud_device(
        f"sub:{sub}", f"/subscriptions/{sub}", "subscription", azure.SUBSCRIPTION_TYPE,
        az["subscription_name"], sub, None, now))
    for rg in az["resource_groups"]:
        dev = azure._cloud_device(
            f"rg:{sub}/{rg['name']}", rg["id"], "resource_group", azure.GROUP_TYPE,
            rg["name"], sub, rg["name"], now)
        dev.extra.update({"location": loc, "tags": ["env: prod"]})
        out.append(dev)
    vnet = az["vnet"]
    vdev = azure._cloud_device(
        azure._cloud_external_id(vnet["id"]), vnet["id"], "resource", azure.VNET_TYPE,
        vnet["name"], sub, vnet["rg"], now)
    vdev.extra.update({"location": loc, "tags": ["env: prod"],
                       "address_prefixes": list(vnet["address_prefixes"]),
                       "subnets": [dict(s) for s in vnet["subnets"]]})
    out.append(vdev)
    for res in az["resources"]:
        dev = azure._cloud_device(
            azure._cloud_external_id(res["id"]), res["id"], "resource", res["azure_type"],
            res["name"], sub, res["rg"], now)
        dev.extra.update({"location": loc, "tags": ["env: prod"],
                          "host_names": list(res.get("host_names") or [])})
        if res.get("principal_id"):
            dev.extra["principal_id"] = res["principal_id"]
            dev.extra["depends_on"] = [dict(d) for d in res.get("depends_on") or []]
        if res["azure_type"] == azure.WEB_TYPE:
            dev.extra["connections"] = [dict(c) for c in res.get("connections") or []]
        out.append(dev)
    for pe in az["private_endpoints"]:
        dev = azure._cloud_device(
            azure._cloud_external_id(pe["id"]), pe["id"], "resource", azure.PRIVATE_ENDPOINT_TYPE,
            pe["name"], sub, pe["rg"], now)
        dev.extra.update({"location": loc, "tags": ["env: prod"],
                          "subnet_id": pe["subnet_id"], "targets": [dict(t) for t in pe["targets"]]})
        out.append(dev)
    return out


def discovered(kind: str, org: Org, now: datetime, *, include_cloud: bool = True) -> list[DiscoveredDevice]:
    out = []
    az = org.azure or {}
    vm_gw = az.get("vm_gw") or {}
    for d in org.devices:
        if kind not in d.sources or d.lifecycle_stage != "in_use":
            continue
        extra: dict = {}
        if kind == "intune":
            mobile = d.os_name in ("iOS", "Android")
            extra = {"compliance_state": "noncompliant" if d.eos or (mobile and d.os_version == "11") else "compliant",
                     "is_encrypted": True, "management_agent": "mdm",
                     "owner_type": "company", "enrolled": _iso(datetime.combine(d.purchase_date, datetime.min.time()))}
            if mobile:
                extra["form"] = "mobile"
        elif kind == "defender":
            risk = "High" if d.vulns[0] else ("Medium" if d.vulns[1] else "Low")
            extra = {"health_status": "Active", "onboarding_status": "Onboarded", "risk_score": risk,
                     "exposure_level": risk, "machine_tags": [d.owner_group] if d.owner_group else []}
        elif kind == "vcenter":
            if d.key.startswith("esxi:"):
                extra = {"is_server": True, "form": "esxi_host", "name": d.name, "host_id": d.key.split(":")[1],
                         "connection_state": "CONNECTED", "power_state": "POWERED_ON", "vcenter": VCENTER_HOST,
                         "datacenter": "Slough"}
            else:
                host = next(h for h in org.devices if h.key == d.vm_host)
                extra = {"form": "vm", "name": d.name, "vm_id": f"vm-{100 + _h(d.key) % 900}",
                         "vcenter": VCENTER_HOST, "datacenter": "Slough", "power_state": "POWERED_ON",
                         "cpu_count": 4 if d.criticality and d.criticality >= 3 else 2,
                         "memory_mib": 16384 if d.criticality and d.criticality >= 3 else 8192,
                         "guest_os": d.os_name, "esxi_host": host.name, "esxi_host_ref": external_id("vcenter", host)}
        elif kind == "tenable":
            extra = {"operating_system": d.os_name}
        elif kind == "azure":
            extra = {
                "kind": "vm", "form": "vm", "is_server": True, "resource_id": vm_gw.get("id", ""),
                "resource_name": d.name, "subscription_id": az.get("subscription_id", ""),
                "resource_group": vm_gw.get("rg", ""), "location": az.get("location", "uksouth"),
                "vm_id": vm_gw.get("vm_id", ""), "vm_size": d.model, "power_state": "running",
                "subnet_ids": list(vm_gw.get("subnet_ids") or []),
                "principal_id": vm_gw.get("principal_id"),
                "depends_on": [dict(dep) for dep in vm_gw.get("depends_on") or []],
            }
        out.append(DiscoveredDevice(
            source=kind, external_id=external_id(kind, d), hostname=d.hostname,
            serial_number=d.serial if kind in ("intune", "vcenter") else None,
            entra_device_id=d.entra_device_id if kind in ("intune", "defender") else None,
            ip_addresses=[d.ip] if d.ip else [], manufacturer=d.manufacturer, model=d.model, os_name=d.os_name,
            os_version=d.os_version, last_seen=_seen(org, d, now),
            assigned_user_email=d.assigned_to if kind == "intune" else None,
            is_virtual=d.category == "virtual", extra=extra))
    if kind == "azure" and include_cloud:
        out.extend(_azure_cloud_devices(org, now))
    return out


def security_counts(kind: str, org: Org) -> dict[str, SecurityCounts]:
    out = {}
    for d in org.devices:
        if kind in d.sources and d.lifecycle_stage == "in_use":
            critical, high, medium, low = d.vulns
            out[external_id(kind, d)] = SecurityCounts(critical=critical, high=high, medium=medium, low=low,
                                                       eos=d.eos, eos_upcoming=1 if d.eos == 0 and high > 2 else 0,
                                                       weaknesses=critical + high + medium + low)
    return out


RISKY = [{"name": "Microsoft SQL Server 2016", "vendor": "Microsoft", "reason": "End of support"},
         {"name": "Java 8 Update 202", "vendor": "Oracle", "reason": "End of support"},
         {"name": "7-Zip 19.00", "vendor": "Igor Pavlov", "reason": "Known vulnerabilities"},
         {"name": "WinRAR 6.02", "vendor": "RARLAB", "reason": "Not approved"}]


def software_posture(org: Org) -> dict[str, SoftwarePosture]:
    out = {}
    for n, d in enumerate(org.devices):
        if "defender" in d.sources and d.lifecycle_stage == "in_use":
            unapproved = 1 if n % 11 == 0 else 0
            top = ([RISKY[0]] if "2016" in (d.os_name or "") else []) + ([RISKY[1]] if d.eos else []) + \
                  ([RISKY[3]] if unapproved else [])
            out[external_id("defender", d)] = SoftwarePosture(
                installed_app_count=(70 if d.category == "virtual" else 120) + n % 40, eos_software_count=d.eos,
                unapproved_software_count=unapproved, top_risky=top)
    return out


# Widely used, real products on a deterministic share of the demo's Defender-covered machines. Each entry:
# vendor, title, version, and which machines (by position) run it. No person or organisation is invented.
SOFTWARE = [
    ("Microsoft Corporation", "Microsoft 365 Apps for enterprise", "16.0.17928", lambda n, d: True),
    ("Google LLC", "Google Chrome", "131.0.6778", lambda n, d: n % 10 != 3),
    ("Mozilla", "Mozilla Firefox", "133.0", lambda n, d: n % 3 == 0),
    ("Zoom Video Communications", "Zoom Workplace", "6.2.11", lambda n, d: n % 2 == 0),
    ("Slack Technologies", "Slack", "4.41.105", lambda n, d: n % 3 != 0),
    ("Microsoft Corporation", "Microsoft Teams", "24295.605", lambda n, d: n % 4 == 0),
    ("Adobe", "Adobe Acrobat Reader", "24.005.20320", lambda n, d: n % 2 == 1),
    ("Microsoft Corporation", "Visual Studio Code", "1.95.3", lambda n, d: n % 6 == 0),
    ("Python Software Foundation", "Python 3.12", "3.12.7", lambda n, d: n % 5 == 0),
    ("VideoLAN", "VLC media player", "3.0.21", lambda n, d: n % 7 == 0),
    ("Oracle Corporation", "Java 8 Update 202", "8.0.2020.8", lambda n, d: d.eos > 0 or n % 9 == 0),
    ("RARLAB", "WinRAR", "6.02", lambda n, d: n % 11 == 0),
    ("Sage", "Sage 200 Client", "2024 R2",
     lambda n, d: d.key == "vm:SAGE-01" or (d.subtype == "Laptop" and d.owner in {
         f"grace.patel@{demo_org.DOMAIN}", f"thomas.reid@{demo_org.DOMAIN}", f"aisha.rahman@{demo_org.DOMAIN}",
         f"david.okafor@{demo_org.DOMAIN}"})),
    ("Veeam Software", "Veeam Backup & Replication", "12.2", lambda n, d: d.key == "vm:VEEAM-01"),
    ("Microsoft Corporation", "Microsoft SQL Server 2016", "13.0.6300", lambda n, d: d.key == "vm:WMS-DB-01"),
]


def software(kind: str, org: Org, now: datetime) -> list[DiscoveredSoftware]:
    """The products ``kind`` (Defender, or Intune's discovered apps) reports on the computers it sees."""
    out = []
    for n, d in enumerate(org.devices):
        if kind not in d.sources or d.lifecycle_stage != "in_use" or d.os_name in ("iOS", "Android"):
            continue
        for vendor, title, version, wanted in SOFTWARE:
            if wanted(n, d):
                eos = "past" if kind == "defender" and title.startswith(("Java 8", "Microsoft SQL Server 2016")) else None
                out.append(DiscoveredSoftware(
                    kind, vendor, title, version, external_id(kind, d), last_seen=_seen(org, d, now),
                    end_of_support=eos,
                    first_seen=now - timedelta(days=30 + (_h(d.key + title) % 300))))
    return out


def observed_hunting_rows(org: Org, today: date) -> list[dict]:
    """Deterministic Defender advanced hunting rows for active/pending observed server connections."""
    by_key = {d.key: d for d in org.devices}
    rows: list[dict] = []
    for obs in org.observed_connections:
        if obs.get("state") == "fading":
            continue  # last seen >30 days ago; intentionally absent from the 14-day hunting window
        src = by_key.get(obs["src"])
        dst = by_key.get(obs["dst"])
        if not src or not dst or not dst.ip:
            continue
        per_day = max(1, obs["count"] // max(1, obs["days"]))
        for offset in range(obs["days"]):
            day = (today - timedelta(days=offset)).isoformat()
            rows.append({
                "day": day, "device_id": external_id("defender", src), "device_name": src.hostname or src.name,
                "direction": "out", "peer_ip": dst.ip, "port": obs["port"],
                "process": obs["process"], "peer_host": dst.hostname or "", "count": per_day,
            })
    return rows


def connector(kind: str, settings: dict, secrets: dict, client=None, today: date | None = None) -> base.Connector:
    """The demo connector for one connection of ``kind`` (an instance of the real class, so pages read it alike)."""
    from app.connectors import registry

    if kind not in DEMO_KINDS:
        raise ValueError(f"no demo connector for {kind!r}")
    real = registry.get_connector_class(kind)
    org = demo_org.build(today or today_utc())

    class Demo(real):  # type: ignore[misc, valid-type]
        # An empty inventory would confirm absence, so only the tools with demo software provide one: Defender, and
        # Intune when its own setting (discovered_apps) turned it on.
        provides_software = kind == "defender"
        inventory_complete = False

        def fetch_devices(self):
            include_cloud = (self.settings.get("cloud_resources") or "no") == "yes" if kind == "azure" else False
            return discovered(kind, org, utcnow(), include_cloud=include_cloud)

        def fetch_software(self):
            if not self.provides_software:
                return
            yield from software(kind, org, utcnow())
            self.inventory_complete = True

        def fetch_security_counts(self):
            return security_counts(kind, org) if kind in ("defender", "tenable") else None

        def fetch_software_posture(self):
            return software_posture(org) if kind == "defender" else None

        def fetch_observed_connections(self):
            if kind != "defender":
                return [], False
            return observed_hunting_rows(org, org.today), False

        def scope_seen(self):
            return None

        def test(self) -> str:
            return "Connected: demo data (no vendor is called)"

    Demo.__name__ = f"Demo{real.__name__}"
    return Demo(settings, secrets, client=client)
