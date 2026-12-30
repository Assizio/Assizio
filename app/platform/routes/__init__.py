"""Routes of the platform domain.

ROUTER_MODULES lists the modules here that define a ``router``, in the order they are registered: FastAPI
answers a URL with the first route that matches, so a fixed path must come before a ``{param}`` path it would
otherwise be taken for. app/main.py includes the domains in its DOMAINS order. A new route module is listed here;
tests/test_domain_layout.py fails when one is missing.
"""

ROUTER_MODULES = [
    "auth",
    "audit",
    "access_reviews",
    "ownership",  # /admin/users/owner: an Owner hands the register to another Admin (#1005); before admin's {user_id} paths
    "admin",  # user management
    "api",  # /api/v1 JSON
    "api_write",  # /api/v1 changes with scoped API tokens (2.23.0)
    "help",  # help and guidance pages (1.1)
    "branding_assets",  # public /branding.css and /branding/files/{name} (1.2.0)
    "branding",  # admin /admin/branding page: organisation name, logos, accent colour, sign-in message; reset (1.2.0)
    "sso",  # Microsoft Entra ID sign-in: start, callback, link, unlink (2.2.0)
    "sso_admin",  # admin /admin/sign-in page: Microsoft sign-in settings (2.2.0)
    "mail_admin",  # admin /admin/email pages: settings, test email, wording, send log (2.3.0)
    "invitations",  # invitation links to set a password, public, and the admin send (2.16.0)
    "mfa",  # authenticator app: the code step, set-up, recovery codes, admin removal (2.18.0)
    "password_reset",  # self-service password reset: request form and the emailed link (2.19.0)
    "whats_new",  # /whats-new and /roadmap, from data files that ship with the release (2.35.0)
    "problem_reports",  # report a problem, feature requests, My reports, admin read-only list (2.36.0)
    "hosted_service",
    "support",  # support access: its own sign-in, reports, replies and statuses (2.36.0)
    "modules",  # admin /admin/modules: the optional modules and modes (3.10.0, #520)
    "setup_mode",  # admin /admin/setup: Setup / Implementation Mode readiness & baseline (#697)
    "editions",  # /editions: calm Core showcase of optional commercial add-on modules (#1050)
]
