"""Custom roles (2.47.0, issue #83; docs/TENANTS-ROLES-SPEC.md design calls 11 to 19). FINAL.

One place decides what a custom role may reach:

- ``AREAS``: the parts of the register a custom role is given none, view, or view and edit on.
- ``ACTIONS``: run connectors, manage alerts, manage tags and rules, see reports.
- ``rule_for(method, path)`` maps every route to exactly one rule: an area at a level (``("area", "assets", "view")``),
  an action (``("action", "see_reports")``), ``SIGNED_IN`` (everyone signed in: the portal, help, the account pages)
  or ``BUILT_IN`` (built-in roles only: users, roles, sign-in, connector settings, branding, companies, mail, every
  other settings page). A route the table does not name is ``BUILT_IN``, so a new page is closed to custom roles until
  someone maps it; tests/test_custom_role_routes.py walks every route and proves it.
- ``allows(role, method, path)`` is asked by app/deps.py for a person whose role is ``custom``, on every request,
  with the role read from the database for that request (design call 16), so a change takes effect at once.

The built-in roles (Staff, Viewer, Editor, Admin, Owner) keep their rank check in app/deps.py unchanged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

AREAS = {
    "assets": "Assets",
    "people": "People and teams",
    "contracts": "Contracts",
    "suppliers": "Suppliers",
    "licences": "Licences",
    "sites": "SharePoint sites",
    "apps": "Apps and agents",
}
LEVELS = ("none", "view", "edit")
ACTIONS = {
    "run_connectors": "Run connectors and imports",
    "manage_alerts": "Manage alerts",
    "manage_tags": "Manage tags and rules",
    "see_reports": "See reports",
    "send_records": "Send records by email",  # #266: off by default
}
SIGNED_IN = ("signed_in",)
BUILT_IN = ("built_in",)
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _area(name: str, level: str | None = None):
    assert name in AREAS and level in (None, "view", "edit")
    return ("area", name, level)  # level None: view for reads, edit for every other method


def _action(name: str):
    assert name in ACTIONS
    return ("action", name)


# (methods or None for any, pattern, rule). First match wins; patterns match the route's own path pattern
# (``/assets/{asset_id}``), never a requested URL, so a crafted URL cannot pick a rule.
_RULES: list[tuple[frozenset[str] | None, str, tuple]] = [
    # Whole-register or settings pages that stay with built-in roles whatever the prefix.
    (None, r"/export/register", BUILT_IN),
    (None, r"/assets/saved-filters/shared/.*", BUILT_IN),
    (None, r"/(assets|people|contracts|suppliers|locations|business-apps|services)/\{[a-z_]+\}/delete", BUILT_IN),
    (None, r"/teams/\{team_id\}/limits", BUILT_IN),
    # #498: erasing a person and exporting everything held about them cross every access limit: built-in Admins only.
    (None, r"/people/\{person_id\}/(erase|export)", BUILT_IN),
    # #270: linking a directory account to a person changes what leavers and licences read, so Admins only.
    (None, r"/people/\{person_id\}/directory(/.*)?", BUILT_IN),
    # #116: relinking a rehired leaver updates SignInAccount SSO identity, so built-in Admins only.
    (None, r"/reports/leavers/\{person_id\}/relink", BUILT_IN),
    # A4 (docs/NOTES-NOTIFY-SPEC.md): comments, follows and mentions check the record in services/records; the
    # notification centre is everyone's own; the organisation defaults and the service desk list are Admins'.
    (None, r"/records/\{kind\}/\{record_id\}/(comments|follow|unfollow|mentions|notes)", SIGNED_IN),
    (None, r"/comments/\{comment_id\}/(edit|delete|resolve|reopen|pin|unpin)", SIGNED_IN),
    (None, r"/notifications(/(count|panel|read))?", SIGNED_IN),
    # 3.7.0 (#497): the page where a person confirms an assistant's change. It shows only their own previews, and
    # confirming checks again that their role allows the tool (assistant_tools.confirm_preview). Never Staff.
    (None, r"/ai/changes/\{preview_id\}(/(confirm|reject))?", SIGNED_IN),
    (None, r"/account/notifications", SIGNED_IN),
    (frozenset(READ_METHODS), r"/editions", SIGNED_IN),
    (None, r"/list-views(/.*)?", SIGNED_IN),
    (None, r"/admin/notifications", BUILT_IN),
    (None, r"/admin/setup(/.*)?", BUILT_IN),
    (None, r"/admin/updates(/.*)?", BUILT_IN),
    (None, r"/admin/service-desk(/.*)?", BUILT_IN),
    (None, r"/send(/(preview|confirm))?", _action("send_records")),
    (None, r"/service-requests/\{request_id\}/(reference|close)", _action("send_records")),
    (frozenset({"POST"}), r"/bulk/tags", _area("assets", "edit")),
    (frozenset({"POST"}), r"/bulk/(stage|disposal-batch)", _area("assets", "edit")),  # 3.13.0 (#201, #204)
    # #403: exporting a selection is a read. Viewers may; services/service_desk.reload keeps each kind to the areas
    # (and tags) the person can view, so a role with view on contracts only still gets contracts, never assets.
    (frozenset({"POST"}), r"/bulk/export", SIGNED_IN),
    # #403: a personal saved filter is the person's own view of the list, so view on assets is enough to keep one.
    (frozenset({"POST"}), r"/assets/saved-filters(/\{filter_id\}/(delete|rename))?", _area("assets", "view")),
    # A5 (docs/RECS-LABELS-SPEC.md): suggestions and labels keep to what the reader may see (services/suggestions,
    # the asset scope); the short link answers like the asset page and lets Staff confirm their own devices; the
    # thresholds are Admins'. Stock-takes: reading needs view on assets, running needs the action.
    (None, r"/admin/suggestions(/lifecycle)?", BUILT_IN),
    # Unified Governance Inbox (Wave 17, Item 15): every finding is one stored case. Reading needs view on assets
    # (identity findings also check identity.can_view); actions check visibility, edit rights, and module write access.
    (frozenset({"GET"}), r"/suggestions", _area("assets", "view")),
    (frozenset({"GET"}), r"/exposures", _area("assets", "view")),
    (frozenset({"POST"}), r"/suggestions/refresh", _area("assets", "edit")),
    (frozenset({"GET"}), r"/suggestions/inbox", _area("assets", "view")),
    (frozenset({"GET"}), r"/suggestions/inbox/\{suggestion_id\}/\{form_name\}", SIGNED_IN),
    (frozenset({"POST"}), r"/suggestions/inbox/\{suggestion_id\}/(accept|dismiss|snooze|case|recheck|relationship)", SIGNED_IN),
    (None, r"/a/\{tag\}(/confirm)?", SIGNED_IN),
    (READ_METHODS, r"/reports/historical-counts(/\{stock_take_id\})?", _area("assets", "view")),
    (frozenset({"POST"}), r"/assets/\{asset_id\}/missing/clear", _area("assets", "edit")),
    # #271: the mailbox settings hold the Exchange worker's certificate, so built-in Admins only.
    (None, r"/mailboxes/(settings|certificate(/replace|\.cer)?)", BUILT_IN),
    (None, r"/mailboxes/worker-certificate(/clear)?", BUILT_IN),
    # Actions.
    (frozenset({"POST"}), r"/integrations/\{kind\}/sync", _action("run_connectors")),
    (frozenset({"POST"}), r"/integrations/c/\{integration_id\}/sync", _action("run_connectors")),  # one connection
    (frozenset({"GET"}), r"/connections/sync", _action("run_connectors")),  # #276: the Sync page, no settings
    (frozenset({"POST"}), r"/(directory|sharepoint|licences|mailboxes)/import", _action("run_connectors")),
    (frozenset({"POST"}), r"/admin/people-import/entra/run", _action("run_connectors")),
    (None, r"/admin/email-alerts(/.*)?", _action("manage_alerts")),
    (None, r"/admin/field-priorities(/.*)?", BUILT_IN),
    (None, r"/admin/webhooks(/.*)?", BUILT_IN),
    (None, r"/admin/tags(/.*)?", _action("manage_tags")),
    # Wave 6 (#632) + Wave 16: Coverage policy deletion & migration notice stay built-in only; creating/editing policies, running notifications & managing exceptions need assets:edit.
    (None, r"/reports/coverage-policies/\{policy_id\}/delete", BUILT_IN),
    (frozenset({"POST"}), r"/reports/coverage-policies/migration-notice/dismiss", BUILT_IN),
    (frozenset(READ_METHODS), r"/reports/coverage-policies/(new|\{policy_id\}/edit)", _area("assets", "edit")),
    (frozenset({"POST"}), r"/reports/coverage-policies(/\{policy_id\}(/notify|/exceptions(/\{exception_id\}/revoke)?)?)?", _area("assets", "edit")),
    (frozenset({"POST"}), r"/reports/first-discovery/snapshot", BUILT_IN),
    (frozenset({"POST"}), r"/reports/leavers/\{person_id\}/case/(start|\{case_id\}/(actions/\{action_id\}/(handover|ticket|exception|reopen)|verify|complete|evidence-pack))", _area("assets", "edit")),
    (None, r"/reports/certifications(/.*)?", BUILT_IN),
    (None, r"/reports(/.*)?", _action("see_reports")),
    (frozenset({"POST"}), r"/api/v1/queries/run", _action("see_reports")),
    (frozenset(READ_METHODS), r"/api/v1/coverage-policies(/\{policy_id\})?", _action("see_reports")),
    # 2.48.0: everyone with a dashboard arranges their own Home; its tiles keep to what the role may see.
    (None, r"/dashboard(/.*)?", SIGNED_IN),
    (None, r"/integrations/(vcenter|configmgr|azure)/missing", _action("see_reports")),
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md call 14): account access reads Microsoft 365 data, so view on apps; the
    # page, the API route and the assistant tool also ask for view on People (services/identity.can_view).
    (frozenset(READ_METHODS), r"/people/\{person_id\}/access", _area("apps", "view")),
    (frozenset(READ_METHODS), r"/api/v1/people/\{person_id\}/access", _area("apps", "view")),
    (frozenset(READ_METHODS), r"/api/v1/people(/\{person_id\})?", _area("people", "view")),
    (frozenset(READ_METHODS), r"/api/v1/suggestions(/\{suggestion_id\})?", _area("assets", "view")),
    (frozenset(READ_METHODS), r"/api/v1/identities(/\{identity_id\})?", _area("apps", "view")),
    # Areas.
    (None, r"/(assets|discovered)(/.*)?", _area("assets")),
    (None, r"/import/assets(/.*)?", _area("assets", "edit")),
    (None, r"/reconciliation(/.*)?", _area("assets", "edit")),
    (None, r"/export/assets\.csv", _area("assets", "view")),
    # 3.10.0 (#520) / 3.11.0 (#521): the explorer pages, graph/search APIs and manual links enforce per-area
    # SearchScope and edit checks in services/explorer.py.
    (frozenset({"GET"}), r"/explore", SIGNED_IN),
    (frozenset(READ_METHODS), r"/api/explorer/(graph|search|criticality|relationship-evidence)", SIGNED_IN),
    (frozenset({"POST"}), r"/explore/links", SIGNED_IN),
    (None, r"/explore/asset/.*", _area("assets", "view")),
    (None, r"/explore/supplier/.*", _area("suppliers", "view")),
    (None, r"/explore/(publisher|product)/.*", _area("suppliers", "view")),
    (None, r"/software/evidence/review", BUILT_IN),
    (None, r"/admin/software-sources(/.*)?", BUILT_IN),
    (None, r"/admin/saas/entra", BUILT_IN),
    (None, r"/admin/observed-connections(/.*)?", BUILT_IN),
    (None, r"/(api/v1/)?software(\.csv|/.*)?", _area("assets")),
    (None, r"/search/assets", _area("assets", "view")),
    (None, r"/locations(/.*)?", _area("assets")),
    # 3.13.0 (#201): repairs, moves and disposal batches sit in the register beside the assets they record.
    (None, r"/(repairs|moves|disposals)(/.*)?", _area("assets")),
    # 3.10.0 (#520 Slice 1C): business applications sit in the register beside the assets they run on.
    (None, r"/business-apps(/.*)?", _area("assets")),
    # 3.13.0 (#186): business services sit beside the business applications and assets that support them.
    (None, r"/services(/.*)?", _area("assets")),
    (None, r"/quick/(locations|vendor-catalogue)", _area("assets", "edit")),
    (None, r"/api/v1/assets(/.*)?", _area("assets")),
    (None, r"/api/v1/summary", _area("assets", "view")),
    (None, r"/(people|teams)(/.*)?", _area("people")),
    (None, r"/quick/people", _area("people", "edit")),
    (None, r"/explore/person/.*", _area("people", "view")),
    (None, r"/(contracts|renewals)(/.*)?", _area("contracts")),
    (None, r"/export/contracts\.csv", _area("contracts", "view")),
    (None, r"/api/v1/contracts(/.*)?", _area("contracts")),
    (None, r"/suppliers(\.csv|/.*)?", _area("suppliers")),
    (None, r"/quick/suppliers", _area("suppliers", "edit")),
    (frozenset(READ_METHODS), r"/licences(/.*)?", _area("licences", "view")),
    (frozenset(READ_METHODS), r"/sharepoint(/.*)?", _area("sites", "view")),
    (frozenset(READ_METHODS), r"/directory(/.*)?", _area("apps", "view")),
    (frozenset(READ_METHODS), r"/identities(/.*)?", _area("apps", "view")),
    (frozenset(READ_METHODS), r"/explore/identity/.*", _area("apps", "view")),
    (frozenset({"POST"}), r"/identities/\{identity_id\}/owner", _area("apps", "edit")),
    (frozenset({"POST"}), r"/identities/\{identity_id\}/owner-suggestion/ask", _area("apps", "edit")),
    (frozenset({"POST"}), r"/my-assets/nhi-ownership/\{suggestion_id\}", SIGNED_IN),
    (frozenset({"POST"}), r"/my-assets/offboarding-handover/\{action_id\}", SIGNED_IN),
    (frozenset({"POST"}), r"/my-assets/ai-proposals/\{proposal_id\}", SIGNED_IN),
    (frozenset(READ_METHODS), r"/mailboxes(/.*)?", _area("apps", "view")),  # #271: as the Microsoft 365 page
]
_COMPILED = [(methods, re.compile(pattern + r"\Z"), rule) for methods, pattern, rule in _RULES]


def rule_for(method: str, path: str, minimum: str | None = None) -> tuple:
    """The one rule for a route (method and path pattern). ``minimum`` is the route's built-in minimum role:
    a route open to Staff is open to everyone signed in, custom roles included; an area rule without a fixed level
    asks for edit on a route built-in roles open only to Editors (a new or edit form), view on other reads."""
    if minimum == "staff":
        return SIGNED_IN
    method = method.upper()
    for methods, pattern, rule in _COMPILED:
        if (methods is None or method in methods) and pattern.match(path):
            if rule[0] == "area" and rule[2] is None:
                read = method in READ_METHODS and minimum not in ("editor", "admin")
                return ("area", rule[1], "view" if read else "edit")
            return rule
    return BUILT_IN


@dataclass(frozen=True)
class Grants:
    """A custom role's permissions, cleaned: unknown keys dropped, unknown levels read as none."""

    areas: dict[str, str]
    actions: frozenset[str]

    def level(self, area: str) -> str:
        return self.areas.get(area, "none")

    def can(self, area: str, level: str = "view") -> bool:
        have = self.level(area)
        return have == "edit" or (level == "view" and have == "view")


def clean(permissions: dict | None) -> Grants:
    data = permissions if isinstance(permissions, dict) else {}
    maybe_areas = data.get("areas")
    raw_areas: dict = maybe_areas if isinstance(maybe_areas, dict) else {}
    areas = {name: raw_areas[name] for name in AREAS if raw_areas.get(name) in ("view", "edit")}
    maybe_actions = data.get("actions")
    raw_actions: list = maybe_actions if isinstance(maybe_actions, list) else []
    actions = frozenset(a for a in raw_actions if isinstance(a, str) and a in ACTIONS)
    return Grants(areas, actions)


def to_json(grants: Grants) -> dict:
    return {"areas": dict(sorted(grants.areas.items())), "actions": sorted(grants.actions)}


def allows(grants: Grants, method: str, path: str, minimum: str | None = None) -> bool:
    rule = rule_for(method, path, minimum)
    if rule is SIGNED_IN or rule == SIGNED_IN:
        return True
    if rule[0] == "area":
        return grants.can(rule[1], rule[2])
    if rule[0] == "action":
        return rule[1] in grants.actions
    return False


def grants_of(db, user) -> Grants | None:
    """The person's custom role grants, read from the database now; None for a built-in role."""
    if getattr(user, "role", None) != "custom":
        return None
    from app.models import CustomRole

    role = db.get(CustomRole, user.custom_role_id) if user.custom_role_id else None
    return clean(role.permissions if role else None)


def may_send_records(db, user) -> bool:
    """#266 (docs/NOTES-NOTIFY-SPEC.md call 21): Editors and Admins; a custom role only with "Send records by email";
    never Staff or Viewers."""
    grants = grants_of(db, user)
    if grants is not None:
        return "send_records" in grants.actions
    return getattr(user, "role", None) in ("editor", "admin")


def may_run_connectors(db, user) -> bool:
    """Admins, and a custom role given "run connectors and imports": the Import now buttons on the pages it can see."""
    grants = grants_of(db, user)
    if grants is not None:
        return "run_connectors" in grants.actions
    return getattr(user, "role", None) == "admin"


def user_can(user, area: str, level: str = "view") -> bool:
    """can() with the session the person was loaded in, for services that are handed only the person."""
    from sqlalchemy.orm import object_session

    return can(object_session(user), user, area, level)


def can(db, user, area: str, level: str = "view") -> bool:
    """For pages and services: may this person view (or edit) an area? Built-in roles answer as before: Viewer and
    above view every area they could open, Editor and above edit."""
    grants = grants_of(db, user)
    if grants is not None:
        return grants.can(area, level)
    role = getattr(user, "role", None)
    if level == "edit" or area in EDITOR_VIEW_AREAS:
        return role in ("editor", "admin")
    return role in ("viewer", "editor", "admin")


# Areas built-in roles open only to Editors and Admins, even to look at (2.38.0, 2.45.0, 2.46.0).
EDITOR_VIEW_AREAS = frozenset({"licences", "sites", "apps"})


def custom_grants_by_address(db, addresses) -> dict:
    """#368: the grants of every active custom-role person whose address is among ``addresses``, keyed by the
    lower-cased address. People with a built-in role are left out (they are not limited by areas)."""
    from sqlalchemy import func

    from app.models import SignInAccount, User

    wanted = sorted({str(a).strip().lower() for a in addresses if a})
    if not wanted:
        return {}
    found: dict = {}
    for user in (db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
                 .filter(func.lower(User.email).in_(wanted), User.is_active.is_(True),
                         SignInAccount.role == "custom").all()):
        found[user.email.strip().lower()] = grants_of(db, user)
    return found
