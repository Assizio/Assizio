"""Core showcase catalog for optional commercial modules (#1050).

Pure data with zero database queries or commercial imports. Keeps every label,
connector mark (DDR-001 Aurora sprite icons only), and preview image path in
one place so Settings -> Connectors and /editions stay consistent and free of
dead links or hosted-service claims.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.platform.services import entitlements

LICENSING_EMAIL = "licensing@assizio.com"
LICENSING_MAILTO = f"mailto:{LICENSING_EMAIL}?subject=Assizio%20commercial%20modules"

# Optional external marketing URLs once the product website is live; None falls back to licensing email.
WEBSITE_URLS: dict[str, str | None] = {
    entitlements.INTELLIGENCE: None,
    entitlements.IDENTITY: None,
}


@dataclass(frozen=True)
class AddonModuleCard:
    key: str
    name: str
    subtitle: str
    headline: str
    summary: str
    highlights: tuple[tuple[str, str], ...]
    included_summary: str
    included_details: str
    preview_label: str
    preview_light: str
    preview_dark: str
    preview_alt: str
    accent_tone: str  # CSS modifier: "intelligence" | "identity"


@dataclass(frozen=True)
class AddonConnectorItem:
    name: str
    icon: str  # sprite.svg symbol id without "i-" prefix
    brings: str
    details: str


@dataclass(frozen=True)
class AddonConnectorGroup:
    module_key: str
    module_name: str
    accent_tone: str
    count_label: str
    items: tuple[AddonConnectorItem, ...]


ADDON_MODULES: tuple[AddonModuleCard, ...] = (
    AddonModuleCard(
        key=entitlements.INTELLIGENCE,
        name="Assizio Intelligence",
        subtitle="Asset intelligence, dependencies and exposure",
        headline="See what every tool sees — and what breaks if a server goes down",
        summary=(
            "Reconcile security, cloud, virtualisation, and software sources into your existing register. "
            "Trace upstream and downstream dependencies, simulate blast radius, and spot coverage gaps automatically."
        ),
        highlights=(
            (
                "Cross-tool coverage matrix",
                "Compare what Defender, Intune, Tenable, vCenter, and Azure each see — and click any count to open the matching assets.",
            ),
            (
                "Interactive Explorer and blast radius",
                "Map dependencies across servers, business services, teams, and contracts, then quantify exposure before making a change.",
            ),
            (
                "Governance, reporting and AI hub",
                "ISO 27001 audit pack, custom report builder, daily trend graphs, multi-company support, tag-based access limits, and MCP assistant access.",
            ),
        ),
        included_summary="Included connectors and capabilities (14 sources)",
        included_details=(
            "Microsoft Defender for Endpoint, Tenable Vulnerability Management, Microsoft Azure, AWS, VMware vCenter, "
            "Microsoft Configuration Manager, Snow License Manager, Freshservice contracts, On-Site Collector, Okta, Google Workspace, "
            "Jamf Pro, FleetDM, CrowdStrike Falcon, business services, observed server connections, coverage and staleness alerts, custom roles, and service accounts."
        ),
        preview_label="Explorer blast-radius simulation",
        preview_light="img/editions/blast-radius-light.webp",
        preview_dark="img/editions/blast-radius-dark.webp",
        preview_alt="Interactive Explorer graph simulating blast radius across applications, data stores, teams, and contracts",
        accent_tone="intelligence",
    ),
    AddonModuleCard(
        key=entitlements.IDENTITY,
        name="Assizio Identity",
        subtitle="Directory, apps, mailboxes and leavers",
        headline="Govern every account, app, AI agent, mailbox, and leaver in one place",
        summary=(
            "Extend your people register with full Microsoft 365 directory visibility, enterprise apps, AI agents, "
            "SharePoint sites, Exchange Online mailbox delegations, and per-person access views."
        ),
        highlights=(
            (
                "Unified directory workspace",
                "Bring human accounts, privileged roles, enterprise apps, AI agents, and service accounts into one filterable view with risk drivers.",
            ),
            (
                "Leavers and access blast radius",
                "Trace every device, team membership, licence, and delegated mailbox still held when someone leaves.",
            ),
            (
                "Exchange and SharePoint governance",
                "Surface delegated mailboxes (Full Access and Send As), orphaned SharePoint sites, dormant admins, and risky guest privileges.",
            ),
        ),
        included_summary="Included sources and governance checks (3 Microsoft 365 sources)",
        included_details=(
            "Microsoft 365 Directory (accounts, admin roles, enterprise applications, AI agents, and service accounts), "
            "Exchange Online mailboxes and delegation visibility, SharePoint Online sites and owners, "
            "dedicated Leavers report, and per-person access blast-radius view."
        ),
        preview_label="Unified directory and identity workspace",
        preview_light="img/editions/identities-light.webp",
        preview_dark="img/editions/identities-dark.webp",
        preview_alt="Unified Microsoft 365 directory workspace showing risk indicators, human accounts, enterprise apps, and AI agents",
        accent_tone="identity",
    ),
)


ADDON_CONNECTOR_GROUPS: tuple[AddonConnectorGroup, ...] = (
    AddonConnectorGroup(
        module_key=entitlements.INTELLIGENCE,
        module_name="Assizio Intelligence",
        accent_tone="intelligence",
        count_label="14 sources",
        items=(
            AddonConnectorItem(
                name="Microsoft Defender for Endpoint",
                icon="shield",
                brings="Devices, software inventory, weakness counts, and observed connections.",
                details="Connects read-only to Defender APIs to reconcile endpoints, surface risky software, and feed cross-tool coverage checks.",
            ),
            AddonConnectorItem(
                name="Tenable Vulnerability Management",
                icon="network",
                brings="Assets and open vulnerability counts by severity.",
                details="Reconciles scanned hosts onto asset records and highlights critical and high open vulnerabilities with source deep links.",
            ),
            AddonConnectorItem(
                name="Microsoft Azure",
                icon="cloud",
                brings="Virtual machines, Arc-enabled servers, and PaaS cloud resources.",
                details="Uses read-only Azure Resource Graph queries to inventory cloud infrastructure, private endpoints, and service links.",
            ),
            AddonConnectorItem(
                name="AWS",
                icon="cloud",
                brings="EC2 instances and optional IAM roles, users and access key ages.",
                details="Checks the AWS account and inventories selected regions with read-only AWS APIs.",
            ),
            AddonConnectorItem(
                name="Okta",
                icon="people",
                brings="People, groups, applications, OAuth grants and signing key dates.",
                details="Review directly reported assignments and use later account states to verify offboarding.",
            ),
            AddonConnectorItem(
                name="Google Workspace",
                icon="people",
                brings="People, groups, administrative roles and optional OAuth grants.",
                details="Reads directory evidence from a verified customer. Reading OAuth grants requires separate permission.",
            ),
            AddonConnectorItem(
                name="VMware vCenter",
                icon="vm",
                brings="Virtual machines, clusters, and power states.",
                details="Reaches private vCenter servers via the outbound-only On-Site Collector using a dedicated read-only account.",
            ),
            AddonConnectorItem(
                name="Microsoft Configuration Manager",
                icon="desktop",
                brings="On-premises managed devices and installed software.",
                details="Connects through the Administration Service or On-Site Collector with Read-only Analyst permissions.",
            ),
            AddonConnectorItem(
                name="Snow License Manager",
                icon="licence",
                brings="On-premises software and hardware inventory.",
                details="Reads inventory from Snow License Manager APIs to enrich device sightings and software reconciliation.",
            ),
            AddonConnectorItem(
                name="CrowdStrike Falcon",
                icon="shield",
                brings="Device inventory, sensor contact and prevention policy status.",
                details="Reads devices and their reported prevention policy status for one Falcon customer.",
            ),
            AddonConnectorItem(
                name="Jamf Pro",
                icon="desktop",
                brings="Mac hardware, macOS versions, FileVault and applications.",
                details="Reads Jamf Pro cloud computer inventory for device coverage and software checks.",
            ),
            AddonConnectorItem(
                name="FleetDM",
                icon="desktop",
                brings="Mac and Linux hardware, disk encryption and software.",
                details="Reads Fleet cloud hosts and their software lists for device coverage and software checks.",
            ),
            AddonConnectorItem(
                name="Freshservice contracts",
                icon="contract",
                brings="Read-only contract and renewal records.",
                details="Imports vendor contracts and renewal dates so lifecycle and renewal timelines stay aligned with your service desk.",
            ),
            AddonConnectorItem(
                name="On-Site Collector",
                icon="server",
                brings="Outbound-only bridge for private-network sources.",
                details="Runs inside your own network on Linux or Windows to reach internal systems without opening inbound firewall ports.",
            ),
        ),
    ),
    AddonConnectorGroup(
        module_key=entitlements.IDENTITY,
        module_name="Assizio Identity",
        accent_tone="identity",
        count_label="3 Microsoft 365 sources",
        items=(
            AddonConnectorItem(
                name="Microsoft 365 Directory",
                icon="people",
                brings="Accounts, privileged roles, enterprise apps, AI agents, and service accounts.",
                details="Powers the unified directory workspace alongside dormant admin, risky app, and guest privilege governance checks.",
            ),
            AddonConnectorItem(
                name="Exchange Online mailboxes",
                icon="mail",
                brings="Mailbox types, usage, and Full Access / Send As delegations.",
                details="Maps shared and user mailbox delegations onto people so offboarding reviews catch lingering mailbox access.",
            ),
            AddonConnectorItem(
                name="SharePoint Online sites",
                icon="sharepoint",
                brings="Sites, owners, and group membership.",
                details="Inventories SharePoint sites alongside their human owners and flags orphaned or unreviewed sites.",
            ),
        ),
    ),
)


def unentitled_connector_groups(state: entitlements.EntitlementState) -> list[AddonConnectorGroup]:
    """Return commercial connector showcase groups for modules not currently active."""
    return [group for group in ADDON_CONNECTOR_GROUPS if not state.can_read(group.module_key)]


def addon_section_copy(groups: list[AddonConnectorGroup]) -> tuple[str, str]:
    """Return (heading, subtitle) tailored to whichever commercial module(s) are not yet active."""
    if len(groups) == 1:
        g = groups[0]
        if g.module_key == entitlements.INTELLIGENCE:
            return (
                f"Available with {g.module_name}",
                "This optional commercial module connects security, cloud, virtualisation, and on-premises tools into the same register.",
            )
        return (
            f"Available with {g.module_name}",
            "This optional commercial module connects Microsoft 365 directory apps, mailboxes, and SharePoint sites into the same register.",
        )
    return (
        "Available with Assizio Intelligence and Identity",
        "Optional commercial add-on modules connect security, cloud, infrastructure, and directory tools into the same register.",
    )


def module_status_badge(state: entitlements.EntitlementState, module_key: str) -> tuple[str, str]:
    """Return (label, badge_css_class) describing whether a commercial module is active."""
    if state.can_write(module_key):
        return ("Active", "ok")
    if state.can_read(module_key):
        return ("Read-only", "warn")
    return ("Available add-on", "muted")
