"""Help and guidance pages (1.1). Static content; any signed-in user.

2.20.0: staff accounts (the level below viewer) see only STAFF_PAGES; the index lists only those for them and
any other page answers 403.

2.48.0 (help rewrite): "Setting up" is for admins only, so every other level answers 403 for it. "Using the
register" is for everyone but Staff. A page per connector (/help/connectors/<kind>) answers for everyone but
Staff, and an unknown kind is 404. The index shows the connector pages to Admins and Editors only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.models import User
from app import constants
from app import hosting
from app.platform.services import entitlements, help_connectors, help_facts, problem_reports, telemetry
from app.register.services.categories import registry
from app.templating import render
from app.deps import get_db, user_dep

router = APIRouter()

# slug -> (title, one-line summary). Each page is templates/help_<slug with - as _>.html.
PAGES: dict[str, tuple[str, str]] = {
    "setting-up": ("Setting up", "For the administrators of a new organisation, in order: sign-in, companies, people, connectors, alerts, branding, roles and scheduled jobs."),
    "backups-telemetry": ("Backups and usage information", "How the register is backed up, and what usage information is recorded, for administrators."),  # 2.51.0
    "using": ("Using the register", "Task by task for everyone who uses the register: finding and changing assets, lists and saved views, suggestions, the Explorer, reports, trend graphs, Home and reporting a problem."),
    "getting-started": ("Getting started", "What the register is for, the four access levels, and a typical week."),
    "categories": ("Asset categories", f"The {len(help_facts.CATEGORY_ORDER)} built-in categories, what belongs in each and which fields they use."),
    "ownership": ("Ownership and classification", "Owners, custodians and users; sensitivity labels; C, I and A ratings."),
    "lifecycle": ("Lifecycle, reviews and disposal", f"The {len(constants.LIFECYCLE_STAGES)} stages, owner confirmations, moves, repairs and the evidence disposal needs."),
    "suppliers": ("Suppliers and due diligence", "Adding suppliers, the built-in vendor list and supplier reviews."),
    "requests": ("Software requests", "How Freshservice requests, the reviews and the DPIA end up in the register."),
    "connectors": ("Connectors and discovered assets", "What each connector imports, how devices are matched, and how to triage what it finds."),
    "iso27001": ("ISO 27001 mapping", "Which ISO/IEC 27002:2022 controls the register supports, and how."),
    "signing-in": ("Signing in", "Passwords, the authenticator app, password reset, invitations, Microsoft sign-in and break-glass admins."),
    "email": ("Email", "How the register sends email, the test email, alert lists, changing the wording and the sent email log."),
    "portal": ("Your items", "What My items shows you, confirming your assets, accepting a device and confirming a delivery."),
}
# #1006: the summaries of a register without Assizio Intelligence, and of one that we do not host.
CORE_SUMMARIES: dict[str, str] = {
    "setting-up": "For the administrators of a new organisation, in order: sign-in, people, connectors, alerts, branding, users and scheduled jobs.",
    "using": "Task by task for everyone who uses the register: finding and changing assets, lists and saved views, suggestions, reports, Home and reporting a problem.",
    "email": "How the register sends email, the test email, changing the wording and the sent email log.",
}
SELF_HOSTED_SUMMARIES: dict[str, str] = {
    "backups-telemetry": "What to copy so that the register can be restored, and what usage information is recorded, for administrators.",
}
STAFF_PAGES = ("portal", "signing-in")
ADMIN_PAGES = ("setting-up", "backups-telemetry")


def _pages_for(request: Request, user: User) -> dict[str, tuple[str, str]]:
    pages = dict(PAGES)
    settings = getattr(request.app.state, "settings", None)
    if not entitlements.active_can_read(entitlements.INTELLIGENCE):
        pages.update({slug: (PAGES[slug][0], text) for slug, text in CORE_SUMMARIES.items()})
    if not hosting.hosted():
        pages.update({slug: (PAGES[slug][0], text) for slug, text in SELF_HOSTED_SUMMARIES.items()})
    if not problem_reports.available(settings):
        title, summary = pages["using"]
        pages["using"] = (title, summary.replace(", Home and reporting a problem.", " and Home."))
    if not telemetry.notice_available(settings):
        pages["backups-telemetry"] = ("Backups", "What to copy so that the register can be restored, for administrators.")
    if user.role == "staff":
        return {slug: pages[slug] for slug in STAFF_PAGES}
    if user.role == "admin":
        return pages
    return {slug: page for slug, page in pages.items() if slug not in ADMIN_PAGES}


def _connector_pages_for(request: Request, user: User) -> dict:
    """The connector pages the index lists: Admins and Editors (2.48.0)."""
    if user.role in ("admin", "editor"):
        return help_connectors.available_pages(entitlements.current(request))
    return {}


@router.get("/help")
def help_index(request: Request, user: User = Depends(user_dep("staff"))) -> Response:
    return render(request, "help_index.html", nav="help", pages=_pages_for(request, user),
                  connector_pages=_connector_pages_for(request, user))


@router.get("/help/connectors/{kind}")
def help_connector(request: Request, kind: str, user: User = Depends(user_dep("staff"))) -> Response:
    page = help_connectors.available_pages(entitlements.current(request)).get(kind)
    if page is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Help page not found")
    pages = _pages_for(request, user)
    if "connectors" not in pages:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    return render(request, "help_connector.html", nav="help", title=page["title"], pages=pages,
                  slug="connectors", kind=kind, page=help_connectors.worded(page, hosting.hosted()))


@router.get("/help/{slug}")
def help_page(request: Request, slug: str, db: Session = Depends(get_db),
              user: User = Depends(user_dep("staff"))) -> Response:
    pages = _pages_for(request, user)
    if slug not in PAGES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Help page not found")
    if slug not in pages:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
    title, _summary = pages[slug]
    return render(request, f"help_{slug.replace('-', '_')}.html", nav="help", title=title, pages=pages, slug=slug,
                  connector_pages=help_connectors.available_pages(entitlements.current(request)), **help_facts.facts(registry(db)))
