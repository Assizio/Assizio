"""The feature catalogue (2.51.0, #269; docs/HOSTED-SERVICE-SPEC.md, design call 17).

Every route maps to a feature id and an action id here, in one place. ``classify(method, route_path)`` works on the
route's own path pattern (``/assets/{asset_id}/edit``), never the requested URL, so nothing a visitor types (an id, a
search, a filter value) can become part of an id. A route whose first part is not listed maps to ``None``, and
tests/test_feature_catalogue.py walks every route of the app and fails on any such route, so a new page must be named
here before it ships.

- The feature comes from the route's first part, or its first two for the grouped areas (``admin``, ``reports``,
  ``api``, ``integrations``, ``account``, ``support``).
- The action is the feature plus a verb: the route's last fixed part when it is one of ``VERBS`` (``edit``,
  ``export``, ``sync`` and so on), otherwise ``view`` for reads and ``save`` for other methods.
"""
from __future__ import annotations

FEATURES: dict[str, str] = {
    "": "home",
    "dashboard": "home",
    "assets": "assets",
    "discovered": "discovered",
    "contracts": "contracts",
    "renewals": "contracts",
    "business-apps": "business_apps",  # 3.10.0 (#520 Slice 1C)
    "services": "business_services",  # 3.13.0 (#186)
    "suppliers": "suppliers",
    "suppliers.csv": "suppliers",
    "software": "software_catalogue",
    "software.csv": "software_catalogue",
    "people": "people",
    "teams": "teams",
    "locations": "locations",
    "requests": "software_requests",
    "licences": "licences",
    "directory": "microsoft_365",
    "identities": "identities",
    "sharepoint": "sharepoint",
    "mailboxes": "mailboxes",  # #271
    "records": "discussion",  # A4: comments, follows and mentions on a record
    "comments": "discussion",
    "notifications": "notifications",
    "send": "service_desk",
    "service-requests": "service_desk",
    "bulk": "bulk_actions",
    "suggestions": "suggestions",  # A5 (#97)
    "a": "labels",  # A5 (#95): a label's short link
    "labels": "labels",
    "labels.pdf": "labels",
    "stock-takes": "stock_takes",
    "stock": "stockrooms",  # 3.13.0 (#203)
    "repairs": "repairs",  # 3.13.0 (#205)
    "moves": "moves",  # 3.13.0 (#206)
    "disposals": "disposals",  # 3.13.0 (#204): disposal batches
    "explore": "explorer",
    "search": "search",
    "quick": "quick_add",
    "import": "csv_import",
    "export": "exports",
    "audit": "audit_log",
    "checkouts": "checkouts",
    "my-assets": "my_items",
    "my-reports": "problem_reports",
    "report": "problem_reports",
    "feature-requests": "feature_requests",
    "whats-new": "whats_new",
    "roadmap": "roadmap",
    "editions": "settings",
    "help": "help",
    "login": "sign_in",
    "logout": "sign_in",
    "password": "password_reset",
    "invite": "invitations",
    "auth": "microsoft_sign_in",
    "freshservice": "freshservice",
    "branding": "branding",
    "branding.css": "branding",
    "integrations": "connectors",
    "connections": "connectors",  # #276: the Connector syncs page
    "account": "account",
    "account/mfa": "authenticator",
    "account/entra": "microsoft_sign_in",
    "account/password": "account",
    "account/notifications": "notifications",
    "admin": "settings",
    "admin/branding": "branding",
    "admin/categories": "categories",
    "admin/checkout": "checkouts",
    "admin/classification": "classification",
    "admin/companies": "companies",
    "admin/relationship-evidence": "relationship_evidence",
    "admin/access-reviews": "access_reviews",
    "list-views": "list_views",
    "admin/coverage-alerts": "coverage_alerts",
    "admin/dashboard": "home",
    "admin/email": "email_settings",
    "admin/email-alerts": "email_alerts",
    "admin/fields": "custom_fields",
    "admin/owner-confirmation": "owner_confirmation",
    "admin/people-import": "people_import",
    "admin/problem-reports": "problem_reports",
    "admin/roles": "custom_roles",
    "admin/sign-in": "sign_in_settings",
    "admin/tags": "tags",
    "admin/tokens": "api_tokens",
    "admin/service-accounts": "service_accounts",  # 3.13.0 (#540)
    "admin/users": "users",
    "admin/warranty": "warranty",
    "admin/notifications": "notifications",
    "admin/service-desk": "service_desk",
    "admin/setup": "setup_mode",
    "admin/software-sources": "software_sources",
    "admin/suggestions": "suggestions",
    "admin/backups": "backups",
    "admin/telemetry": "telemetry_notice",
    "reports": "reports",
    "reports/query": "query_builder",
    "api/v1/queries": "query_builder",
    "reports/builder": "report_builder",
    "reports/trends": "trends",
    "reports/coverage": "coverage_report",
    "reports/coverage.csv": "coverage_report",
    "reports/coverage-gaps": "coverage_gaps",
    "reports/coverage-gaps.csv": "coverage_gaps",
    "reports/checkouts": "checkouts",
    "reports/checkouts.csv": "checkouts",
    "reports/confirmations": "owner_confirmation",
    "reports/confirmations.csv": "owner_confirmation",
    "reports/leavers": "leavers",
    "reports/leavers.csv": "leavers",
    "reports/software": "software_report",
    "reports/software.csv": "software_report",
    "api": "api",
    "api/v1": "api",
    "api/worker": "api",  # #271: the Exchange worker (api_exchange)
    "api/explorer": "explorer",  # 3.11.0 (#521 Slice 2C): the Explorer canvas's graph and search API
    "support": "support",
    "support/login": "support",
    "support/logout": "support",
    "support/reports": "support",
    "support/telemetry": "support",
    # 2.59.0: AI assistants (the MCP server, its OAuth authorisation server and metadata)
    "mcp": "assistants",
    "oauth": "assistants",
    ".well-known": "assistants",
    "admin/ai": "ai_settings",
    "account/assistants": "assistants",
    "ai": "assistants",  # 3.7.0 (#497): the page where a person confirms or rejects an assistant's change
    "healthz": "health",
    "readyz": "health",
    "static": "static",
}
GROUPED = frozenset({"admin", "reports", "api", "integrations", "account", "support"})
VERBS = frozenset({
    "new", "edit", "delete", "export", "import", "sync", "test", "run", "preview", "confirm", "csv", "pack", "reset",
    "lock", "unlock", "send", "reply", "status", "enable", "disable", "move", "accept", "retire", "return", "checkout",
    "download", "link", "unlink", "start", "callback", "code", "enrol", "recovery", "invite", "rename", "share",
    "duplicate", "runs", "review", "exclude", "include", "remove", "add", "support", "consent", "owner",
})


def _parts(path: str) -> list[str]:
    return [p for p in (path or "").split("/") if p]


def feature_of(route_path: str) -> str | None:
    parts = _parts(route_path)
    first = parts[0] if parts else ""
    if first == "api" and len(parts) > 2 and not parts[2].startswith("{"):
        named = FEATURES.get(f"api/{parts[1]}")
        if named and named != "api":  # an API that belongs to a page's feature (3.11.0: the Explorer's)
            return named
        return named and f"api_{parts[2].replace('-', '_')}"
    if first in GROUPED and len(parts) > 1 and not parts[1].startswith("{"):
        named = FEATURES.get(f"{first}/{parts[1]}")
        if named:
            return named
    return FEATURES.get(first)


def classify(method: str, route_path: str) -> tuple[str, str] | None:
    """(feature, action) for a route, or None when the catalogue does not name it."""
    feature = feature_of(route_path)
    if feature is None:
        return None
    statics = [p for p in _parts(route_path) if not p.startswith("{")]
    last = statics[-1].replace(".csv", "") if statics else ""
    if last in VERBS:
        verb = last
    elif statics and statics[-1].endswith(".csv"):
        verb = "csv"
    else:
        verb = "view" if method.upper() in ("GET", "HEAD") else "save"
    return feature, f"{feature}.{verb}"
