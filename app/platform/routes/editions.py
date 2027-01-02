"""Editions showcase page (DDR-052).

Gives Viewer, Editor, Admin, and custom-role users a calm overview of Assizio Core
and the unified Assizio Intelligence commercial platform without cluttering
operational navigation or adding dead links. Staff accounts stay on their focused
My items / Help view.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.deps import get_db, user_dep
from app.models import User
from app.platform.services import access, editions_catalog, entitlements
from app.templating import render

router = APIRouter()

PAGE = "/editions"


@router.get(PAGE)
def editions_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    state = entitlements.current(request)
    statuses = {
        mod.key: editions_catalog.module_status_badge(state, mod.key)
        for mod in editions_catalog.ADDON_MODULES
    }
    unentitled = [mod for mod in editions_catalog.ADDON_MODULES if not state.can_read(mod.key)]
    # Only full Admins (without a tag limit) have the Settings rail/tabs; everyone else arrives from Help.
    in_settings = user.role == "admin" and access.limit_for(db, user) is None
    nav_key = "editions" if in_settings else "help"
    return render(
        request,
        "editions.html",
        nav=nav_key,
        in_settings=in_settings,
        modules=editions_catalog.ADDON_MODULES,
        pillars=editions_catalog.INTELLIGENCE_PILLARS,
        comparison_rows=editions_catalog.EDITION_COMPARISON_ROWS,
        statuses=statuses,
        unentitled=unentitled,
        website_urls=editions_catalog.WEBSITE_URLS,
        licensing_email=editions_catalog.LICENSING_EMAIL,
        licensing_mailto=editions_catalog.LICENSING_MAILTO,
    )
