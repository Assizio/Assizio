"""Core showcase catalog for Assizio Core vs. Assizio Intelligence (DDR-052).

Pure data with zero database queries or commercial imports. Keeps every label,
connector mark (DDR-001 Aurora sprite icons only), comparison row, and preview
image path in one place so Settings -> Connectors and /editions stay consistent
and free of dead links or hosted-service claims.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.platform.services import entitlements

LICENSING_EMAIL = "licensing@assizio.com"
LICENSING_MAILTO = f"mailto:{LICENSING_EMAIL}?subject=Assizio%20Intelligence"

# Optional external marketing URLs once the product website is live; None falls back to licensing email.
WEBSITE_URLS: dict[str, str | None] = {
    entitlements.INTELLIGENCE: None,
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
    accent_tone: str  # CSS modifier: "intelligence"


@dataclass(frozen=True)
class ShowcasePillar:
    key: str
    badge: str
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


@dataclass(frozen=True)
class ComparisonRow:
    pillar: str
    core: str
    intelligence: str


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


ADDON_CONNECTOR_GROUPS: tuple[AddonConnectorGroup, ...] = (
    AddonConnectorGroup(
        module_key=entitlements.INTELLIGENCE,
        module_name="Assizio Intelligence",
        accent_tone="intelligence",
        count_label="17 sources",
        items=(
            AddonConnectorItem(
                name="Microsoft Defender for Endpoint",
                icon="shield",
                brings="Devices, software inventory, weakness counts, and observed connections.",
                details="Connects read-only to Defender APIs to reconcile endpoints, surface risky software, and feed cross-tool coverage checks.",
            ),
            AddonConnectorItem(
                name="CrowdStrike Falcon",
                icon="shield",
                brings="Device inventory, sensor contact, and prevention policy status.",
                details="Reads devices and their reported prevention policy status for one Falcon customer.",
            ),
            AddonConnectorItem(
                name="Tenable Vulnerability Management",
                icon="network",
                brings="Assets and open vulnerability counts by severity.",
                details="Reconciles scanned hosts onto asset records and highlights critical and high open vulnerabilities with source deep links.",
            ),
            AddonConnectorItem(
                name="Jamf Pro",
                icon="desktop",
                brings="Mac hardware, macOS versions, FileVault, and applications.",
                details="Reads Jamf Pro cloud computer inventory for device coverage and software checks.",
            ),
            AddonConnectorItem(
                name="FleetDM",
                icon="desktop",
                brings="Mac and Linux hardware, disk encryption, and software.",
                details="Reads Fleet cloud hosts and their software lists for device coverage and software checks.",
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
                brings="EC2 instances and optional IAM roles, users, and access key ages.",
                details="Checks the AWS account and inventories selected regions with read-only AWS APIs.",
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
            AddonConnectorItem(
                name="Microsoft 365 Directory",
                icon="people",
                brings="Accounts, privileged roles, enterprise apps, AI agents, and service accounts.",
                details="Powers the unified directory workspace alongside dormant admin, risky app, and guest privilege governance checks.",
            ),
            AddonConnectorItem(
                name="Exchange Online mailboxes",
                icon="mail",
                brings="Mailbox types, usage, and Full Access or Send As delegations.",
                details="Maps shared and user mailbox delegations onto people so offboarding reviews catch lingering mailbox access.",
            ),
            AddonConnectorItem(
                name="SharePoint Online sites",
                icon="sharepoint",
                brings="Sites, owners, and group membership.",
                details="Inventories SharePoint sites alongside their human owners and flags orphaned or unreviewed sites.",
            ),
            AddonConnectorItem(
                name="Okta",
                icon="people",
                brings="People, groups, applications, OAuth grants, and signing key dates.",
                details="Review directly reported assignments and use later account states to verify offboarding.",
            ),
            AddonConnectorItem(
                name="Google Workspace",
                icon="people",
                brings="People, groups, administrative roles, and optional OAuth grants.",
                details="Reads directory evidence from a verified customer. Reading OAuth grants requires separate permission.",
            ),
        ),
    ),
)

_INCLUDED_SOURCES_TEXT = (
    "Microsoft Defender for Endpoint, CrowdStrike Falcon, Tenable Vulnerability Management, Jamf Pro, "
    "FleetDM, Microsoft Azure, AWS (EC2 and IAM), VMware vCenter, Microsoft Configuration Manager, "
    "Snow License Manager, Freshservice contracts, On-Site Collector, Microsoft 365 Directory, "
    "Exchange Online mailboxes, SharePoint Online sites, Okta, and Google Workspace, plus software "
    "and SaaS file feeds (including Darktrace NETWORK), business services, observed connections, "
    "custom roles, tag-based access limits, and service accounts."
)

ADDON_MODULES: tuple[AddonModuleCard, ...] = (
    AddonModuleCard(
        key=entitlements.INTELLIGENCE,
        name="Assizio Intelligence",
        subtitle="Unified asset intelligence, exposures, identity governance, and AI hub",
        headline="See what every tool sees, and what breaks if a server goes down",
        summary=(
            "One unified commercial platform layered onto Assizio Core. Connect 17 security, cloud, "
            "infrastructure, and directory sources, prioritise exposures, govern non-human identities "
            "and leavers, and connect AI assistants under strict access controls."
        ),
        highlights=(
            (
                "Unified exposures and 4-bucket coverage policies",
                "Track critical CVEs, missing security agents, stale devices, and policy exceptions with SLAs and honest incomplete-evidence states.",
            ),
            (
                "Interactive Explorer and business services",
                "Map dependencies across servers, business services, teams, and contracts, then simulate blast radius in one click.",
            ),
            (
                "Identity, NHI governance, certifications, and tracked offboarding",
                "Combine Entra ID, Okta, Google Workspace, AWS IAM, Exchange, and SharePoint with credential resiliency calendars, access reviews, and SHA-256 offboarding evidence packs.",
            ),
        ),
        included_summary="Included connectors and capabilities (17 sources)",
        included_details=_INCLUDED_SOURCES_TEXT,
        preview_label="Explorer blast-radius simulation",
        preview_light="img/editions/blast-radius-light.webp",
        preview_dark="img/editions/blast-radius-dark.webp",
        preview_alt="Interactive Explorer graph simulating blast radius across applications, data stores, teams, and contracts",
        accent_tone="intelligence",
    ),
)

INTELLIGENCE_PILLARS: tuple[ShowcasePillar, ...] = (
    ShowcasePillar(
        key="estate",
        badge="Assizio Intelligence",
        subtitle="Estate intelligence, exposures, and dependencies",
        headline="See what every tool sees, and what breaks if a server goes down",
        summary=(
            "Reconcile security, cloud, virtualisation, and software sources into your existing register. "
            "Catch coverage gaps, prioritise CVE exposures, and simulate blast radius before making a change."
        ),
        highlights=(
            (
                "Unified exposures and 4-bucket coverage policies",
                "Track critical CVEs, missing security agents, stale devices, and policy exceptions with SLAs and fail-closed evidence states.",
            ),
            (
                "Interactive Explorer and business services",
                "Map upstream and downstream dependencies across servers, services, teams, and contracts, then simulate impact in one click.",
            ),
            (
                "Query Builder (AQL), reports, and AI/MCP hub",
                "Build live queries, scheduled PDF and XLSX reports, daily trend graphs, ISO 27001 audit packs, and governed OAuth 2.1 MCP assistant access.",
            ),
        ),
        included_summary="Included connectors and capabilities (17 sources)",
        included_details=_INCLUDED_SOURCES_TEXT,
        preview_label="Explorer blast-radius simulation",
        preview_light="img/editions/blast-radius-light.webp",
        preview_dark="img/editions/blast-radius-dark.webp",
        preview_alt="Interactive Explorer graph simulating blast radius across applications, data stores, teams, and contracts",
    ),
    ShowcasePillar(
        key="identity",
        badge="Assizio Intelligence",
        subtitle="Identity, NHI, certifications, and tracked offboarding",
        headline="Govern every account, app, AI agent, credential, and leaver in one place",
        summary=(
            "Combine Entra ID, Okta, Google Workspace, AWS IAM, Exchange Online, and SharePoint into "
            "one risk-ranked directory with periodic access reviews and closed-loop offboarding."
        ),
        highlights=(
            (
                "Unified directory, NHIs, and credential calendar",
                "Track human accounts, service principals, Shadow OAuth grants, AI agents, and 30/60/90-day expiring secrets with explainable risk scores.",
            ),
            (
                "Access certification campaigns",
                "Run periodic manager and owner reviews with My items sign-off queues and automatic post-sync remediation verification.",
            ),
            (
                "Tracked 7-domain offboarding and evidence packs",
                "Close every leaver across devices, licences, apps, NHIs, Exchange delegations, SharePoint, and MCP grants with SHA-256 evidence packs.",
            ),
        ),
        included_summary="",
        included_details="",
        preview_label="Unified directory and NHI risk workspace",
        preview_light="img/editions/identities-light.webp",
        preview_dark="img/editions/identities-dark.webp",
        preview_alt="Unified directory workspace showing risk indicators, human accounts, enterprise apps, and AI agents",
    ),
)

EDITION_COMPARISON_ROWS: tuple[ComparisonRow, ...] = (
    ComparisonRow(
        pillar="Register and lifecycle",
        core="Hardware, software, cloud, contracts, renewals, business apps, check-outs, repairs, WEEE disposals, Personal Views, and 1-hop context map.",
        intelligence="Adds Business Services (RTO, RPO, and BIA), Interactive Explorer Canvas with blast-radius simulation, and Observed Server Connections.",
    ),
    ComparisonRow(
        pillar="Connectors and discovery",
        core="Microsoft Intune, M365 Licences, Entra People Import and SSO, 100k-row CSV wizard, Reconciliation, and REST API v1.",
        intelligence="Adds 17 security, cloud, MDM, and directory sources (Defender, Falcon, Tenable, Jamf, FleetDM, AWS, Azure, vCenter, ConfigMgr, Snow, Freshservice, M365 Directory, Okta, Google, Exchange, SharePoint) plus On-Site Collector.",
    ),
    ComparisonRow(
        pillar="Governance and exposures",
        core="Governance Inbox, Software Catalogue decisions, Guided 7-Stage Setup Mode, First-Discovery Report, and Sightings.",
        intelligence="Adds Unified Exposures and Findings (CVEs, MFA, and NHI rules), 4-Bucket Coverage Policies, Per-Field Source Priority, and Managed Entra SaaS.",
    ),
    ComparisonRow(
        pillar="Identity and offboarding",
        core="Built-in roles (Staff, Viewer, Editor, and Admin), TOTP MFA, Entra ID SSO, and manual owner confirmations.",
        intelligence="Adds Custom Roles, Tag-Based Access Limits, Unified NHI Directory, 30/60/90-day Credential Calendar, Access Certifications, AI Agents governance, and Tracked 7-Domain Offboarding.",
    ),
    ComparisonRow(
        pillar="Reporting and AI",
        core="Printable ISO 27002 Annex A 5.9 register, Hash-chained Audit Log, and GDPR Export and Erasure.",
        intelligence="Adds Deep Query Builder (Simple and AQL), Custom Report Builder (PDF and XLSX), Daily Trends, ISO 27001 Audit Pack, Outbound Webhooks, and AI/MCP Hub.",
    ),
)


def unentitled_connector_groups(state: entitlements.EntitlementState) -> list[AddonConnectorGroup]:
    """Return commercial connector showcase groups for modules not currently active."""
    return [group for group in ADDON_CONNECTOR_GROUPS if not state.can_read(group.module_key)]


def addon_section_copy(groups: list[AddonConnectorGroup]) -> tuple[str, str]:
    """Return (heading, subtitle) for unentitled Assizio Intelligence connectors."""
    if not groups:
        return ("", "")
    return (
        "Available with Assizio Intelligence",
        "Assizio Intelligence connects security, cloud, infrastructure, and directory tools into the same register.",
    )


def module_status_badge(state: entitlements.EntitlementState, module_key: str) -> tuple[str, str]:
    """Return (label, badge_css_class) describing whether a commercial module is active."""
    if state.can_write(module_key):
        return ("Active", "ok")
    if state.can_read(module_key):
        return ("Read-only", "warn")
    return ("Available upgrade", "muted")
