"""What's new and the roadmap (2.35.0, FINAL; docs/WHATS-NEW-SPEC.md): two read-only pages for everyone signed in,
the Staff level included. Both read data files that ship with the release; neither calls anything outside the app."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import Response

from app.models import User
from app import hosting
from app.platform.services import entitlements
from app.platform.services import roadmap as roadmap_service
from app.platform.services import whats_new as whats_new_service
from app.templating import render
from app.deps import get_db, user_dep

router = APIRouter()


@router.get("/whats-new")
def whats_new(request: Request, db: Session = Depends(get_db), user: User = Depends(user_dep("staff"))) -> Response:
    # #268 (Task X4): people are told of a new version once. The worker does it when it starts (#1006); this covers a
    # register whose worker is not running.
    whats_new_service.announce(db)
    db.commit()
    releases, problem = whats_new_service.load()
    state = entitlements.current(request)
    releases = whats_new_service.for_edition(releases, state)
    return render(request, "whats_new.html", nav="whats_new", releases=releases,
                  needs_admin=whats_new_service.needs_admin(releases), problem=problem,
                  core_only=whats_new_service.core_only(state))


@router.get("/roadmap")
def roadmap(request: Request, user: User = Depends(user_dep("staff"))) -> Response:
    data, problem = roadmap_service.load()
    if data is not None and not hosting.hosted():
        data = roadmap_service.without_hosting(data)
    return render(request, "roadmap.html", nav="roadmap", roadmap=data, statuses=roadmap_service.STATUSES,
                  problem=problem, core_only=whats_new_service.core_only(entitlements.current(request)))
