"""The connector help pages (2.48.0, help rewrite): one entry per page at /help/connectors/<kind>.

Every permission name, setting, endpoint and command here is taken from docs/DEPLOY.md, docs/CONNECTORS.md or
the code, word for word where a name is given. Where those do not say something, it is left out. The help test
(tests/test_help_rewrite.py) checks the permission names against docs/DEPLOY.md.

Each entry: title, index (the line on the help index), intro, reads, needs (a list: permissions, keys and
settings), test, fails (a list: what to do when a sync fails), notes (optional), microsoft (True for the
Microsoft products, which carry the trademark line).
"""

from __future__ import annotations

from app.platform.services import entitlements

_MS_MARKS = ("Microsoft, Azure, Configuration Manager, Defender, Entra, Intune and Microsoft 365 are trademarks of "
             "the Microsoft group of companies. The register works with these products and is not made or endorsed "
             "by Microsoft.")

# The Microsoft 365 imports have no connector kind of their own: each names its module here ("" is Assizio Core).
_IMPORT_MODULES: dict[str, str] = {
    "people-import": "", "licences": "",
    "directory": entitlements.INTELLIGENCE,
    "sharepoint": entitlements.INTELLIGENCE,
    "mailboxes": entitlements.INTELLIGENCE,
}
# Who to ask, on a register we host and on one the organisation runs itself (#1006).
_ASK_SUPPORT = "contact our support team"
_ASK_SERVER = "ask the person who looks after this register's server"

CONNECTOR_PAGES: dict[str, dict] = {
    "defender": {
        "title": "Microsoft Defender for Endpoint",
        "index": "Devices onboarded to Defender, with their operating system, addresses and installed software.",
        "intro": "The Defender connector copies the devices that Defender for Endpoint has onboarded into the register.",
        "reads": (
            "Each onboarded device: its name, operating system and version, IP and MAC addresses, the last time it was "
            "seen, its health and onboarding status, risk score, exposure level and Entra device ID. Defender does not "
            "report a serial number, so devices are matched on the Entra device ID first. The connector also reads each "
            "device's installed software, and counts the software past end of support and the software reaching it "
            "soon for the trend graphs. To see individual vulnerabilities in Governance, Exposures, switch on "
            "Collect individual CVEs from Defender TVM. This is off by default. Separately, if you switch on "
            "Observe server connections, a daily "
            "job reads which servers connected to which over the last 14 days, and sends what it finds to "
            "Suggestions for a person to accept or dismiss."
        ),
        "needs": [
            "An app registration in Microsoft Entra ID, with the application permissions Machine.Read.All and "
            "Software.Read.All, and admin consent granted for them.",
            "The directory (tenant) ID, the application (client) ID and a client secret. The secret is encrypted and "
            "never shown again.",
            "Microsoft limits Defender to 100 calls a minute for machines and 30 a minute for software.",
            "For individual CVEs, grant the Defender for Endpoint application permission Vulnerability.Read.All "
            "with admin consent. Device and software inventory can run without it.",
            "Only for Observe server connections: one more Microsoft Graph application permission on the same app "
            "registration, ThreatHunting.Read.All, with admin consent. It reads every advanced hunting table, but the "
            "register asks only for server network connections, once a day, and keeps totals for each day, never the "
            "events. A tenant without the permission or the device tables is told so on the connection page, and "
            "the sync is not affected.",
        ],
        "test": (
            "Save the settings, then choose Test. The register requests a token and then reads one device, and the "
            "message says that Defender for Endpoint is reachable, or what failed. To check TVM access, enable the "
            "connection, choose Sync now and review the latest run."
        ),
        "fails": [
            "Check that Machine.Read.All and Software.Read.All are granted with admin consent on the app registration.",
            "Check the client secret. Entra shows a new secret only once. A secret lasts at most 24 months and Microsoft "
            "recommends less than 12, so enter a new one before the old one expires.",
            "If the software counts cannot be collected, the devices still update and the run says so. The previous "
            "counts are kept, with their own time.",
            "If TVM access is denied, check the permission and consent. For a rate limit, retry later. "
            "A partial read cannot close a finding. Check for a later complete assessment of that device.",
            "Each run appears in the connection's run history, under Runs in its row menu on the Connectors page, "
            "and in the audit log.",
        ],
        "microsoft": True,
    },
    "intune": {
        "title": "Microsoft Intune",
        "index": "Devices managed by Intune, with serial number, model, primary user and compliance.",
        "intro": "The Intune connector copies the devices that Intune manages into the register.",
        "reads": (
            "Each managed device: its name, serial number, model, operating system and version, primary user, Wi-Fi and "
            "Ethernet MAC addresses, last sync time, compliance state and whether it is encrypted. Intune devices are "
            "matched to Defender devices on the Entra device ID. Switch on Import discovered apps to read the "
            "applications Intune has discovered on each device as well. It is off by default, and Intune can take up "
            "to seven days to refresh the report behind it."
        ),
        "needs": [
            "An app registration in Microsoft Entra ID, with the Microsoft Graph application permission "
            "DeviceManagementManagedDevices.Read.All and admin consent granted for it.",
            "An Intune licence in the tenant.",
            "The directory (tenant) ID, the application (client) ID and a client secret. The secret is encrypted and "
            "never shown again.",
        ],
        "test": (
            "Save the settings, then choose Test. The register requests a token and then reads one managed device, and "
            "the message says what was reached or which step failed."
        ),
        "fails": [
            "If the sync reports an access error, check that DeviceManagementManagedDevices.Read.All is granted with "
            "admin consent, and that the tenant has an Intune licence.",
            "Check the client secret and its expiry date, as for the Defender connector.",
            "Each run appears in the connection's run history and in the audit log.",
        ],
        "microsoft": True,
    },
    "tenable": {
        "title": "Tenable Vulnerability Management",
        "index": "Scanned assets, including network devices without an agent, and their open vulnerabilities.",
        "intro": "The Tenable connector copies the assets Tenable has scanned into the register, with their open "
                 "vulnerabilities counted per device.",
        "reads": (
            "Scanned hosts, including network devices without an agent: host names, IP and MAC addresses, the operating "
            "system, the serial number of a network device, up to 20 tags, and the last time the asset was seen. Web "
            "applications are skipped. Tenable exports vulnerabilities found or fixed in the last 30 days. "
            "Device counts include open and reopened vulnerabilities from low to critical severity. "
            "Governance, Exposures lists individual CVEs. A plugin can report several CVEs or none, "
            "so the number of findings can differ from the device counts."
        ),
        "needs": [
            "API keys (an access key and a secret key) for a user with the Basic role or higher, or with the privilege "
            "VM.VM_EXPLORE.VM_EXPLORE.EXPORT, and with Can View on the assets.",
            "The Read-Only role cannot export, so it does not work for this connector.",
            "The address is https://cloud.tenable.com. The connector does not take another address.",
        ],
        "test": (
            "Save the settings, then choose Test. The register makes one call to Tenable's asset list and reports that "
            "Tenable is connected, with the number of assets when Tenable returns it. Enable the connection "
            "and choose Sync now to test both exports. Compare a device with a recent scan in Tenable."
        ),
        "fails": [
            "A sync waits for Tenable's asset export to finish, which can take several minutes. The run fails if Tenable "
            "reports the export as failed or cancelled.",
            "If the keys belong to a user with the Read-Only role, the export is refused. Give the user the Basic role "
            "or higher, with Can View on the assets.",
            "If the counts are incomplete, check the date of the earlier measurement and the latest run. "
            "Device inventory can still update.",
            "An open CVE needs a dated fix from Tenable to clear. A finding stays open if it drops out of "
            "the export window without that evidence.",
        ],
        "microsoft": False,
    },
    "snow": {
        "title": "Snow License Manager",
        "index": "Computers in the on-premises Snow inventory, with their name, serial number and operating system.",
        "intro": "The Snow connector reads the computers in an on-premises Snow License Manager inventory. Snow Atlas is "
                 "not supported.",
        "reads": (
            "Each computer in the Snow inventory: its name and domain, serial number, manufacturer, model, operating "
            "system and service pack, whether it is a server, portable or virtual, its last scan date, and its "
            "hypervisor. A computer that Snow lists as Inactive, Quarantined or Archived is treated as retired in the "
            "source, so it does not count as seen by Snow. The installed applications of each computer are optional: "
            "set Read applications to yes and each sync also reads them through the API, pausing between requests for "
            "the time you choose. Without that setting, you can import an Applications per computer report on the "
            "connection's page instead."
        ),
        "needs": [
            "The address of the Snow License Manager web site. The API is under /api, so the connector calls "
            "/api on that address.",
            "A dedicated Snow License Manager account, created in Snow Management and Configuration Center, with only the "
            "API Users role. Do not also give the same account the Administrators role, because the sign-in then fails.",
            "The account's user name and password. The password is encrypted and never shown again.",
            "The customer ID. It is 1 on Enterprise Edition.",
            "If the Snow site uses Windows Authentication, allow Basic authentication on /api in IIS.",
            "Use https. Plain http sends the Basic authentication password unprotected, so it is for testing only. "
            "If you need it, contact our support team.",
        ],
        "test": (
            "Save the settings, then choose Test. The register reads the computer list with one request and reports the "
            "number of computers. A 401 answer means the account or Windows Authentication is wrong: check the API Users "
            "role, and that Windows Authentication is not blocking /api."
        ),
        "fails": [
            "Do not run a sync during the Snow License Manager maintenance window (its data update job), because the "
            "results may be inconsistent.",
            "A 401 answer is an account or Windows Authentication problem. See the test above.",
            "The register refuses loopback, link-local (including a cloud provider's metadata address), unspecified and "
            "multicast addresses. Private ranges are allowed. The test and the sync say so when an address is refused.",
        ],
        "notes": [
            "The address is checked when you save it and each time the register connects. The register looks the host "
            "name up and connects to the address it checked.",
        ],
        "microsoft": False,
    },
    "vcenter": {
        "title": "VMware vCenter Server",
        "index": "Virtual machines with their power state, processors, memory and host, and the ESXi hosts.",
        "intro": "The vCenter connector reads the virtual machines and ESXi hosts in a vCenter inventory. It changes nothing "
                 "in vCenter.",
        "reads": (
            "Each virtual machine: its power state, processors, memory, guest operating system, IP address, MAC addresses "
            "and the ESXi host it ran on. Each ESXi host arrives with its name and state. vCenter's API does not report "
            "host hardware (vendor, model or serial number). A machine's serial number is built from its BIOS UUID, so a "
            "machine that Intune, Snow or another tool reports can be matched to the same asset. Cloned machines can share "
            "a BIOS UUID, and the register then creates a new asset with a note instead of merging."
        ),
        "needs": [
            "A vCenter Single Sign-On account used only by the register.",
            "The Read-only role on the vCenter object, with Propagate to children ticked. Ticking it is off by default. In "
            "the vSphere Client, open the vCenter object, Permissions, Add, choose the user and the role, and save.",
            "vSphere 7.0 Update 2 or later. Older releases are not supported.",
            "The address with the name on vCenter's certificate, usually its fully qualified name, the user name and the "
            "password. An IP address works only if the certificate lists it.",
            "The CA certificate. The register always checks vCenter's certificate. For a certificate from vCenter's own "
            "certificate authority or your organisation's, use the link Download trusted root CA certificates on "
            "vCenter's start page, and paste the certificate text of the Linux files from that download into CA "
            "certificate (PEM). The connection then trusts that CA and nothing else.",
            "The register refuses a server's own certificate and anything containing a private key, and it shows when "
            "each stored certificate expires. There is no switch to skip verification.",
            "Settings: List machines missing from vCenter after (days), 7 by default; Retire machines that stay missing, "
            "and Retire after a further (days), 30 by default.",
        ],
        "test": (
            "Save the settings, then choose Test. If the test fails with \"could not be verified\", vCenter's certificate "
            "is not trusted yet: paste its CA certificate as described above. A 404 on the session step means vSphere "
            "7.0 Update 2 or later is needed."
        ),
        "fails": [
            "A sync that finds no hosts and no machines at all fails, because vCenter shows only what the account may see.",
            "A machine that vCenter stops reporting appears under Inventory, Missing from vCenter (the page is headed "
            "No longer in vCenter) once the grace period has passed. Nothing changes until you retire it.",
            "A sync makes two requests for each powered-on machine and one for each powered-off machine, so a large estate "
            "takes a while. Schedule it overnight with the other connectors.",
        ],
        "notes": [
            "Matching by serial number has not yet been confirmed on a live vCenter. Check the first matches before you rely on "
            "them. vSphere releases before 7.0 Update 2 are not supported.",
        ],
        "microsoft": False,
    },
    "configmgr": {
        "title": "Microsoft Configuration Manager",
        "index": "Devices with the Configuration Manager client, with serial number, addresses and client activity.",
        "intro": "The Configuration Manager connector reads the devices with its client installed, from the "
                 "administration service on the SMS Provider. It sends only read requests.",
        "reads": (
            "Each device with the client installed, leaving out records marked obsolete or decommissioned: its name, "
            "serial number, MAC and IP addresses, operating system, and whether it is a virtual machine or a server. "
            "Physical devices become hardware assets (servers take the subtype Server) and virtual ones become virtual "
            "machine assets. The Discovery tab shows the client version, whether the client is active, when it was last "
            "active, the domain, the Active Directory site and the virtual machine host. The software inventory is "
            "optional: set Read installed applications to yes and each sync also reads the installed software from "
            "the hardware inventory. A class the Administration Service does not offer is named in the run history. "
            "You can import an installed applications report on the connection's page instead."
        ),
        "needs": [
            "An Active Directory account used only by the register, with a long random password and no other rights.",
            "In the Configuration Manager console, under Administration, Security, Administrative Users, add the account "
            "as an administrative user with the Read-only Analyst security role and the All Systems collection. Without "
            "the All Systems collection the SMS Provider returns no devices, and the sync fails.",
            "The SMS Provider's address without a path, for example https://smsprovider.example.local, the account's "
            "user name as DOMAIN\\name or name@domain, and its password.",
            "Sign-in is NTLMv2 (Windows authentication) only. Kerberos sign-in is planned for a later release.",
            "The SMS Provider's certificate, pasted into Certificate (PEM). See the notes below.",
        ],
        "test": (
            "Save the settings, then choose Test. If it fails with \"could not be verified\", the SMS Provider's "
            "certificate is not trusted yet. Paste its certificate as described in the notes, then test again."
        ),
        "fails": [
            "A sign-in error comes from two settings on the organisation's side: an SMS Provider authentication level of "
            "certificate or Windows Hello for Business, and a policy that blocks NTLM to the SMS Provider. The Authentication "
            "tab of Hierarchy Settings can also exclude the register's account.",
            "When the site replaces its self-signed certificate, the test and the sync fail with a certificate error until "
            "the new certificate is pasted.",
            "A machine that Configuration Manager stops reporting appears under Inventory, Missing from Configuration "
            "Manager (the page is headed No longer in Configuration Manager) once the grace period has passed. "
            "Nothing changes until you retire it.",
            "A sync that returns no devices fails.",
        ],
        "notes": [
            "From version 2010 the administration service uses a self-signed certificate that the site makes for itself, "
            "unless a PKI certificate is bound to port 443. To trust the self-signed certificate, ask your Configuration "
            "Manager administrator to export the certificate the SMS Provider presents on port 443, and paste it. Before "
            "you paste it, have the administrator compare its fingerprint with the Certificate Hash bound to that port "
            "on the SMS Provider.",
            "With a PKI certificate, bind a server authentication certificate from your PKI to port 443 on the SMS Provider, "
            "and paste your issuing CA's certificate instead.",
        ],
        "microsoft": True,
    },
    "jamf": {
        "title": "Jamf Pro",
        "index": "Mac hardware, macOS versions, FileVault status and applications.",
        "intro": "Read one Jamf Pro cloud tenant. Use a separate connection for each tenant.",
        "reads": "The register reads Mac inventory, the last contact, FileVault status and installed applications. "
                 "It does not ask for recovery keys. A mixed or missing FileVault status leaves encryption unknown.",
        "needs": [
            "Enter the tenant address, for example https://example.jamfcloud.com.",
            "Create a dedicated API client with Read Computers permission. Enter its client ID and client secret. "
            "The register encrypts both values.",
        ],
        "test": "Save the connection and choose Test connection to check access to the computer list. "
                "Enable it and choose Sync now. Under Latest sync, check Devices with software inventory. "
                "Expand a Mac under Device evidence to compare its encryption and software dates with Jamf Pro.",
        "fails": [
            "Check the address, API client permissions and secret. Enter new credentials if you change the address.",
            "For incomplete results, check the last inventory date in Jamf Pro. An empty application list "
            "cannot confirm that software was removed.",
        ],
    },
    "fleetdm": {
        "title": "FleetDM",
        "index": "Mac and Linux hardware, operating systems, disk encryption and software.",
        "intro": "Read one Fleet cloud tenant. Use a separate connection for each tenant.",
        "reads": "The register reads Mac and Linux host details, hardware identifiers, disk encryption and software. "
                 "It skips unsupported platforms. Key escrow alone cannot confirm that a disk is encrypted.",
        "needs": [
            "Enter the tenant address, for example https://example.fleetdm.com.",
            "Enter a dedicated read-only API token with access to hosts and software. The register encrypts the token.",
        ],
        "test": "Save the connection and choose Test connection to check the host list. "
                "Enable it and choose Sync now. Compare Devices with software inventory with the Mac and Linux "
                "totals under Latest sync. Expand a host under Device evidence to check the observation dates.",
        "fails": [
            "Check the address, API token and access to individual host details.",
            "Each sync checks software for the first 5,000 supported hosts in ID order. Later hosts contribute "
            "inventory and available encryption evidence. The first failed detail request stops further software "
            "checks for this run. Check the token permissions and try again after any rate limit clears.",
            "If host details omit software or return an empty list, earlier observations remain on record.",
        ],
    },
    "crowdstrike": {
        "title": "CrowdStrike Falcon",
        "index": "Device inventory, sensor contact and prevention policy status.",
        "intro": "Use a separate connection for each Falcon customer and region.",
        "reads": "The register reads device details, sensor version, last contact, sensor functionality and "
                 "whether the device applied its prevention policy. It takes no action on hosts.",
        "needs": [
            "Choose us-1, us-2 or eu-1 and enter the 32 hexadecimal characters of the customer ID without the checksum.",
            "Create a dedicated API client with Hosts read permission only. Enter its client ID and secret.",
        ],
        "test": "Save and choose Test connection to check one device against the customer ID. "
                "Enable the connection and choose Sync now. Under Latest sync, check Recent contact, Prevention "
                "policy applied and Reduced functionality separately. Open Device evidence to compare dates.",
        "fails": [
            "Check the cloud region, customer ID, client credentials and access to at least one host.",
            "An empty list or missing host details leaves earlier evidence in place.",
            "A partial sync can leave contact or policy status unknown. Check each observation date.",
            "For a coverage gap, check the sensor in Falcon. Recent contact alone cannot establish that the "
            "prevention policy was applied or that the sensor is working fully.",
        ],
    },
    "okta": {
        "title": "Okta",
        "index": "Accounts, direct group memberships, app access and signing keys.",
        "intro": "Read one Okta organisation. Add a separate connection for another directory.",
        "reads": "The register reads users, including deprovisioned accounts. Groups and applications are on by "
                 "default. The application read covers assignments, OAuth grants and signing key dates. "
                 "Factor checks are off by default. Enrolment for an active user cannot establish enforcement.",
        "needs": [
            "Enter the HTTPS tenant URL on okta.com, oktapreview.com or okta-emea.com and the organisation ID beginning with 00o.",
            "Use a dedicated, read-only administrator token or supply service app JSON with client_id, key_id "
            "and a PKCS#8 RSA private_key.",
            "Grant okta.orgs.read and okta.users.read. For groups or apps, add okta.groups.read or okta.apps.read.",
        ],
        "test": "Choose Test connection to check the organisation and sample the account list. Enable the "
                "connection, choose Sync now and compare the account and app access totals under Latest sync.",
        "fails": ["Check the organisation ID and tenant URL. For another organisation, add a connection. "
                  "Enter fresh credentials when changing authentication.",
                  "Check optional permissions and rate limits for any incomplete reads. Okta admin roles show "
                  "as unavailable. A missing account cannot confirm a departure."],
    },
    "google_workspace": {
        "title": "Google Workspace",
        "index": "Accounts, direct group memberships, administrator roles and OAuth app access.",
        "intro": "Read one Google Workspace customer. Add a separate connection for each customer.",
        "reads": "The register reads accounts and reported MFA flags. It includes groups and admin role assignments "
                 "by default. You can also request OAuth grants. A grant gives no information about the app’s secrets.",
        "needs": [
            "Enter the customer ID beginning with C, the service account JSON key and the delegated administrator email.",
            "Set up domain-wide delegation. Add each scope name to https://www.googleapis.com/auth/admin.directory. "
            "including the final dot in the prefix. Start with customer.readonly and user.readonly.",
            "For groups, grant group.readonly and group.member.readonly. For roles, grant rolemanagement.readonly.",
            "OAuth grants are off by default. Google requires the broader user.security permission to list grants. "
            "Enable this only if approved. Assizio reads directory data and makes no changes in Google.",
        ],
        "test": "Choose Test connection to check the customer and sample the account list. Enable the connection "
                "and choose Sync now. Under Latest sync, check each requested section, including Admin roles.",
        "fails": ["Check the customer ID, delegation and administrator permissions. Use a separate connection "
                  "for another customer.",
                  "If an optional read fails, check its granted scopes. Earlier evidence remains available. "
                  "A missing entry cannot confirm that access ended."],
    },
    "aws": {
        "title": "Amazon Web Services",
        "index": "EC2 instances in selected regions and optional IAM roles, users and access key ages.",
        "intro": "The connector reads one AWS account. Add a separate connection for each account.",
        "reads": (
            "EC2 instance IDs, regions, availability zones, sizes, power states and network addresses. "
            "The optional IAM read adds roles, users, access key status and key age. "
            "A key's age is measured at the observation date. Its last use, policies and effective permissions "
            "remain unknown."
        ),
        "needs": [
            "Enter commercial AWS regions separated by commas. Supply the expected 12-digit account ID to "
            "check the account before reading inventory. Use a separate connection for another account.",
            "Use a dedicated read-only access key ID and secret access key. Add a session token for temporary "
            "credentials. Replace them before they expire. Clear the session token when changing back to "
            "a long-term key.",
            "Allow the connector to reach AWS STS in the first region and grant ec2:DescribeInstances in each region.",
            "For IAM, also grant iam:ListRoles, iam:ListUsers and iam:ListAccessKeys.",
        ],
        "test": "Choose Test connection to check the account and sample each region. With IAM on, the test also "
                "samples roles, users and, if a user is available, access keys. Enable the connection, choose "
                "Sync now and check the account and EC2 totals under Latest sync. Check IAM evidence separately.",
        "fails": [
            "If a region fails or no instances are returned across all regions, check permissions and region names. "
            "The previous inventory is kept.",
            "If an IAM read fails, check the run notes for missing information. The register keeps earlier "
            "observations for those items. Earlier evidence can also mean that credentials were cleared, the "
            "connection is disabled or the latest run has yet to finish.",
        ],
    },
    "azure": {
        "title": "Microsoft Azure",
        "index": "Azure virtual machines and Arc-enabled servers, with addresses, size, power state and tags.",
        "intro": "The Azure connector reads the virtual machines and Arc-enabled servers in the subscriptions the app "
                 "registration can read. It reads Azure Resource Graph, and changes nothing in Azure.",
        "reads": (
            "Each Azure virtual machine: its host name, MAC and private IP addresses (from its network interfaces), its "
            "operating system type, size, power state, image, location, resource group, subscription and tags. A stopped "
            "virtual machine is still imported. Each Arc-enabled server, unless Import Arc-enabled servers is set to no, "
            "arrives with its fully qualified name, serial number, manufacturer, model, operating system, Arc agent status "
            "and version. Tags are shown on the Discovery tab, and no tag fills a register field."
        ),
        "needs": [
            "An app registration in Microsoft Entra ID, used by the register, with a client secret. The app registration "
            "needs no API permission.",
            "The Reader role on the subscriptions to import, or on a management group above them. In the Azure portal, open "
            "the subscription (or the management group), choose Access control (IAM), Add, Add role assignment, Reader, then "
            "on Members choose User, group, or service principal, Select members, and find the app registration by name. "
            "A new role assignment can take a few minutes to apply.",
            "The directory (tenant) ID, the application (client) ID and the client secret. The secret is encrypted and never "
            "shown again.",
            "Subscriptions: leave the box blank to read every subscription the app registration can read, or list "
            "subscription IDs, one per line, to read only those.",
        ],
        "test": (
            "Save the settings, then choose Test. It lists the subscriptions the register can read and how many virtual "
            "machines and Arc-enabled servers each holds, and names any listed subscription it cannot read."
        ),
        "fails": [
            "The message names the step (Token request, Subscription list, Machine count, Machine list or Network interface "
            "list) and Microsoft's error code. AADSTS7000215 is a wrong secret, AADSTS7000222 an expired secret, "
            "AADSTS700016 an application not found in the tenant, and AADSTS90002 a tenant not found. The register "
            "shows the code only, not the rest of Microsoft's message.",
            "AuthorizationFailed means the app registration is missing the Reader role. See the role steps above.",
            "An Azure sync that returns no machines at all fails, rather than marking every machine as missing.",
            "A machine that Azure stops reporting appears under Inventory, Missing from Azure (the page is headed No "
            "longer in Azure) once the grace period (7 days by default) has passed. Nothing changes until you retire it.",
        ],
        "notes": [
            "Only the global Azure cloud is supported, not Azure Government or Azure operated by 21Vianet.",
        ],
        "microsoft": True,
    },
    "people-import": {
        "title": "The People import (Microsoft Entra ID)",
        "index": "People and teams from Microsoft Entra ID, with account states for leavers.",
        "intro": "The People import adds the people in Microsoft Entra ID to the register, makes a team of each department, "
                 "and records each matched person's account state.",
        "reads": (
            "Every user from Microsoft Graph. Each becomes a person, and each department becomes a team. Guests and "
            "accounts without a usable address are skipped, and disabled accounts are not added. New people start at the "
            "Staff level, with no password. Nobody is deactivated or given another role. Each import records whether each "
            "matched person's account is switched on, switched off or not found, and the leavers are listed under "
            "Inventory, Leavers."
        ),
        "needs": [
            "An app registration in Microsoft Entra ID, with the Microsoft Graph application permission User.Read.All and "
            "admin consent granted for it. The sign-in app registration can be used, if you add that permission to it.",
            "The directory (tenant) ID as its GUID, the application (client) ID and a client secret. The secret is "
            "encrypted and never shown again.",
            "With more than one tenant listed under Companies, the app registration's supported account types must be "
            "accounts in any organisational directory.",
        ],
        "test": (
            "There is no separate test. Choose Import now under Settings, People and sign-in, People import. The page shows "
            "the result of the import as a message. The register also runs the import every day."
        ),
        "fails": [
            "The page says the import failed and gives the reason. Check the permission and its admin consent first.",
            "Only one import runs at a time. A second one does nothing and says so.",
            "Microsoft moves a deleted user to its deleted items for 30 days, and its user list can lag behind recent "
            "changes. Read not found as check this person, not as proof that they were deleted.",
        ],
        "microsoft": True,
    },
    "licences": {
        "title": "Microsoft 365 licences",
        "index": "The Microsoft 365 products the tenant holds, who has each licence, and leavers who still hold one.",
        "intro": "The licences import reads the Microsoft 365 products of the tenant that the People import reads, so editors "
                 "and admins can see who holds each licence.",
        "reads": (
            "Every product's name, part number and status, who holds each licence (directly or through a group), and "
            "which holders have left: their Microsoft Entra account is switched off or gone, or their account in this "
            "register is deactivated. It shows who holds what only: no prices, counts or renewal dates."
        ),
        "needs": [
            "The People import's app registration, with User.Read.All, which the People import already needs.",
            "One more Microsoft Graph application permission on that app registration: LicenseAssignment.Read.All, for "
            "the products. Organization.Read.All is no longer needed for licences and can be removed if nothing else "
            "you run uses it.",
            "Admin consent granted again after you add it. Until then the import fails and says which listing was refused.",
        ],
        "test": (
            "Choose Import now on the Licences page. The result shows as a message on the page."
        ),
        "fails": [
            "The import reads everything before it writes anything, so an error from Microsoft, or an empty list, changes "
            "nothing.",
            "Check that LicenseAssignment.Read.All is granted with admin consent, then run the import again.",
            "The daily licence import runs after the People import, so the leavers it uses are current.",
        ],
        "microsoft": True,
    },
    "directory": {
        "title": "Microsoft 365 directory",
        "index": "Accounts, admin roles, enterprise apps and AI agents from the tenant, with their owners.",
        "intro": "The Microsoft 365 page lists the accounts, admin roles, enterprise apps and AI agents that the import reads "
                 "from the tenant. Each part is read on its own.",
        "reads": (
            "Accounts, from User.Read.All. Admin roles. Enterprise apps with their owners, assignments and application "
            "permissions. Delegated permissions that users consented to. AI agents with their owners. Each enterprise app "
            "and AI agent becomes an asset, in the Enterprise app or AI agent category. An owner comes from Microsoft 365 "
            "only until someone chooses one, and an owner someone has chosen is never changed by an import."
            " It also reads when each account was created, the users assigned to each enterprise app, and, when it may, "
            "each account's last sign-in, which the Account access page and the permission suggestions use."
        ),
        "needs": [
            "The People import's app registration, with User.Read.All for accounts.",
            "Four more read-only Microsoft Graph application permissions on that app registration: "
            "RoleManagement.Read.Directory, for admin roles; Application.Read.All, for enterprise apps, their owners, "
            "assignments and application permissions; Directory.Read.All, for delegated permissions; and "
            "AgentIdentity.Read.All, for AI agents and their owners.",
            "Optional: AuditLog.Read.All, for last sign-in times. Microsoft gives them only to tenants with a Microsoft "
            "Entra ID P1 or P2 licence. Without either, the import still runs and sign-in shows as not known.",
            "Admin consent granted again after you add them.",
        ],
        "test": (
            "Choose Import now on the Microsoft 365 page. A part whose permission is missing is skipped, the page names the "
            "permission, and the other parts are still read."
        ),
        "fails": [
            "A missing permission skips only its own part, and the page names the permission it needs.",
            "Agent sponsors are not read, because Microsoft documents only a write permission for them. The page and the "
            "agent's asset say so.",
            "The daily directory import runs after the People import, so people are linked to their Entra identity first. "
            "It reports an error when nothing could be read.",
            "Without AuditLog.Read.All, or without a P1 or P2 licence, last sign-in times are skipped and the page says "
            "which. Sign-in is then shown as not known, never as never signed in.",
            "If access evidence is incomplete, restore the missing permission and run the import again. "
            "A certification that needs proof of a change stays open until the import confirms it.",
            "If a linked account or app is missing from Suggestions, check that the tenant and its linked person "
            "or asset belong to the same company.",
        ],
        "microsoft": True,
    },
    "sharepoint": {
        "title": "SharePoint sites",
        "index": "Every SharePoint site in the tenant, with the owners of its Microsoft 365 group.",
        "intro": "The SharePoint sites page lists every SharePoint site in the tenant, with the owners of its Microsoft 365 "
                 "group. An admin runs the import from that page.",
        "reads": (
            "Every SharePoint site in the tenant, with personal sites left out. Each site becomes an asset in the SharePoint "
            "site category. Its owner comes from its group's owners only while nobody has chosen one. A site with no group "
            "shows Owner not known from Microsoft 365 until an editor chooses an owner for it."
        ),
        "needs": [
            "Sites.Read.All, to read the sites and each group's site.",
            "GroupMember.Read.All, to read the Microsoft 365 groups, their owners and their members.",
            "Both are read-only Microsoft Graph application permissions. Both go on the People import's app registration in "
            "Microsoft Entra ID, with admin consent granted again after you add them.",
        ],
        "test": (
            "Choose Import now on the SharePoint sites page. A missing permission skips only its own part, and the page names "
            "it. The other part is still read."
        ),
        "fails": [
            "A missing Sites.Read.All changes nothing. A missing GroupMember.Read.All changes no owner.",
            "A site that Microsoft no longer lists is marked as no longer listed, and its asset is retired. It comes back "
            "into use only if it is listed again.",
            "The daily SharePoint import runs after the People import, so owners are linked to people first. It reports "
            "an error when no site could be read.",
            "Members of a site's Microsoft 365 group count as having access to the site on the Account access page. "
            "Assizio does not read per-site permissions or sharing links.",
        ],
        "microsoft": True,
    },
    "mailboxes": {
        "title": "Mailboxes",
        "index": "Every Exchange Online mailbox, with its type, size, last activity, quotas and delegates.",
        "intro": "The Mailboxes page lists every Exchange Online mailbox in the tenant: user, shared, room and equipment "
                 "mailboxes. Each becomes an asset in the Mailbox category. An admin runs the import from that page, and "
                 "keeps the settings and the certificate under Mailbox settings.",
        "reads": (
            "Every mailbox the tenant lists, with its exact type, from the Exchange Online Admin API, or from Microsoft "
            "Graph's accounts with a mailbox when the Admin API is not available. The send on behalf delegates of each "
            "mailbox, from the Admin API. Each mailbox's size, last activity and quotas, from Microsoft's mailbox usage "
            "report. Full Access and Send As delegates, from the Exchange Online PowerShell worker, once it is set up. A "
            "user mailbox's owner is the register person linked to its account, until someone chooses an owner."
        ),
        "needs": [
            "Exchange.AdminAPI.ManageAsApp, an application permission for the Exchange Online Admin API, with the "
            "Recipient Management role group assigned to the app. It lists the mailboxes with their exact type and their "
            "send on behalf delegates.",
            "Reports.Read.All, a read-only Microsoft Graph application permission, for the mailbox usage report: size, "
            "last activity and quotas.",
            "MailboxSettings.Read, a read-only Microsoft Graph application permission, for each account's mailbox type "
            "when the Admin API is not available.",
            "Exchange.ManageAsApp, an application permission of Office 365 Exchange Online, with the Global Reader role "
            "assigned to the app. The Exchange Online PowerShell worker uses it to read Full Access and Send As.",
            "The certificate made under Mailbox settings, uploaded to the app registration under Certificates and "
            "secrets, and the organisation's .onmicrosoft.com domain entered on the same page. The worker signs in with "
            "them.",
            "Admin consent granted again after you add these permissions.",
        ],
        "test": (
            "Choose Import now on the Mailboxes page. A part whose permission or role is missing is skipped, the page "
            "names what it needs, and the other parts are still read."
        ),
        "fails": [
            "A missing part skips only itself. The page names the permission or role that part needs.",
            "Concealed names: when Microsoft 365 hides user names in usage reports, the usage part is skipped and nothing "
            "from the report is kept. Turn off Conceal user, group, and site names in all reports to read usage.",
            "The worker: with no worker set up, the import says Full Access and Send As were skipped. A job that nobody "
            "claims in 24 hours, or that has no result 30 minutes after it is claimed, expires, and the next import "
            "queues a new one. A failed job keeps every mailbox's old delegate lists, and the page shows the worker's "
            "short error. If the worker stays unavailable, contact our support team.",
            "A mailbox that Microsoft no longer lists is marked as no longer listed, and its asset is retired. Nothing is "
            "retired when the listing failed or was cut short. It comes back into use only if it is listed again.",
            "The daily mailbox import runs after the People import, so people are linked to their Entra identity first. "
            "It reports an error when no mailbox could be read.",
        ],
        "notes": [
            "The Exchange Online Admin API is in Microsoft's Preview, so it is not available in every organisation. "
            "Without it the import reads the accounts through Microsoft Graph, and the send on behalf delegates are not read.",
        ],
        "microsoft": True,
    },
}


def available_pages(state: entitlements.EntitlementState) -> dict[str, dict]:
    """The pages of the connectors and imports this register has: a page about one it lacks would lead nowhere."""
    return {kind: page for kind, page in CONNECTOR_PAGES.items()
            if (state.can_read(_IMPORT_MODULES[kind]) if kind in _IMPORT_MODULES
                else entitlements.connector_allowed(state, kind))}


def worded(page: dict, hosted: bool) -> dict:
    """The page as this register shows it. Only a hosted register has our support team to turn to."""
    if hosted:
        return page

    def own(value):
        if isinstance(value, str):
            return value.replace(_ASK_SUPPORT, _ASK_SERVER)
        return [own(item) for item in value] if isinstance(value, (list, tuple)) else value

    return {key: own(value) for key, value in page.items()}
