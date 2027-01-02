"""Facts the Help pages read from the application's own registries (#893).

The categories, the lifecycle stages, the ready-made reports, the actions a custom role may be given and the
scheduled jobs are listed in code. The Help pages take them from here, so a new category, stage, report, action
or job cannot leave the Help out of date: tests/test_help_facts.py fails until the new entry has its words here.
The names of the categories and the fields they leave out come from the register's own category table, so the Help
follows an administrator who renames one.

Everything in this module is plain British English for the people who use the register. It names no file, command
or setting that only the people who run the service can reach.
"""
from __future__ import annotations

from app import constants
from app.platform.services import entitlements, job_schedule, permissions
from app.register.services.categories import Registry

# ---------------------------------------------------------------------------------------------------- categories
# The order the Help shows the built-in ones in, with what belongs in each. Every built-in key has one entry.
CATEGORY_ORDER: tuple[str, ...] = (
    "hardware", "virtual", "software", "cloud_service", "information", "facility", "personnel", "record", "supplier",
    "certificate", "intangible", "enterprise_app", "ai_agent", "sharepoint_site", "service_account", "mailbox",
)
CATEGORY_EXAMPLES: dict[str, str] = {
    "hardware": "Laptops, servers, network kit, phones, removable media, YubiKeys",
    "virtual": "Azure VMs, Hyper-V guests, containers, virtual appliances",
    "software": "Installed applications, operating systems, security tools",
    "cloud_service": "Microsoft 365, Tenable Vulnerability Management, Freshservice",
    "information": "Customer data sets, HR records, finance data, databases",
    "facility": "Offices, data centres, comms rooms, secure storage",
    "personnel": "Key roles, teams, specialist skills",
    "record": "Policies, procedures, audit evidence, log sources",
    "supplier": "Outsourced functions you want reviewed like an asset",
    "certificate": "TLS certificates, domain names, code-signing certificates, encryption keys",
    "intangible": "Brand, reputation",
    "enterprise_app": "Single sign-on apps and integrations, read from Microsoft 365",
    "ai_agent": "AI agents, read from Microsoft 365",
    "sharepoint_site": "Team sites and communication sites, read from Microsoft 365",
    "service_account": "Accounts that run a service, and managed identities",
    "mailbox": "User, shared, room and equipment mailboxes, read from Microsoft 365",
}
# Where the form words a field differently for one category (the category's own field labels say which).
CATEGORY_NOTES: dict[str, str] = {
    "software": "Manufacturer reads as Vendor.",
    "certificate": "End of life reads as Expiry date.",
}

_FIELD_NAMES: dict[str, str] = {
    "end_of_life": "end of life", "deployed_date": "deployed date", "assigned_user_id": "assigned user",
    "location_id": "location", "supplier_id": "supplier",
}
# A group of fields is named once when a category leaves out all of it.
_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("purchase details", constants._PURCHASE),
    ("warranty", constants._WARRANTY),
    ("serial number, manufacturer and model", constants._HARDWARE_IDS),
    ("network identifiers", constants._NETWORK_IDS),
    ("operating system", constants._OS),
    ("support end", constants._SUPPORT),
    ("disposal details", constants._MEDIA_DISPOSAL),
)
_SINGLE: dict[str, str] = {
    "serial_number": "serial number", "manufacturer": "manufacturer", "model": "model",
}


def left_out(hidden_fields: tuple[str, ...]) -> str:
    """What the asset form leaves out for a category, as a short phrase ("Nothing" when it leaves out none)."""
    hidden = set(hidden_fields)
    parts: list[str] = []
    for label, fields in _GROUPS:
        if set(fields) <= hidden:
            parts.append(label)
            hidden -= set(fields)
    for field in constants.OPTIONAL_ASSET_FIELDS:
        if field in hidden:
            name = _SINGLE.get(field) or _FIELD_NAMES.get(field)
            if name:
                parts.append(name)
            # Anything else is part of a group the category only partly hides (a detail with no plain name of its own).
    if not parts:
        return "Nothing"
    text = ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1]
    return text[0].upper() + text[1:]


def category_rows(registry: Registry) -> list[dict]:
    """One row per built-in category, in Help order: its name in this register, examples, what the form leaves out and
    a note."""
    return [{"key": key, "label": registry.label(key), "examples": CATEGORY_EXAMPLES[key],
             "left_out": left_out(registry.hidden(key)), "note": CATEGORY_NOTES.get(key, "")} for key in CATEGORY_ORDER]


# ---------------------------------------------------------------------------------------------------- lifecycle
STAGE_MEANINGS: dict[str, str] = {
    "planned": "Wanted, and not yet ordered.",
    "ordered": "On order. Use Receive when it arrives, which moves it to In stock.",
    "in_stock": "Held and ready to give out.",
    "in_transit": "Sent to another place or person and not yet received.",
    "in_use": "With someone, or running.",
    "in_repair": "Away for repair.",
    "pending_disposal": "Chosen for disposal, in an open disposal batch or waiting for one.",
    "retired": "No longer used, and kept in the register.",
    "disposed": "Gone for good, with the date, method and evidence recorded.",
    "lost_stolen": "Reported lost or stolen.",
}


def stage_rows() -> list[dict]:
    return [{"key": key, "label": label, "meaning": STAGE_MEANINGS[key]}
            for key, label in constants.LIFECYCLE_STAGES.items()]


# ---------------------------------------------------------------------------------------------------- reports
def ready_made_reports() -> list[str]:
    """The names of the ready-made reports, in the order the register makes them."""
    from app.platform import extensions

    fn = extensions.load().capability("reporting.report_template_names")
    return fn() if callable(fn) else []


def record_types_text() -> str:
    """The kinds of record a report can list, as one phrase: "assets, installed software evidence, ... or coverage gaps".
    Empty without the report builder."""
    from app.platform import extensions

    fn = extensions.load().capability("reporting.record_types_text")
    return fn() if callable(fn) else ""


# ---------------------------------------------------------------------------------------------------- roles
ROLE_ACTION_MEANINGS: dict[str, str] = {
    "run_connectors": "Use Sync now on connections and the Import now buttons, and open the Connector syncs page. "
                      "Connector settings stay with Admins.",
    "manage_alerts": "Make and change email alert lists.",
    "manage_tags": "Make and change tags and the rules that add them.",
    "see_reports": "Open the reports under Governance and Intelligence, apart from the register export.",
    "send_records": "Send records to the service desk from the lists and from Suggestions, and record the ticket "
                    "number that comes back.",
}


def role_action_rows() -> list[dict]:
    return [{"key": key, "label": label, "meaning": ROLE_ACTION_MEANINGS[key]}
            for key, label in permissions.ACTIONS.items()]


# ---------------------------------------------------------------------------------------------------- schedule
# Each scheduled job in app/platform/services/job_schedule.py has a line here, in one of three groups.
GROUP_OWN = "own"
GROUP_SOURCES = "sources"
GROUP_FEATURES = "features"
SCHEDULE_TEXT: dict[str, tuple[str, str]] = {
    # Checks and reminders: they work on what the register already holds.
    "exposure-checks": (GROUP_OWN, "Exposure checks assess the latest available evidence and shared asset queries "
                                   "selected in Findings."),
    "identity-risk-evaluate": (GROUP_OWN, "Identity risk scores refresh and the register checks for credentials "
                                          "expiring within 30, 60 or 90 days."),
    "certifications-due": (GROUP_OWN, "Quarterly and annual certification campaigns launch when due."),
    "webhooks-deliver": (GROUP_FEATURES, "The register sends any webhook events and retries that are due."),
    "webhooks-housekeeping": (GROUP_OWN, "Webhook delivery logs older than 30 days are removed."),
    "coverage-alerts": (GROUP_OWN, "Coverage policy notifications go to the people, teams, and addresses each policy names."),
    "owner-confirmations": (GROUP_OWN, "Recent connector sightings count as owner confirmations, for the organisations "
                                       "that chose that."),
    "loan-reminders": (GROUP_OWN, "People with a device due back are reminded, and people with an overdue device are "
                                  "told."),
    "notifications-housekeeping": (GROUP_OWN, "Notifications older than 90 days are deleted."),
    "daily-facts": (GROUP_OWN, "The day's figures are recorded for the trend graphs."),
    "email-alerts": (GROUP_OWN, "The email alert lists that are due go."),
    "suggestions-evaluate": (GROUP_OWN, "Unified governance findings are refreshed across the register."),
    "suggestions-weekly": (GROUP_OWN, "Each person with suggestions is told to look at them."),
    "notifications-digest": (GROUP_OWN, "Each person's daily digest of notifications goes."),
    "audit-seal": (GROUP_OWN, "New audit log entries are sealed into the tamper-evident chain."),
    # Imports and syncs: they read from outside the register, so each needs its source set up.
    "people-import": (GROUP_SOURCES, "The People import reads people, teams and account states from Entra ID."),
    "licence-import": (GROUP_SOURCES, "The licence import reads the Microsoft 365 licences."),
    "sync": (GROUP_SOURCES, "Every switched-on connection syncs."),
    "directory-import": (GROUP_SOURCES, "The Microsoft 365 directory is read."),
    "sharepoint-import": (GROUP_SOURCES, "The SharePoint sites are read."),
    "mailboxes-import": (GROUP_SOURCES, "The Exchange Online mailboxes are read."),
    # Work that needs a feature switched on.
    "observed-connections": (GROUP_FEATURES, "Server connections are read from Defender, for each Defender "
                                            "connection with Observe server connections on. Accepted dependencies "
                                            "not seen for a while lose confidence."),
    "ai-enrichment": (GROUP_FEATURES, "AI enrichment proposes missing details for incomplete records, when an admin "
                                      "has switched it on and given consent."),
    "ai-housekeeping": (GROUP_FEATURES, "Expired AI assistant codes, previews, old call records and stale rate limits are cleaned up."),
    "collector-check": (GROUP_FEATURES, "Collectors are checked, and admins are told about a collector that has gone "
                                        "quiet. It only matters once you have an on-site collector."),
    "update-check": (GROUP_FEATURES, "Checks the static release feed for a newer Assizio Core version once a day, "
                                     "only when an administrator has switched update checks on."),
    "licence-checkin": (GROUP_FEATURES, "Refreshes the signed commercial lease when an online activation key is configured."),
}

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def when(schedule: job_schedule.Schedule) -> str:
    """A schedule's time as people read it: 02:05, Monday at 06:30, Every 5 minutes or Every minute."""
    hours, minutes, days = sorted(schedule.hours), sorted(schedule.minutes), sorted(schedule.weekdays)
    if len(hours) == 24 and len(days) == 7:
        if len(minutes) == 60:
            return "Every minute"
        gaps = {b - a for a, b in zip(minutes, minutes[1:])}
        return f"Every {gaps.pop()} minutes" if len(minutes) > 1 and len(gaps) == 1 else f"Every hour at :{minutes[0]:02d}"
    clock = f"{hours[0]:02d}:{minutes[0]:02d}"
    return clock if len(days) == 7 else f"{_DAYS[days[0]]} at {clock}"


def _order(schedule: job_schedule.Schedule) -> tuple:
    daily = len(schedule.hours) < 24
    return (0 if daily else 1, sorted(schedule.hours)[0] if daily else 0, sorted(schedule.minutes)[0],
            sorted(schedule.weekdays)[0])


def schedule_groups() -> dict[str, list[dict]]:
    """The scheduled jobs the Help lists, in three groups, each as {when, text} in time order. A job of a commercial
    module this register does not have never runs, so it is left out (#1006)."""
    state = entitlements.active()
    out: dict[str, list[dict]] = {GROUP_OWN: [], GROUP_SOURCES: [], GROUP_FEATURES: []}
    for schedule in sorted(job_schedule.all_schedules(), key=_order):
        if schedule.name not in SCHEDULE_TEXT:
            continue
        if state is not None and not entitlements.command_allowed(state, schedule.argv, write=False):
            continue
        group, text = SCHEDULE_TEXT[schedule.name]
        out[group].append({"name": schedule.name, "when": when(schedule), "text": text})
    return out


def facts(registry: Registry) -> dict:
    """Everything the Help templates take from this module, in one context value."""
    return {
        "category_rows": category_rows(registry),
        "stage_rows": stage_rows(),
        "ready_reports": ready_made_reports(),
        "record_types_text": record_types_text(),
        "role_actions": role_action_rows(),
        "schedule": schedule_groups(),
        "category_count": len(CATEGORY_ORDER),
        "stage_count": len(constants.LIFECYCLE_STAGES),
        "report_count": len(ready_made_reports()),
        "action_count": len(permissions.ACTIONS),
    }

