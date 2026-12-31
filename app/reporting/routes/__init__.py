"""Routes of the reporting domain.

ROUTER_MODULES lists the modules here that define a ``router``, in the order they are registered: FastAPI
answers a URL with the first route that matches, so a fixed path must come before a ``{param}`` path it would
otherwise be taken for. app/main.py includes the domains in its DOMAINS order. A new route module is listed here;
tests/test_domain_layout.py fails when one is missing.
"""

ROUTER_MODULES = [
    "dashboard",
    "dashboard_pages",  # /dashboard/edit and /admin/dashboard: arranging Home (2.48.0)
    "first_discovery",  # /reports/first-discovery: First-Discovery Report & pilot diff (Wave 21, #587)
    "exports",  # CSV exports and ISO 27001 5.9 register
]
