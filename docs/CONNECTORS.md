# Connect your systems

Start with [Intune](#microsoft-intune) for devices or [Microsoft Entra ID](#people-from-microsoft-entra-id) for people. Sign in to Assizio as an administrator.

**Verified against a real tenant or server** — Verified read-only against a live Microsoft 365 Business Premium tenant: Microsoft Intune (managed devices and discovered apps), Microsoft Entra ID people import (including leaver sign-in disable/re-enable deltas), Microsoft 365 licences, Microsoft 365 directory (without `AuditLog.Read.All` / Entra ID P1+), SharePoint, Exchange Online (Graph usage report and mailbox type fallback; Exchange Admin API delegation certificate path not yet live-verified), Microsoft Defender for Endpoint / Defender for Business (devices, Entra ID correlation onto Intune assets, per-machine software inventory fallback, weakness counts, top risky software, and portal deep links; bulk export EOS counts and optional Advanced Hunting require Defender for Endpoint P2), and Azure Resource Graph query execution (verified against a tenant with zero subscriptions; populated subscriptions and managed-identity RBAC links not yet live-verified). Check a small sample of imported records against the source before relying on the results.

**Synthetically tested** — Lenovo warranties, Tenable Vulnerability Management, Freshservice contracts, Darktrace NETWORK, VMware vCenter, Microsoft Configuration Manager, Snow License Manager and file-based SaaS sources remain synthetically tested. Tests for Azure, vCenter, Configuration Manager and Snow have also used local test servers.

## Microsoft Intune

1. In a tenant with an Intune licence, open **Microsoft Entra ID → App registrations → New registration**. Name the app, select accounts in this directory only and register it. Copy the directory (tenant) ID and application (client) ID.
2. Under **API permissions**, choose **Add a permission → Microsoft Graph → Application permissions**. Add `DeviceManagementManagedDevices.Read.All` and have a tenant administrator grant admin consent.
3. Under **Certificates & secrets**, create a client secret. Copy the **value** while it is visible. The secret ID will not work.
4. In Assizio, open **Settings → Connectors** and choose **Set up** for Microsoft Intune. Give the connection a unique name and enter the tenant ID, client ID and secret value. Leave **Import discovered apps** off for a device-only import.
5. Choose **Save changes**, then **Test**. If access is refused, check the tenant, secret expiry and admin consent for the application permission.
6. Choose **Enable**, then **Sync now**. On **Connectors**, open **More → Runs** for the result. Compare a device’s serial number in **All assets** with Intune. If the run was partial, review the failed step before treating a missing device as retired.

## People from Microsoft Entra ID

1. Follow steps 1 to 3 above for a separate app, using the Microsoft Graph application permission `User.Read.All` in place of the Intune permission. Grant admin consent. An Intune licence is unnecessary for people.
2. Open **Settings → People and sign-in → People import**. Enter the tenant ID, client ID and secret value. Choose **Save settings**, then **Import now**.
3. Check **People** and **Teams**. Departments become teams. The import does not set local passwords. Guests and accounts without a usable address are skipped. Disabled accounts are not added.

To let people use their work accounts, [set up Microsoft sign-in](SSO.md) separately.

## Microsoft 365 licences

Add the Graph application permission `LicenseAssignment.Read.All` to the People import app and grant admin consent again. Keep `User.Read.All` to see who holds each licence. Open **Licences**, choose **Import now** and compare the assigned numbers with Microsoft 365.

## Lenovo warranty lookups

Get a client ID from Lenovo. Open **Settings → Connectors → Warranty lookups**, enter the ID, switch on Lenovo and save. **Test connection** checks the ID without sending a device serial number.

**Look up now** and scheduled lookups send eligible Lenovo hardware serial numbers to Lenovo. Check the dates on a device. Dates entered by hand are kept unless you enable **Replace dates people typed**.

## How devices are matched

Assizio checks the existing source record first, then the Entra device ID, serial number, MAC address and short hostname. If several records match at the same step, Assizio creates a discovered asset with a note for review. It never automatically merges two existing assets.

## Upcoming paid integrations

These connections require separate software and a signed licence. They are unavailable in the Core 4.6.0 download.

### Intelligence

For the following products, choose **Set up** under **Settings → Connectors**. Enter the details below, save and test the connection, then choose **Enable** and **Sync now**. For private servers, use the HTTPS hostname on the certificate and supply the trusted certificate where required.

| Product | What to set up |
| --- | --- |
| Microsoft Defender for Endpoint | Grant the [Defender permissions](#microsoft-permissions-by-option) and enter the tenant ID, client ID and secret. |
| Azure | Give the app Reader on the subscriptions you want to import. Enter the tenant ID, client ID and secret. List subscription IDs to narrow the import. |
| Tenable Vulnerability Management | Enter the access and secret keys of a user with the Basic role or higher and Can View on the relevant assets. |
| VMware vCenter | Enter the vCenter address and credentials for a dedicated account with Read-only on the root object and **Propagate to children** selected. |
| Microsoft Configuration Manager | Enter the SMS Provider address and a domain account with Read-only Analyst access to All Systems. |
| Snow License Manager | Enter the SLM web address, customer ID and credentials for a dedicated account with the API Users role. Schedule imports outside maintenance hours. |

For **Freshservice**, open **Freshservice**, enter the domain and an API key with access to contracts, select **Sync contracts** and save. Choose **Sync contracts now** and check **Contracts**. Enabling this read-only import turns off manual contracts unless you re-enable them under **Modules and modes**.

For **Darktrace NETWORK**, open **Settings → Connectors → Software sources**. Choose **Connect Darktrace NETWORK by API**, select an active on-site collector and enter the appliance HTTPS address. Save, then add the read-only API tokens under **Enable or replace read-only API access**. Leave client device IDs blank for inventory only.

For **Snow SaaS**, **Harmonic** and **Microsoft Defender for Cloud Apps**, choose **Register a file source** under **Software sources**. Select the source under **Governance → Review software evidence** to import prepared files. These are file imports without a live connection.

## Microsoft permissions by option

For **Defender for Endpoint** in Intelligence, grant `Machine.Read.All` and `Software.Read.All` on the Defender for Endpoint API with admin consent. The optional **Observe server connections** setting also needs Graph `ThreatHunting.Read.All`, which covers all advanced hunting tables.

### Identity

Use the People import app. Add only the application permissions needed for the selected import and grant admin consent after each change.

- **Microsoft 365 directory** uses Graph `User.Read.All`, `RoleManagement.Read.Directory`, `Application.Read.All`, `Directory.Read.All` and `AgentIdentity.Read.All`. Last sign-in times and service principal sign-ins also need `AuditLog.Read.All` and Entra ID P1 or P2; PIM eligible roles use `RoleEligibilitySchedule.Read.Directory` (Entra ID P2) and role-assignable security group expansion uses `GroupMember.Read.All`.
- **SharePoint** uses Graph `Sites.Read.All` for sites and `GroupMember.Read.All` for group membership and owners.
- **Exchange Online** uses Graph `Reports.Read.All` and `MailboxSettings.Read`. Follow the instructions in mailbox settings for Exchange permissions, the certificate and role assignments before importing delegation details.

## Microsoft Defender for Endpoint

On Microsoft Defender for Business (Microsoft 365 Business Premium), Microsoft's bulk software assessment export endpoints return empty lists even after devices are onboarded. When both bulk export endpoints return no rows, Assizio automatically falls back to the per-machine software inventory API (`GET /api/machines/{id}/software`, using the same `Software.Read.All` permission) for up to 500 onboarded devices. This populates installed software counts, weakness totals and top risky software, but does not return software version strings or end-of-support (EOS) status, so the EOS badge is omitted on those devices.

Leave **Observe server connections** off if you only need devices and software. If you enable it, check that your subscription includes Defender for Endpoint P2 advanced hunting (`ThreatHunting.Read.All`); on Business Premium, advanced hunting returns `403` and is skipped without failing the device sync. Check the daily observation result separately from the device sync.

## Azure resource coverage

Use **Import Arc-enabled servers** for machines managed through Azure Arc. **Import cloud resources** adds subscriptions, resource groups, App Service apps, SQL databases, PostgreSQL and MySQL servers, Cosmos DB accounts, Key Vaults and Storage accounts.

When checking network and service links in Azure, look for virtual networks (`Microsoft.Network/virtualNetworks`), private endpoints (`Microsoft.Network/privateEndpoints`) and Service Connector links (`Microsoft.ServiceLinker/linkers`).

## Trademarks

Microsoft, Azure, Defender and Intune are trademarks of the Microsoft group of companies. Lenovo, Tenable, VMware, vCenter, Flexera, Snow, Freshservice, Darktrace and Harmonic are trademarks of their owners. Assizio works with these products and is not made or endorsed by their owners.
