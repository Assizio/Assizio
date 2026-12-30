"""Directory routes: people (User rows), suppliers and locations.

People are User rows managed here. Editing is deliberately limited: editors may
change only display_name and department, only admins may change the email, and
nobody may change role, password or is_active from these pages (that is
/admin/users, a later task).
"""
from __future__ import annotations

import re
from math import ceil
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status as http_status
from fastapi.responses import RedirectResponse
from starlette.responses import Response
from sqlalchemy import false, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app import constants
from app.platform.services.form_errors import FieldError
from app.models import (
    Asset,
    Contract,
    CustomRole,
    Dashboard,
    Location,
    StockTake,
    Report,
    SoftwareRequest,
    Supplier,
    User,
)
from app.models import ApiToken
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.platform.services import audit, companies, modules, permissions
from app.platform.services.pseudonymise import is_erased
from app.register.services import custom_fields, stocktake, supplier_directory, supplier_policy
from app.collaboration.services import selection
from app.collaboration.routes import discussion
from app.register.services import suppliers as suppliers_service
from app.register.services.assets import like_pattern
from app.register.services import asset_fields, list_filters, register_lists
from app.register.services.search_scope import SearchScope, scope_for
from app.templating import render

router = APIRouter()

PER_PAGE = 50
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")




def _paginate(query: Query[Any], page: str) -> tuple[list, int, int, int]:
    """Apply the shared 50-per-page window; returns (items, total, page, pages)."""
    total = query.count()
    try:
        page_number = max(1, int(page))
    except (TypeError, ValueError):
        page_number = 1
    pages = max(1, ceil(total / PER_PAGE))
    page_number = min(page_number, pages)
    items = query.offset((page_number - 1) * PER_PAGE).limit(PER_PAGE).all()
    return items, total, page_number, pages


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

def _person_snapshot(person: User) -> dict:
    return {"email": person.email, "display_name": person.display_name, "department": person.department}


def _person_to_form(person: User) -> dict[str, str]:
    return {
        "email": person.email or "",
        "display_name": person.display_name or "",
        "department": person.department or "",
        "description": person.description or "",
        "notes": person.notes or "",
    }


def _get_person_or_404(db: Session, person_id: int, user: User) -> User:
    """A person of the reader's company, or of any company for an Owner (#851); otherwise not found."""
    person = db.get(User, person_id)
    if person is None or not companies.person_in_reach(db, user, person):
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Person not found")
    return person


def _people_owned_counts(db: Session, scope, ids) -> dict[int, int]:
    rows = (
        db.query(Asset.owner_id, func.count(Asset.id))
        .filter(Asset.owner_id.in_(ids), scope.asset_clause())
        .group_by(Asset.owner_id)
        .all()
    )
    return {owner_id: count for owner_id, count in rows if owner_id is not None}


def _list_search(model, scope: SearchScope, kind: str, needle: str):
    """The list search's condition: the needle in any field the person may see (search_scope.list_search_fields,
    #250); a person who may see none of them finds nothing."""
    pattern = like_pattern(needle)
    names = scope.list_search_fields(kind)
    if not names:
        return false()
    return or_(*(getattr(model, name).ilike(pattern, escape="\\") for name in names))


def _people_context(db: Session, q: str | None, page: str, scope: SearchScope, error: str | None = None, params=None) -> dict:
    query = register_lists.apply(db, scope, "people", params or {}, db.query(User))
    needle = q.strip() if q and q.strip() else None
    if needle:
        query = query.filter(_list_search(User, scope, "person", needle))
    items, total, page_number, pages = _paginate(query.order_by(User.display_name.asc(), User.id.asc()), page)

    def pager_url(target: int) -> str:
        merged = {"q": q or ""}
        if q:
            merged = {key: value for key, value in merged.items() if value}
        merged["page"] = str(target)
        return "/people?" + urlencode(list(merged.items()) + (register_lists.extra(params) if params else []))

    return {
        "people": items,
        "total": total,
        "page": page_number,
        "pages": pages,
        "prev_url": pager_url(page_number - 1) if page_number > 1 else None,
        "next_url": pager_url(page_number + 1) if page_number < pages else None,
        "q": q or "",
        "error": error,
        "owned_counts": _people_owned_counts(db, scope, [p.id for p in items]),
    }


@router.get("/people/filter-values/{key}")
def people_options(key: str, q: str = "", db: Session = Depends(get_db), user: User = Depends(user_dep("viewer"))):
    query = register_lists.choices_query(db, scope_for(user), key)
    return [{"value": v, "label": label} for v, label in register_lists.choices(query, q)]


@router.get("/people")
def people_list(
    request: Request,
    q: str | None = None,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    redirect = selection.select_redirect(request, "/people")  # X3: the bulk bar's GET selection buttons
    if redirect is not None:
        return redirect
    redirect = register_lists.redirect(db, user, "people", request)
    if redirect:
        return redirect
    context = _people_context(db, q, page, scope_for(user), params=request.query_params)
    context["controls"] = register_lists.controls(db, user, "people", "/people", request.query_params, context["total"])
    context["bulk_select"] = selection.list_state(db, user, "person", request, context["total"], "/people")
    return render(request, "people_list.html", nav="people", **context)


@router.get("/people/new")
def new_person_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    return render(
        request,
        "person_form.html",
        nav="people",
        title="New person",
        form_action="/people/new",
        back_url="/people",
        submit_label="Create person",
        values={},
        errors=[],
        is_admin=user.role == "admin",
        is_new=True,  # the email field is shown to editors too: anyone who may create a person types it
    )


@router.post("/people/new")
def create_person(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    email = str(form.get("email") or "").strip().lower()
    display_name = str(form.get("display_name") or "").strip()
    department = str(form.get("department") or "").strip()

    errors: list[str] = []
    if not email:
        errors.append(FieldError("Email is required.", "email"))
    elif not _EMAIL_RE.match(email):
        errors.append(FieldError("Email must look like a valid email address.", "email"))
    elif len(email) > 254:
        errors.append(FieldError("Email must be at most 254 characters.", "email"))
    elif db.query(User).filter(User.email == email).first() is not None:
        errors.append(FieldError("A person with that email already exists.", "email"))
    if not display_name:
        errors.append(FieldError("Name is required.", "display_name"))
    elif len(display_name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "display_name"))
    if len(department) > 200:
        errors.append(FieldError("Department must be at most 200 characters.", "department"))
    if errors:
        return render(
            request,
            "person_form.html",
            nav="people",
            title="New person",
            form_action="/people/new",
            back_url="/people",
            submit_label="Create person",
            values=form,
            errors=errors,
            is_admin=user.role == "admin",
            is_new=True,
        )

    person = User(
        email=email,
        display_name=display_name,
        department=department or None,
        role=constants.DEFAULT_NEW_ROLE,
        password_hash=None,
        is_active=True,
        company_id=user.company_id,  # #851: the company of the person adding them
    )
    db.add(person)
    try:
        db.flush()
    except IntegrityError:  # the same address created twice at once (a double click): the first stands
        db.rollback()
        request.session["flash"] = f"A person with the email address {email} already exists."
        return RedirectResponse("/people", status_code=http_status.HTTP_303_SEE_OTHER)
    audit.record(
        db,
        user.email,
        "create",
        "person",
        person.id,
        f"Created person {person.display_name} ({person.email})",
        changes=audit.diff({}, _person_snapshot(person)),
    )
    db.commit()
    request.session["flash"] = f"Person {person.display_name} created."
    return RedirectResponse("/people", status_code=303)


# 2.40.0 (docs/SIDE-PANELS-SPEC.md, design call 2; 3 Dec 2026): a read-only page per person, Viewer level, the
# row's name link on the People list and the source of its quick view. The route passes only what the People list
# already shows (plus the owned-assets link), never the User row, so the template cannot show more.
def person_facts(db: Session, person: User, scope: SearchScope) -> dict:
    from app.register.services.entra_states import STATE_LABELS

    from app.models import Company
    from app.platform.services import companies

    owned = _people_owned_counts(db, scope, [person.id]).get(person.id, 0)
    related = list_filters.encode({"v": 1, "root": {"match": "all", "children": [
        {"field": "person", "op": "is", "values": [str(person.id)]},
    ]}})
    state = person.entra_account_state
    facts = [
        ("Email", person.email),
        ("Department", person.department or "Not set"),
        ("Access level", constants.ROLE_LABELS.get(person.role, person.role) if person.role else "No sign-in"),
        ("Active", "Yes" if person.is_active else "No"),
        ("Entra account", STATE_LABELS.get(state, state) if state else "Not imported"),
    ]
    if companies.several(db):  # 2.47.0: the company and the Microsoft tenant, with two companies only
        company = db.get(Company, person.company_id) if person.company_id else None
        facts.append(("Company", company.name if company is not None else "Not set"))
        if person.entra_tenant_id:
            facts.append(("Microsoft tenant ID", person.entra_tenant_id))
    return {
        "id": person.id,
        "name": person.display_name,
        "facts": facts,
        "owned": owned,
        "related_href": "/assets?" + urlencode({"expr": related}),
        "owned_href": f"/assets?owner={person.id}",
        "description": person.description or "",  # X1: Description and Notes on the person's page (facts)
        "notes": person.notes or "",
    }


def _role_label(db: Session, account) -> str:
    """The sign-in role in words on the person page: Owner, the custom role's name, or the built-in role's name."""
    if account.is_owner:
        return "Owner"
    if account.role == "custom":
        found = db.get(CustomRole, account.custom_role_id) if account.custom_role_id else None
        return found.name if found else "Custom role"
    return constants.ROLE_LABELS.get(account.role, account.role)


def _sign_in_facts(db: Session, person: User) -> dict | None:
    """2.51.0 (docs/PEOPLE-AREAS-SPEC.md, design call 6): the person's sign-in for Admins; None when they have none."""
    account = person.account
    if account is None:
        return None
    return {
        "role": _role_label(db, account),
        "last_sign_in": account.last_sign_in_at,
        "microsoft": bool(account.entra_tenant_id and account.entra_object_id),
        "edit_href": f"/admin/users/{person.id}/edit",
    }


def _person_assets(db: Session, scope: SearchScope, person: User, limit: int = 25) -> tuple[list[Asset], int]:
    """The assets this person owns (the people page's Assets owned link) or is assigned to, as far as the reader's
    scope allows: the first ``limit`` by tag and the total."""
    query = scope.restrict("asset", db.query(Asset)).filter(asset_fields.person_clause("is", [person.id]))
    return query.order_by(Asset.asset_tag, Asset.id).limit(limit).all(), query.count()


@router.get("/people/{person_id}")
def person_page(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    person = _get_person_or_404(db, person_id, user)
    from app.platform import extensions
    from app.platform.services import access
    from app.platform.services import entitlements as entitlement_service

    # A tag-limited Admin is refused the admin routes (2.44.0), so the sign-in card and the link form are not shown.
    is_admin = user.role == "admin" and access.current(db) is None
    can_edit = user.role in ("editor", "admin")  # the directory details below stay with the built-in roles
    can_change = permissions.can(db, user, "people", "edit")  # #403: a custom role with edit on people too
    panel_ctx: dict[str, Any] = {
        "show_directory": False,
        "directory_account": None,
        "directory_roles": [],
        "directory_accounts": [],
        "link_choices": [],
        "access_href": None,
    }
    panel_ctx.update(
        extensions.load().record_context(
            "person",
            entitlements=entitlement_service.current(request),
            db=db,
            person=person,
            user=user,
            is_admin=is_admin,
            can_edit=can_edit,
        )
    )
    scope = scope_for(user)
    person_assets, person_assets_total = _person_assets(db, scope, person) if scope.allows("asset") else ([], 0)
    mini_graph_fn = extensions.load().capability("explorer.build_mini_graph")
    mini_graph = (
        mini_graph_fn(db, scope, "person", person.id, company_id=user.company_id, hide_admin_roles=not can_edit)
        if callable(mini_graph_fn)
        else None
    )
    return render(request, "person_detail.html", nav="people", person=person_facts(db, person, scope),
                  person_assets=person_assets, person_assets_total=person_assets_total,
                  mini_graph=mini_graph,
                  **discussion.thread_context(db, request, user, "person", person.id),
                  edit_href=f"/people/{person.id}/edit?return_to=record" if can_change and not is_erased(person) else None,
                  is_admin=is_admin,
                  can_erase=is_admin and person.id != user.id and person.role != "admin" and not is_erased(person),
                  sign_in=_sign_in_facts(db, person) if is_admin else None,
                  **panel_ctx)


def _can_change_email(db: Session, user: User, person: User) -> bool:
    """#357: only an unlimited admin changes an email, and only an Owner changes an Owner's."""
    from app.platform.services import access
    return user.role == "admin" and access.current(db) is None and (user.is_owner or not person.is_owner)


def _person_form_page_context(person: User, user: User, db: Session | None = None) -> dict:
    return {
        "values": _person_to_form(person),
        "errors": [],
        "is_admin": user.role == "admin" if db is None else _can_change_email(db, user, person),
        "is_new": False,
        "email_display": person.email,
        "role_display": person.role,
        "is_active_display": person.is_active,
        "has_password": person.password_hash is not None,
    }


def _edit_links(request: Request, user: User, kind: str, ident: int) -> dict[str, str]:
    """Accept only the record marker. Rebuild both URLs from the current record and grants."""
    listing = "/people" if kind == "person" else "/suppliers"
    action = f"{listing}/{ident}/edit"
    if request.query_params.getlist("return_to") == ["record"]:
        record = scope_for(user).record_href(kind, ident)
        if record:
            return {"form_action": action + "?return_to=record", "back_url": record}
    return {"form_action": action, "back_url": listing}


@router.get("/people/{person_id}/edit")
def edit_person_page(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    person = _get_person_or_404(db, person_id, user)
    if is_erased(person):
        raise HTTPException(status_code=403, detail="This person has been erased and cannot be edited.")
    return render(
        request,
        "person_form.html",
        nav="people",
        title=f"Edit {person.display_name}",
        **_edit_links(request, user, "person", person.id),
        submit_label="Save changes",
        **_person_form_page_context(person, user, db),
    )


@router.post("/people/{person_id}/edit")
def update_person(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    person = _get_person_or_404(db, person_id, user)
    if is_erased(person):
        raise HTTPException(status_code=403, detail="This person has been erased and cannot be edited.")
    old = _person_snapshot(person)

    display_name = str(form.get("display_name") or "").strip()
    department = str(form.get("department") or "").strip()
    errors: list[str] = []
    if not display_name:
        errors.append(FieldError("Name is required.", "display_name"))
    elif len(display_name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "display_name"))
    if len(department) > 200:
        errors.append(FieldError("Department must be at most 200 characters.", "department"))
    errors.extend(discussion.notes_errors(form))  # X1: Description and Notes, at most 5,000 characters each

    email = person.email
    posted = str(form.get("email") or "").strip().lower()
    if user.role == "admin" and posted and posted != person.email.lower():
        from app.platform.routes.admin import _guard_owner
        _guard_owner(user, person)  # #357: a crafted post cannot change an Owner's email either
    # Only an unlimited admin may change the email; editors never touch it (#357: and only an Owner changes an
    # Owner's email, so no one else can take over an Owner's sign-in address).
    if _can_change_email(db, user, person):
        new_email = str(form.get("email") or "").strip().lower()
        if not new_email:
            errors.append(FieldError("Email is required.", "email"))
        elif not _EMAIL_RE.match(new_email):
            errors.append(FieldError("Email must look like a valid email address.", "email"))
        elif len(new_email) > 254:
            errors.append(FieldError("Email must be at most 254 characters.", "email"))
        elif new_email != person.email:
            taken = db.query(User).filter(User.email == new_email, User.id != person.id).first()
            if taken is not None:
                errors.append(FieldError("A person with that email already exists.", "email"))
            else:
                email = new_email

    if errors:
        values = _person_to_form(person)
        values.update({key: str(value) for key, value in form.items()})
        ctx = _person_form_page_context(person, user, db)  # passes values/errors once, so validation re-render works
        ctx["values"] = values
        ctx["errors"] = errors
        return render(
            request,
            "person_form.html",
            nav="people",
            title=f"Edit {person.display_name}",
            **_edit_links(request, user, "person", person.id),
            submit_label="Save changes",
            **ctx,
        )

    person.display_name = display_name
    person.department = department or None
    db.info["audit_actor"] = user.email  # named on the line for any sign-in links the new address cancels
    person.email = email
    discussion.save_notes(db, user.email, "person", person, form)  # X1: its own audit line names the fields
    changes = audit.diff(old, _person_snapshot(person))
    if changes:  # a re-post of unchanged values must not pollute the audit trail (as update_request)
        audit.record(
            db,
            user.email,
            "update",
            "person",
            person.id,
            f"Updated person {person.display_name} ({person.email})",
            changes=changes,
        )
    db.commit()
    flash = f"Person {person.display_name} updated."
    cancelled = db.info.pop("cancelled_links", None)
    if cancelled:
        flash += " The email address changed, so links sent to the old address no longer work."
        if cancelled["invitations"]:
            flash += " Send a new invitation."
        if cancelled["resets"]:
            flash += " They can ask for a new password reset link from the sign-in page."
    request.session["flash"] = flash
    return RedirectResponse(_edit_links(request, user, "person", person.id)["back_url"], status_code=303)


def _hand_over_work(db: Session, person: User, admin: User) -> str:
    """Give the reports and the dashboard of a person who is being deleted to the admin deleting them, so shared
    reports (and dashboard tiles that point at them) keep working (#344). One audit record names each hand-over.
    Reports have no name clash to settle (their names are not unique). A dashboard is one per person, so when the
    admin already has their own, theirs stays and the leaver's is deleted with the person: the audit says so.
    Returns a sentence for the delete's own audit line ("" when there was nothing to hand over)."""
    who = f"{person.display_name} ({person.email})"
    notes: list[str] = []
    reports = db.query(Report).filter(Report.owner_id == person.id).order_by(Report.id).all()
    for report in reports:
        report.owner_id = admin.id
        audit.record(db, admin.email, "update", "report", report.id,
                     (f"Report {report.name} handed over from {who} to {admin.email} when {who} was deleted"
                      + ("" if report.shared else " (not shared)"))[:500],
                     changes={"owner": {"old": person.email, "new": admin.email}})
    if reports:
        notes.append(f"{len(reports)} report{'s' if len(reports) != 1 else ''} handed to {admin.email}: "
                     + ", ".join(r.name for r in reports[:10]) + (", ..." if len(reports) > 10 else ""))
    dashboard = db.query(Dashboard).filter(Dashboard.owner_id == person.id).one_or_none()
    if dashboard is not None:
        if db.query(Dashboard.id).filter(Dashboard.owner_id == admin.id).first() is None:
            dashboard.owner_id = admin.id
            audit.record(db, admin.email, "update", "dashboard", dashboard.id,
                         f"Dashboard of {who} handed over to {admin.email} when {who} was deleted"[:500],
                         changes={"owner": {"old": person.email, "new": admin.email}})
            notes.append(f"their dashboard handed to {admin.email}")
        else:
            audit.record(db, admin.email, "delete", "dashboard", dashboard.id,
                         f"Dashboard of {who} deleted with them: {admin.email} already has a dashboard"[:500])
            notes.append(f"their dashboard deleted ({admin.email} already has one)")
    db.flush()  # the rows move before the person is deleted, so the cascade finds nothing of theirs
    return "; " + "; ".join(notes) if notes else ""


@router.post("/people/{person_id}/delete")
def delete_person(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    person = _get_person_or_404(db, person_id, user)
    if person.id == user.id:
        return render(
            request,
            "people_list.html",
            nav="people",
            **_people_context(db, None, "1", scope_for(user), error="You cannot delete your own account."),
        )
    if person.role == "admin":
        return render(
            request,
            "people_list.html",
            nav="people",
            **_people_context(
                db, None, "1", scope_for(user), error="Admin accounts cannot be deleted here. Change the role in user management first."
            ),
        )
    referenced = (
        db.query(Asset.id)
        .filter(
            or_(
                Asset.owner_id == person.id,
                Asset.custodian_id == person.id,
                Asset.assigned_user_id == person.id,
            )
        )
        .first()
        is not None
        or db.query(Contract.id).filter(Contract.owner_id == person.id).first() is not None
        or db.query(SoftwareRequest.id).filter(SoftwareRequest.owner_id == person.id).first() is not None
        or db.query(ApiToken.id)
        .filter(ApiToken.created_by == person.id, ApiToken.is_active.is_(True))
        .first()
        is not None
        or custom_fields.person_is_referenced(db, person.id)  # a person-type custom field (1.5.0)
    )
    if referenced:
        return render(
            request,
            "people_list.html",
            nav="people",
            **_people_context(
                db,
                None,
                "1",
                scope_for(user),
                error="This person is still referenced by assets, contracts, requests or API tokens and cannot be deleted.",
            ),
        )
    handed = _hand_over_work(db, person, user)  # #344: their reports and dashboards go to the admin, not away
    audit.record(
        db,
        user.email,
        "delete",
        "person",
        person.id,
        (f"Deleted person {person.display_name} ({person.email})" + handed)[:500],
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff({**_person_snapshot(person), "company_id": person.company_id}, {}),
    )
    db.delete(person)
    db.commit()
    request.session["flash"] = f"Person {person.display_name} deleted."
    return RedirectResponse("/people", status_code=303)

# ---------------------------------------------------------------------------
# Erase a person, and the subject-access export (#498; docs/HOUSEKEEPING-SPEC.md)
# ---------------------------------------------------------------------------

def _erase_page(request: Request, person: User, errors: list | None = None) -> Response:
    return render(request, "person_erase.html", nav="people", person=person, errors=errors or [])


@router.get("/people/{person_id}/erase")
def erase_person_page(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    """The confirmation step: names the person and says what will happen. Admins only, like the action."""
    from app.register.services import person_erasure

    person = _get_person_or_404(db, person_id, user)
    try:
        person_erasure.check(person, user)
    except person_erasure.ErasureRefused as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(f"/people/{person.id}", status_code=303)
    return _erase_page(request, person)


@router.post("/people/{person_id}/erase")
def erase_person(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    """Pseudonymise the person across the register in one transaction (Admins only; the person's name must be typed)."""
    from app.register.services import person_erasure

    person = _get_person_or_404(db, person_id, user)
    try:
        person_erasure.check(person, user)
    except person_erasure.ErasureRefused as exc:
        request.session["flash"] = str(exc)
        return RedirectResponse(f"/people/{person.id}", status_code=303)
    typed = str(form.get("confirm_name") or "").strip().casefold()
    if not typed or typed != person.display_name.strip().casefold():
        return _erase_page(request, person, [FieldError("Type the person's name exactly as shown to confirm.", "confirm_name")])
    _hand_over_work(db, person, user)  # #344: their reports and dashboard go to the admin, as a delete does
    result = person_erasure.erase(db, person, user)
    db.commit()
    note = ""
    if result.left_in_settings:
        note = " Their address is still in: " + ", ".join(result.left_in_settings[:5]) + ". Settings are never edited here."
    request.session["flash"] = f"Person erased. They are now {person.display_name}.{note}"
    return RedirectResponse(f"/people/{person.id}", status_code=303)


@router.post("/people/{person_id}/export")
def export_person(
    request: Request,
    person_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    """Everything the register holds about one person, as one workbook (Admins only; the export is itself audited)."""
    from app.models.common import today_utc
    from app.register.services import person_export

    person = _get_person_or_404(db, person_id, user)
    audit.record(db, user.email, "export", "person", person.id,
                 f"Subject access export of {person.display_name} ({person.email})")
    body = person_export.build(db, person, today_utc())
    db.commit()
    return Response(content=body, media_type=person_export.MEDIA_TYPE, headers={
        "Content-Disposition": f'attachment; filename="person-{person.id}-{today_utc().isoformat()}.xlsx"',
        "Cache-Control": "no-store"})



# ---------------------------------------------------------------------------
# Suppliers
# ---------------------------------------------------------------------------

def _supplier_snapshot(supplier: Supplier) -> dict:
    return suppliers_service.supplier_snapshot(supplier)


def _supplier_to_form(supplier: Supplier) -> dict[str, str]:
    return suppliers_service.supplier_to_form(supplier)


def _get_supplier_or_404(db: Session, supplier_id: int) -> Supplier:
    supplier = db.get(Supplier, supplier_id)
    if supplier is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Supplier not found")
    return supplier


def _supplier_context(db: Session, user: User, params, q=None, page="1", error=None) -> dict:
    from app.register.services import supplier_list

    return supplier_list.context(db, user, params, q, page, error)


def _validate_supplier_form(form: dict, db: Session, existing: Supplier | None) -> tuple[dict, list[str]]:
    """Parsed supplier field values plus errors (see app/register/services/suppliers.py)."""
    return suppliers_service.validate_supplier_form(form, db, existing)


@router.get("/suppliers")
def suppliers_list(
    request: Request,
    q: str | None = None,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    return render(request, "suppliers_list.html", nav="suppliers",
                  **_supplier_context(db, user, request.query_params, q, page))


@router.get("/suppliers.csv")
def suppliers_csv(
    request: Request,
    q: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    from app.register.services import supplier_list

    return supplier_list.export_csv(db, user, request.query_params, q)


@router.get("/suppliers/new")
def new_supplier_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    return render(
        request,
        "supplier_form.html",
        nav="suppliers",
        title="New supplier",
        form_action="/suppliers/new",
        back_url="/suppliers",
        submit_label="Create supplier",
        values={},
        errors=[],
    )


@router.post("/suppliers/new")
def create_supplier(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    values, errors = _validate_supplier_form(form, db, None)
    if errors:
        return render(
            request,
            "supplier_form.html",
            nav="suppliers",
            title="New supplier",
            form_action="/suppliers/new",
            back_url="/suppliers",
            submit_label="Create supplier",
            values=form,
            errors=errors,
        )
    supplier = Supplier(**values)
    db.add(supplier)
    try:
        db.flush()
    except IntegrityError:  # the same name created twice at once (a double click): the first stands
        db.rollback()
        request.session["flash"] = f"A supplier called {values.get('name', '')} already exists."
        return RedirectResponse("/suppliers", status_code=http_status.HTTP_303_SEE_OTHER)
    audit.record(
        db,
        user.email,
        "create",
        "supplier",
        supplier.id,
        f"Created supplier {supplier.name}",
        changes=audit.diff({}, _supplier_snapshot(supplier)),
    )
    db.commit()
    request.session["flash"] = f"Supplier {supplier.name} created."
    return RedirectResponse("/suppliers", status_code=303)


# 2.40.0 (design call 2; 3 Dec 2026): a read-only page per supplier, Viewer level. Viewers get the Suppliers
# list's columns; Editors and Admins also get the contact and review details from the edit form. The route builds
# both lists, so the template only ever has the facts the person may see.
def supplier_facts(db: Session, supplier: Supplier, role: str, detailed: bool | None = None, *,
                   inventory=None) -> dict:
    from app.templating import fmt_date

    assets = (db.query(func.count(Asset.id)).filter(Asset.supplier_id == supplier.id,
                                                   supplier_directory.asset_filter(inventory)).scalar() or 0
              if inventory is not None else 0)
    rating = constants.RATING_LABELS.get(supplier.criticality) if supplier.criticality else None
    summary = [
        ("Country", supplier.country or "Not set"),
        ("Criticality", f"{supplier.criticality}: {rating}" if rating else "Not rated"),
        ("Last review outcome", constants.SUPPLIER_REVIEW_OUTCOMES.get(supplier.review_outcome or "", "Not reviewed")),
        ("Next review", fmt_date(supplier.next_review_date) if supplier.next_review_date else "Not set"),
        ("Assets", str(assets)),
    ]
    details: list[tuple[str, str]] = []
    if role in ("editor", "admin") if detailed is None else detailed:
        certifications = ", ".join(str(c) for c in (supplier.certifications or [])) or "None recorded"
        details = [
            ("Website", supplier.website or "Not set"),
            ("Privacy notice", supplier.privacy_url or "Not set"),
            ("Trust centre", supplier.trust_url or "Not set"),
            ("Company number", supplier.company_number or "Not set"),
            ("Contact name", supplier.contact_name or "Not set"),
            ("Contact email", supplier.contact_email or "Not set"),
            ("Processes personal data", "Yes" if supplier.processes_personal_data else "No"),
            ("Data processing agreement", "In place" if supplier.dpa_in_place else "Not in place"),
            ("Certifications", certifications),
            ("Last review date", fmt_date(supplier.last_review_date) if supplier.last_review_date else "Not set"),
            ("GRC reference", supplier.grc_reference or "Not set"),
            ("Notes", supplier.notes or "None"),
        ]
    return {"id": supplier.id, "name": supplier.name, "summary": summary, "details": details}


@router.get("/suppliers/publishers/{profile_key}")
def publisher_page(request: Request, profile_key: str, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("viewer"))) -> Response:
    if not profile_key.startswith("p-"):
        raise HTTPException(404, "Publisher not found.")
    view = supplier_directory.detail(db, user, request.query_params, profile_key)
    return render(request, "supplier_detail.html", nav="suppliers", supplier=None, edit_href=None, **view)


@router.post("/suppliers/publishers/link")
def link_publisher(request: Request, db: Session = Depends(get_db),
                   user: User = Depends(user_dep("editor", unlimited=True)),
                   _csrf: object = Depends(require_csrf), form: dict[str, str] = Depends(form_fields)) -> Response:
    location = supplier_directory.change_link(db, user, form)
    request.session["flash"] = "Publisher links updated for this company."
    return RedirectResponse(location, status_code=303)


@router.get("/suppliers/{supplier_id}")
def supplier_page(
    request: Request,
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    supplier = _get_supplier_or_404(db, supplier_id)
    can_edit = permissions.can(db, user, "suppliers", "edit")  # #403: a custom role with edit on suppliers too
    view = supplier_directory.detail(db, user, request.query_params, f"s-{supplier.id}")
    return render(request, "supplier_detail.html", nav="suppliers",
                  supplier=supplier_facts(db, supplier, user.role or "", can_edit, inventory=view["scope"]),
                  edit_href=f"/suppliers/{supplier.id}/edit?return_to=record" if can_edit else None, **view)


@router.get("/suppliers/{supplier_id}/edit")
def edit_supplier_page(
    request: Request,
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    supplier = _get_supplier_or_404(db, supplier_id)
    return render(
        request,
        "supplier_form.html",
        nav="suppliers",
        title=f"Edit {supplier.name}",
        **_edit_links(request, user, "supplier", supplier.id),
        submit_label="Save changes",
        values=_supplier_to_form(supplier),
        errors=[],
    )


@router.post("/suppliers/{supplier_id}/edit")
def update_supplier(
    request: Request,
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    supplier = _get_supplier_or_404(db, supplier_id)
    old = _supplier_snapshot(supplier)
    values, errors = _validate_supplier_form(form, db, supplier)
    if errors:
        return render(
            request,
            "supplier_form.html",
            nav="suppliers",
            title=f"Edit {supplier.name}",
            **_edit_links(request, user, "supplier", supplier.id),
            submit_label="Save changes",
            values=form,
            errors=errors,
        )
    for key, value in values.items():
        setattr(supplier, key, value)
    changes = audit.diff(old, _supplier_snapshot(supplier))
    if changes:  # a re-post of unchanged values must not pollute the audit trail (as update_request)
        audit.record(db, user.email, "update", "supplier", supplier.id, f"Updated supplier {supplier.name}", changes=changes)
    db.commit()
    request.session["flash"] = f"Supplier {supplier.name} updated."
    return RedirectResponse(_edit_links(request, user, "supplier", supplier.id)["back_url"], status_code=303)


@router.post("/suppliers/{supplier_id}/delete")
def delete_supplier(
    request: Request,
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    supplier = _get_supplier_or_404(db, supplier_id)
    referenced = (
        db.query(Asset.id).filter(Asset.supplier_id == supplier.id).first() is not None
        or db.query(Contract.id).filter(Contract.supplier_id == supplier.id).first() is not None
        or db.query(SoftwareRequest.id).filter(SoftwareRequest.supplier_id == supplier.id).first() is not None
        or supplier_policy.has_links(db, supplier.id)
    )
    if referenced:
        return render(
            request,
            "suppliers_list.html",
            nav="suppliers",
            **_supplier_context(
                db, user, {},
                error="This supplier is still referenced by assets, contracts, requests or links and cannot be deleted.",
            ),
        )
    audit.record(
        db,
        user.email,
        "delete",
        "supplier",
        supplier.id,
        f"Deleted supplier {supplier.name}",
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff(_supplier_snapshot(supplier), {}),
    )
    db.delete(supplier)
    db.commit()
    request.session["flash"] = f"Supplier {supplier.name} deleted."
    return RedirectResponse("/suppliers", status_code=303)


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

def _location_snapshot(location: Location) -> dict:
    return {"name": location.name, "kind": location.kind, "address": location.address,
            "is_stockroom": bool(location.is_stockroom)}


def _location_to_form(location: Location) -> dict[str, str]:
    return {"name": location.name or "", "kind": location.kind or "", "address": location.address or "",
            "is_stockroom": "1" if location.is_stockroom else ""}


def _get_location_or_404(db: Session, location_id: int) -> Location:
    location = db.get(Location, location_id)
    if location is None:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Location not found")
    return location


# X4: a location's "Print labels" link carries the ids of its assets (there is no location filter in the asset filters);
# above this many the link would be too long to send, so the row says so instead.
def _location_actions(db: Session, user: User | None, locations: list[Location]) -> dict:
    """What each location row offers (X4): Print labels (the designer by location) for anyone who may view assets,
    and Start a stock-take here for those who may run one."""
    out: dict = {"stock_take": False, "labels": {}, "labels_over": set()}
    if user is None:
        return out
    out["stock_take"] = stocktake.can_run(db, user)
    if locations and permissions.can(db, user, "assets", "view"):
        # The scope keeps to the reader's company (#1008): a place holding only another's offers no labels.
        rows = (scope_for(user).restrict("asset", db.query(Asset.location_id))
                .filter(Asset.location_id.in_([loc.id for loc in locations])).distinct().all())
        out["labels"] = {lid: f"/labels?location={lid}" for (lid,) in rows}
    return out


def _location_context(db: Session, q: str | None, page: str, error: str | None = None,
                      user: User | None = None, params=None) -> dict:
    scope = scope_for(user)
    query = register_lists.apply(db, scope, "locations", params or {}, db.query(Location))
    needle = q.strip() if q and q.strip() else None
    if needle:
        pattern = like_pattern(needle)
        query = query.filter(or_(Location.name.ilike(pattern, escape="\\"), Location.address.ilike(pattern, escape="\\")))
    items, total, page_number, pages = _paginate(query.order_by(Location.name.asc(), Location.id.asc()), page)

    def pager_url(target: int) -> str:
        merged = {key: value for key, value in {"q": q or ""}.items() if value}
        merged["page"] = str(target)
        return "/locations?" + urlencode(list(merged.items()) + (register_lists.extra(params) if params else []))

    counts = (
        db.query(Asset.location_id, func.count(Asset.id))
        .filter(Asset.location_id.in_([item.id for item in items]), scope.asset_clause())
        .group_by(Asset.location_id)
        .all()
    )
    return {
        "locations": items,
        "total": total,
        "page": page_number,
        "pages": pages,
        "prev_url": pager_url(page_number - 1) if page_number > 1 else None,
        "next_url": pager_url(page_number + 1) if page_number < pages else None,
        "asset_counts": {location_id: count for location_id, count in counts},
        "location_actions": _location_actions(db, user, items),  # X4: Print labels and Start a stock-take per row
        "q": q or "",
        "error": error,
    }


def _validate_location_form(form: dict, db: Session, existing: Location | None) -> tuple[dict, list[str]]:
    """Parsed location field values plus errors; name must be unique except ``existing``.

    Name uniqueness is case-insensitive (compared with `lower`), so "London" and "london" collide on both create and rename.
    """
    errors: list[str] = []
    name = str(form.get("name") or "").strip()
    if not name:
        errors.append(FieldError("Name is required.", "name"))
    elif len(name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "name"))
    else:
        query = db.query(Location).filter(func.lower(Location.name) == name.lower())
        if existing is not None:
            query = query.filter(Location.id != existing.id)
        if query.first() is not None:
            errors.append(FieldError("A location with that name already exists.", "name"))

    kind = str(form.get("kind") or "").strip() or None
    address = str(form.get("address") or "").strip() or None
    if kind is not None and len(kind) > 80:
        errors.append(FieldError("Kind must be at most 80 characters.", "kind"))
    if address is not None and len(address) > 1000:  # the column is Text, so this is an app limit
        errors.append(FieldError("Address must be at most 1000 characters.", "address"))

    values = {
        "name": name,
        "kind": kind,
        "address": address,
    }
    # 3.13.0 (#203): the Stockroom tick box exists only while the module is on, so a form posted without it (module
    # off) never clears the flag.
    if modules.enabled(db, "stockrooms"):
        values["is_stockroom"] = str(form.get("is_stockroom") or "").lower() in ("1", "on", "true", "yes")
    return values, errors


@router.get("/locations")
def locations_list(
    request: Request,
    q: str | None = None,
    page: str = "1",
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("viewer")),
) -> Response:
    redirect = register_lists.redirect(db, user, "locations", request)
    if redirect:
        return redirect
    context = _location_context(db, q, page, user=user, params=request.query_params)
    controls = register_lists.controls(db, user, "locations", "/locations", request.query_params, context["total"])
    return render(request, "locations_list.html", nav="locations", controls=controls, **context)


@router.get("/locations/new")
def new_location_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    return render(
        request,
        "location_form.html",
        nav="locations",
        title="New location",
        form_action="/locations/new",
        back_url="/locations",
        submit_label="Create location",
        values={},
        errors=[],
    )


@router.post("/locations/new")
def create_location(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    values, errors = _validate_location_form(form, db, None)
    if errors:
        return render(
            request,
            "location_form.html",
            nav="locations",
            title="New location",
            form_action="/locations/new",
            back_url="/locations",
            submit_label="Create location",
            values=form,
            errors=errors,
        )
    location = Location(**values)
    db.add(location)
    try:
        db.flush()
    except IntegrityError:  # the same name created twice at once (a double click): the first stands
        db.rollback()
        request.session["flash"] = f"A location called {values.get('name', '')} already exists."
        return RedirectResponse("/locations", status_code=http_status.HTTP_303_SEE_OTHER)
    audit.record(
        db,
        user.email,
        "create",
        "location",
        location.id,
        f"Created location {location.name}",
        changes=audit.diff({}, _location_snapshot(location)),
    )
    db.commit()
    request.session["flash"] = f"Location {location.name} created."
    return RedirectResponse("/locations", status_code=303)


@router.get("/locations/{location_id}/edit")
def edit_location_page(
    request: Request,
    location_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
) -> Response:
    location = _get_location_or_404(db, location_id)
    return render(
        request,
        "location_form.html",
        nav="locations",
        title=f"Edit {location.name}",
        form_action=f"/locations/{location.id}/edit",
        back_url="/locations",
        submit_label="Save changes",
        values=_location_to_form(location),
        errors=[],
        stock_summary=_stock_summary(db, location),
    )


def _stock_summary(db: Session, location: Location) -> dict | None:
    """In stock here and how many lines are below minimum, for a stockroom's edit form (#203)."""
    if not location.is_stockroom or not modules.enabled(db, "stockrooms"):
        return None
    from app.register.services import stockrooms

    rooms = stockrooms.overview(db, [location.id])
    return {"id": location.id, "in_stock": rooms[0].in_stock, "below": len(rooms[0].below)} if rooms else None


@router.post("/locations/{location_id}/edit")
def update_location(
    request: Request,
    location_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("editor")),
    _csrf: object = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    location = _get_location_or_404(db, location_id)
    old = _location_snapshot(location)
    values, errors = _validate_location_form(form, db, location)
    if errors:
        return render(
            request,
            "location_form.html",
            nav="locations",
            title=f"Edit {location.name}",
            form_action=f"/locations/{location.id}/edit",
            back_url="/locations",
            submit_label="Save changes",
            values=form,
            errors=errors,
        )
    for key, value in values.items():
        setattr(location, key, value)
    changes = audit.diff(old, _location_snapshot(location))
    if changes:  # a re-post of unchanged values must not pollute the audit trail (as update_request)
        audit.record(db, user.email, "update", "location", location.id, f"Updated location {location.name}", changes=changes)
    db.commit()
    request.session["flash"] = f"Location {location.name} updated."
    return RedirectResponse("/locations", status_code=303)


@router.post("/locations/{location_id}/delete")
def delete_location(
    request: Request,
    location_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    _csrf: object = Depends(require_csrf),
) -> Response:
    location = _get_location_or_404(db, location_id)
    referenced = db.query(Asset.id).filter(Asset.location_id == location.id).first() is not None
    if referenced:
        return render(
            request,
            "locations_list.html",
            nav="locations",
            **_location_context(
                db, None, "1", error="This location is still referenced by assets and cannot be deleted.", user=user
            ),
        )
    if db.query(StockTake.id).filter(StockTake.location_id == location.id).first() is not None:
        # #495: a stock-take is evidence of where it was held, and is never deleted, so its location stays.
        return render(
            request,
            "locations_list.html",
            nav="locations",
            **_location_context(
                db, None, "1", error="This location is used by a stock-take, which is kept as evidence, "
                "so it cannot be deleted.", user=user
            ),
        )
    audit.record(
        db,
        user.email,
        "delete",
        "location",
        location.id,
        f"Deleted location {location.name}",
        # Snapshot -> {}: the change of a delete is the row's values going to None.
        changes=audit.diff(_location_snapshot(location), {}),
    )
    db.delete(location)
    db.commit()
    request.session["flash"] = f"Location {location.name} deleted."
    return RedirectResponse("/locations", status_code=303)
