# Connect your systems

Sign in as an administrator and check which company will receive the data. Start with one source and compare a few records against it before scheduling imports.

| What you want to check | Where to start | Package |
| --- | --- | --- |
| Who has a device or a licence? | [Intune](#microsoft-intune), [Entra people](#people-from-microsoft-entra-id) and [Microsoft 365 licences](#microsoft-365-licences) | Core |
| What runs in the cloud? | [AWS](#amazon-web-services) and [Azure](#azure-resource-coverage) | Intelligence |
| Which accounts are enabled? | [Okta](#okta) and [Google Workspace](#google-workspace) | Intelligence |
| Which machines have encryption or protection gaps? | [Jamf Pro](#jamf-pro), [FleetDM](#fleetdm) and [Falcon](#crowdstrike-falcon) | Intelligence |
| Which vulnerabilities need attention? | [Tenable and Defender findings](#security-findings-in-intelligence) | Intelligence |
| Who should keep access? | [Directory permissions](#microsoft-permissions-by-option) and [certifications](#scheduled-access-reviews-in-assizio-intelligence) | Intelligence |

**Validation scope.** [Check the evidence behind each connector](#validation-scope) before relying on a result. Some options have only been exercised with synthetic responses.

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

## How devices are matched

Assizio looks for the connection’s existing source record first. Where available, it then checks the Entra device ID, BIOS UUID, cloud instance ID, endpoint agent ID and serial number, in that order. Some sources also use a MAC address or short hostname. AWS, Jamf Pro, FleetDM and Falcon skip those weaker matches. Private networks can reuse either value.

Matching stays within the connection’s company. An ambiguous match can produce a separate discovered asset for review. A contradictory identifier on an already linked device can stop the import. Compare the source record and hardware identifiers before merging anything. A sync never automatically merges two existing assets.

## Commercial connections

Assizio Intelligence requires the commercial container image and a signed licence. The public Core package does not include commercial connectors. The following instructions apply only when Assizio Intelligence is installed and licensed.

### First sync in Intelligence

1. Open **Settings → Connectors → Add connector** and choose the product. Give the connection a unique name. For another account, directory or hosted tenant, use **Add another connection**.
2. Enter the details below and choose **Save changes**. Keep credentials in their dedicated fields. For private servers, use the HTTPS hostname on the certificate and supply the trusted certificate where required.
3. Choose **Test connection** or **Test**. A test can succeed with only a sample. Choose **Enable**, then **Sync now** to check the full import.
4. Open **Runs** and compare the time and coverage of the last successful observation with the latest attempt. On a partial run, check each section before concluding that software, access or protection has changed. Resolve denied access or wait for a rate limit to clear, then sync again.

On the six connections below, leave a saved credential blank to keep it, or enter its replacement. To remove access, disable the connection, clear all saved credentials together and revoke the old credentials at the provider. A connection retains its original source after import, even when disabled.

| Connection | Read-only setup |
| --- | --- |
| [Amazon Web Services](#amazon-web-services) | Select commercial regions and supply dedicated credentials. IAM is optional. |
| [Okta](#okta) | Enter the organisation URL and ID. Choose an API token or a service app. |
| [Google Workspace](#google-workspace) | Enter the customer ID and delegated service account details. |
| [Jamf Pro](#jamf-pro) | Supply the cloud tenant address and an API client with Read Computers permission. |
| [FleetDM](#fleetdm) | Supply the cloud tenant address and a token for hosts and software. |
| [CrowdStrike Falcon](#crowdstrike-falcon) | Select a commercial region and enter the customer ID and a Hosts read API client. |

### Other Intelligence sources

| Product | What to set up |
| --- | --- |
| Microsoft Defender for Endpoint | Grant the [Defender permissions](#microsoft-permissions-by-option) and enter the tenant ID, client ID and secret. |
| Azure | Give the app Reader on the subscriptions you want to import. Enter the tenant ID, client ID and secret. List subscription IDs to narrow the import. |
| Tenable Vulnerability Management | Use a dedicated account with Can View on the assets. Exports require at least the Basic role or the `VM.VM_EXPLORE.VM_EXPLORE.EXPORT` privilege. Enter the access and secret keys. |
| VMware vCenter | Enter the vCenter address and credentials for a dedicated account with Read-only on the root object and **Propagate to children** selected. |
| Microsoft Configuration Manager | Enter the SMS Provider address and a domain account with Read-only Analyst access to All Systems. |
| Snow License Manager | Enter the SLM web address, customer ID and credentials for a dedicated account with the API Users role. Schedule imports outside maintenance hours. |

On the **Freshservice** settings page, enter the domain and an API key with access to contracts, select **Sync contracts** and save. Choose **Sync contracts now** and check **Contracts**. Enabling this read-only import turns off manual contracts unless you re-enable them under **Modules and modes**.

For **Darktrace NETWORK**, open **Settings → Connectors → Observed connections**. Choose **Connect Darktrace NETWORK by API**, select an active on-site collector and enter the appliance HTTPS address. Save, then add the read-only API tokens under **Enable or replace read-only API access**. Leave client device IDs blank for inventory only.

For **Snow SaaS**, **Harmonic** and **Microsoft Defender for Cloud Apps**, choose **Register a file source** under **Settings → Connectors → Software sources**. Open **Governance → Review software evidence → Import activity** and select the reporting connection. Use a prepared version 1 JSON file with up to 5,000 rows and a maximum size of 4 MiB. Exclude prompts, messages and browsing history. These imports need no live connection.

## Amazon Web Services

1. Enter one or more supported commercial regions separated by commas or spaces, for example `eu-west-2, eu-west-1`. Enter the optional **Expected AWS account ID** to check all 12 digits before import. After the first inventory, use a new connection for a different account.
2. Enter the access key ID and secret access key. Temporary credentials also require a session token. Replace them before expiry. Clear the token when switching to a long-term key.
3. Allow access to AWS STS in the first region for `GetCallerIdentity`. Grant `ec2:DescribeInstances` in each selected region. To switch on **Read IAM roles, users and key ages**, also grant `iam:ListRoles`, `iam:ListUsers` and `iam:ListAccessKeys`.
4. Test, enable and sync. Compare the account and EC2 count in **Latest sync** with AWS. A failed regional request or no instances across all regions leaves the previous inventory in place. If some regions are empty, check the run notes before treating earlier instances as gone.

A sync accepts up to 100,000 EC2 instances. Optional IAM reads support up to 5,000 roles and 5,000 users. The test can check key access only if a user is available. **IAM evidence** shows the age and status of keys on the observation date. Policies, effective permissions and last use remain unknown. With Assizio Intelligence, review active keys over 180 days old in the workload inventory.

## Okta

Use the HTTPS organisation address on `okta.com`, `oktapreview.com` or `okta-emea.com`, without the admin suffix or a path. Enter the organisation ID beginning with `00o`.

- **API token** is the default. Use a dedicated read-only administrator token.
- For a service app, select **Private key JWT**. Supply JSON containing only `client_id`, `key_id` and an RSA `private_key` in PKCS#8 format. Grant `okta.orgs.read` and `okta.users.read`. Add `okta.groups.read` for groups and `okta.apps.read` for applications. Assign only the read permissions needed on the selected resources. Re-enter the credential when changing authentication methods.

Groups and applications are on by default. Turn off any unneeded reads. Applications include assignments, grants and signing key dates where available. **Check enrolled factors for active users** is off by default. Enrolment alone cannot show whether a factor is required. Okta administrator roles are unavailable. After syncing, check a known active and a deprovisioned account under **Directory accounts**.

## Google Workspace

Set up a dedicated service account with domain-wide delegation for the Admin SDK Directory API. Enter the Google customer ID beginning with `C`, the service account JSON key and the delegated administrator email. The administrator needs access to the data requested. Authorise each required scope by adding the suffix below to `https://www.googleapis.com/auth/admin.directory.` including the final dot.

| Read | Scope suffixes | Default |
| --- | --- | --- |
| Customer and accounts | `customer.readonly`, `user.readonly` | Required |
| Groups and memberships | `group.readonly`, `group.member.readonly` | On |
| Administrator role assignments | `rolemanagement.readonly` | On |
| OAuth app grants | `user.security` | Off |

**Get approval before enabling OAuth app grants.** Google requires the broader `admin.directory.user.security` scope to list grants. Assizio only reads this data. Check **Latest sync** for any permissions the test did not exercise, then expand an account to compare membership and MFA evidence.

### Reading both directories

Okta and Google Workspace tests verify the tenant and sample accounts. The full sync can create a person for a new, unique address. It does not grant register sign-in or automatically link an existing person by email. Group and application links show direct relationships. An account missing from a later import does not prove someone has left. With Assizio Intelligence, inspect the imported workloads and grants under **Inventory → Directory**.

Each directory supports up to 100,000 accounts, 10,000 groups and 10,000 applications. When a section requires one request per account, group or app, Assizio checks up to 5,000 such records. Check **Latest sync** for earlier observations, missing permissions or a limit reached. A missing optional section can leave earlier evidence visible with its original date.

## Jamf Pro

Use the Jamf Cloud address, for example `https://example.jamfcloud.com`. Create a dedicated API client with **Read Computers** permission and enter its client ID and client secret. The test reads the computer list. Sync to check a Mac’s serial number, macOS version, last contact, FileVault status and installed applications. Mixed or missing FileVault status leaves encryption unknown. The connector does not request recovery keys.

## FleetDM

Use the Fleet Cloud address, for example `https://example.fleetdm.com`. Enter a dedicated read-only API token with access to hosts and software. After testing the host list, sync and compare a Mac or Linux host with the source. Other platforms are skipped. Key escrow alone cannot establish disk encryption.

A sync requests software details for up to the first 5,000 supported hosts in ID order. A failed detail request can stop later requests while leaving the independent host summaries available. Check the first failure in **Runs** before investigating missing software on several machines.

For both Jamf Pro and FleetDM, use the hosted tenant address without a path, custom port or credentials. Each list supports up to 50,000 devices. An empty or incomplete application list cannot confirm removal. Check the source inventory date and the latest observations on the asset.

## Microsoft permissions by option

For **Defender for Endpoint** in Intelligence, grant the Defender application permissions `Machine.Read.All` and `Software.Read.All` with administrator consent. Grant the additional permissions below only for options you use, with administrator consent on the named API.

| Option | API | Application permission |
| --- | --- | --- |
| Observe server connections | Microsoft Graph | `ThreatHunting.Read.All`, which covers all advanced hunting tables |
| Collect individual CVEs from Defender TVM | Defender for Endpoint | `Vulnerability.Read.All` |
| Check SMS sign-in on Entra accounts (Assizio Intelligence) | Microsoft Graph | `UserAuthenticationMethod.Read.All` |

### Microsoft 365 directory, SharePoint and Exchange (Assizio Intelligence)

Use the People import app. Add only the application permissions needed for the selected import and grant admin consent after each change.

- **Microsoft 365 directory** uses Graph `User.Read.All`, `RoleManagement.Read.Directory`, `Application.Read.All`, `Directory.Read.All` and `AgentIdentity.Read.All`. Last sign-in times and service principal sign-ins also need `AuditLog.Read.All` and Entra ID P1 or P2. PIM eligible roles use `RoleEligibilitySchedule.Read.Directory` (Entra ID P2) and role-assignable security group expansion uses `GroupMember.Read.All`.
- **SharePoint** uses Graph `Sites.Read.All` for sites and `GroupMember.Read.All` for group membership and owners.
- **Exchange Online** uses Graph `Reports.Read.All` and `MailboxSettings.Read`. Follow the instructions in mailbox settings for Exchange permissions, the certificate and role assignments before importing delegation details.

## Scheduled access reviews in Assizio Intelligence

1. As an unrestricted company administrator, open **Governance → Certifications → New campaign**. Pick a scope, a due date and **Once**, **Quarterly** or **Annually**. Narrow the scope if it exceeds 5,000 items. For a saved directory view, only privileged human accounts qualify alongside eligible non-human identities.
2. Choose **Launch campaign**. Check the assigned owners and reassign outstanding items where needed. A privileged person’s account needs an independent administrator. The worker runs `certifications-due` daily at 03:10 in the register’s time zone and rechecks scope and reviewers for each repeat.
3. Reviewers open **My items**, confirm their identity and choose **Certify**, **Scope down** or **Decommission**. Enter a reason without credentials. For eligible applications, **Scope down** offers a choice of reduced permissions or client secret rotation.
4. Carry out authorised changes in the source system. A decision leaves access unchanged. A later Entra import can verify reduced access, replacement of the previous secrets or disabled sign-in. Missing data and sources without a verification feed leave follow-up open.
5. Confirm your identity in the campaign to **Export CSV** or **Print or save PDF**. Keep the evidence in restricted storage.

For an AI review, open **Inventory → AI agents & MCP**. Inspect the sponsor, permissions, authentication and last activity before choosing **Start a review**. Intelligence adds visible Assizio assistant grants and reviewed usage evidence where available. A reported sighting does not establish permission or individual use.

## Managed SaaS approval in Intelligence

In **Governance → Review software evidence**, verify the operator, register the service and choose **Match an Entra application**. Use the verified client ID or a reviewed object ID for that tenant. Check that one application matches the product and has a linked asset in the same company. The policy uses Microsoft 365 directory evidence imported by Assizio Intelligence.

An unrestricted administrator can open **Settings → Connectors → Software sources → Change Entra policy** for their company. The policy starts off. Choose the application status, assignment requirement and excluded product families before confirming. Enabling it also checks existing reviewed matches. An approval covers internal use only. A recorded refusal takes precedence. Review a disabled, missing or changed match in the approval history. Turning the policy off preserves this history.

## Security findings in Intelligence

Open **Governance → Exposures**, filter by severity or status and select a finding. Compare **First seen** with **Most recent evidence**. Expand **Evidence and due date** to see the source, deadline and any CVE details. Use the linked record and the assigned owner to plan the next action.

- **Tenable** uses its default 30-day export window. An explicit dated fix is required to clear an individual CVE. Partial count data leaves the earlier device measurement in place. A vulnerability without a CVE can still contribute to the device totals.
- **Defender** collects individual CVEs only when you enable **Collect individual CVEs from Defender TVM** after granting the [optional permission](#microsoft-permissions-by-option). Permission denial or throttling preserves software inventory. Run a full sync to test the extra permission. A later complete read must cover the same native device to confirm remediation.
- **Register and device checks** cover certificates, MFA and single sign-on for cloud services, disk encryption, Falcon prevention and software support. The worker runs `exposure-checks` daily at 02:15 in the register’s time zone before the Governance Inbox refresh.
- **Entra checks** in Assizio Intelligence cover privileged guests, inactive accounts, workload ownership, credential expiry and privileged OAuth grants. The scheduled SMS check reads explicit sign-in state for in-scope accounts and stores no phone numbers. Administrator MFA capability uses `AuditLog.Read.All`. Missing access leaves these measurements unknown.

On an open finding, an unrestricted company administrator can choose **Add exception**, record a reason and set the last UTC day within the next 365 days. If still in scope and unresolved, the finding reopens after that day. Exceptions and disabled checks never count as fixes. Repeated evidence updates the same finding. A recurrence preserves its first observation date and starts a new response period.

As an unrestricted company administrator, open **Settings → Findings**. Choose a check to adjust its scope, severity, threshold where available, grace period and response time. Choose **Add saved query** for a shared asset query. Each matching asset can generate a finding. After a query changes, review it in **Query builder** and save the settings again to resume checks. Private queries cannot become company checks.

## Microsoft Defender for Endpoint

On Microsoft Defender for Business (Microsoft 365 Business Premium), Microsoft's bulk software assessment export endpoints return empty lists even after devices are onboarded. When both bulk export endpoints return no rows, Assizio automatically falls back to the per-machine software inventory API (`GET /api/machines/{id}/software`, using the same `Software.Read.All` permission) for up to 500 onboarded devices. This populates installed software counts, weakness totals and top risky software, but does not return software version strings or end-of-support (EOS) status, so the EOS badge is omitted on those devices.

Leave **Observe server connections** off if you only need devices and software. If you enable it, check that your subscription includes Defender for Endpoint P2 advanced hunting (`ThreatHunting.Read.All`). On Business Premium, advanced hunting returns `403` and is skipped without failing the device sync. Check the daily observation result separately from the device sync.

## CrowdStrike Falcon

Create a dedicated Falcon API client with **Hosts read** permission only. Under **Settings → Connectors**, choose **CrowdStrike Falcon**. Select the commercial region (`us-1`, `us-2` or `eu-1`) and enter the 32 hexadecimal characters of the customer ID without its checksum. Enter the API client ID and secret. The register encrypts both credentials and uses the fixed HTTPS address for that region. It reads inventory directly and takes no action on hosts.

Save and choose **Test connection** to verify a host belongs to the selected customer. Choose **Enable** and **Sync now** to import devices. After the first inventory, use a separate connection to change the customer or region. To rotate a credential, enter its replacement and save. Clear both credentials together to remove access.

**Latest sync** separates sensor contact from the time of import. Expand a device to see its sensor version, functionality and prevention policy. An applied policy cannot guarantee that a device blocks every threat. The register does not infer vulnerability counts from Falcon. A coverage policy requiring Falcon counts a device only with recent contact, normal functionality and confirmed prevention policy application.

Each sync supports up to 50,000 hosts, with up to 1,000 host IDs per page and 500 hosts per detail request. If no hosts are returned, check the region, customer ID and client permissions. Missing or inconsistent batches stop the import. A partial import can retain earlier readings with their original dates. Coverage policies withhold conclusions during failed or incomplete imports.

## Azure resource coverage

Use **Import Arc-enabled servers** for machines managed through Azure Arc. **Import cloud resources** adds subscriptions, resource groups, App Service apps, SQL databases, PostgreSQL and MySQL servers, Cosmos DB accounts, Key Vaults and Storage accounts.

When checking network and service links in Azure, look for virtual networks (`Microsoft.Network/virtualNetworks`), private endpoints (`Microsoft.Network/privateEndpoints`) and Service Connector links (`Microsoft.ServiceLinker/linkers`).

## Limits

The default sync deadline is three hours (`CONNECTOR_SYNC_DEADLINE_SECONDS`). The default maximum response is 256 MiB (`CONNECTOR_MAX_RESPONSE_MB`). Individual connectors can impose lower limits. If a sync stops, check **Runs** for the failed step and the last complete observation before retrying. **Counts as seen for (days)** defaults to 30 where offered. A recent inventory entry alone cannot establish that a sensor is working.

## Validation scope

**Read-only live checks** used a Microsoft 365 Business Premium tenant for Intune devices and discovered apps, Entra people and account state changes, licences, directory data without premium sign-in logs, SharePoint and Exchange usage and mailbox type fallback. Defender checks covered devices, correlation to Intune, per-machine software, weakness counts, risky software and portal links. An Azure Resource Graph query ran against a tenant with no subscriptions.

**Synthetic checks** cover AWS, Okta, Google Workspace, Jamf Pro, FleetDM, Falcon, Tenable, Freshservice contracts, Darktrace NETWORK, vCenter, Configuration Manager, Snow License Manager and file-based SaaS sources. The individual CVE feeds, SMS checks and certification verification also need validation in your own environment. The live checks above did not cover Exchange delegation by certificate, populated Azure subscriptions, managed identity role links or Defender’s premium export and hunting options.

## Trademarks

Microsoft, Azure, Defender and Intune are trademarks of the Microsoft group of companies. AWS, Okta, Google Workspace, Jamf Pro, FleetDM, CrowdStrike Falcon, Tenable, VMware, vCenter, Flexera, Snow, Freshservice, Darktrace and Harmonic are trademarks of their owners. Assizio works with these products and is not made or endorsed by their owners.
