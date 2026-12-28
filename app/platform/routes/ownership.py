"""Transfer ownership (#1005): an Owner makes another Admin the Owner. Part of Core; needs no commercial package."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.deps import form_fields, get_db, user_dep
from app.ids import parse_id
from app.models import User
from app.platform.services import access, companies, ownership, sso
from app.platform.services.form_errors import FieldError
from app.security import require_csrf
from app.templating import render

router = APIRouter()
PATH = "/admin/users/owner"


def owner_only(user: User = Depends(user_dep("admin"))) -> User:
    if not ownership.is_owner(user):
        raise HTTPException(status_code=403, detail="Only an Owner can transfer ownership.")
    return user


def _page(request: Request, db: Session, user: User, values: dict[str, str], errors: list[FieldError]) -> Response:
    several = companies.several(db)
    return render(request, "owner_transfer.html", nav="users", values=values, errors=errors,
                  limited_after=access.limited_without_ownership(db, user),
                  candidates=ownership.candidates(db, sso.current_policy(request.app)),
                  company_names={c.id: c.name for c in companies.all_companies(db)} if several else {})


@router.get(PATH)
def transfer_page(request: Request, db: Session = Depends(get_db), user: User = Depends(owner_only)) -> Response:
    return _page(request, db, user, {}, [])


@router.post(PATH)
def transfer(request: Request, db: Session = Depends(get_db), user: User = Depends(owner_only),
             _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    stay = form.get("after") == "stay"
    try:
        target = ownership.transfer(db, user, parse_id(form.get("owner_id")), form.get("confirm_email") or "", stay,
                                    sso.current_policy(request.app))
    except ownership.OwnershipError as exc:
        db.rollback()
        if not exc.field:  # another Owner removed this one while the form was open
            raise HTTPException(status_code=403, detail=str(exc)) from None
        return _page(request, db, user, form, [FieldError(str(exc), exc.field)])
    name = target.display_name
    db.commit()
    request.session["flash"] = (f"{name} is now an Owner too." if stay
                                else f"{name} is now the Owner. You are an Admin.")
    # A limit by tag that ownership had lifted counts again, and People and sign-in is for unlimited Admins only.
    return RedirectResponse(url="/" if access.is_limited(db, user) else "/admin/users", status_code=303)
