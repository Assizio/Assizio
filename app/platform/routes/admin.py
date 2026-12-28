"""Admin routes: user management and API token management (admin role only)."""
from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import Response

from app import constants, security
from app.ids import parse_id
from app.platform.services.form_errors import FieldError
from app.models import ApiToken, CustomRole, SignInAccount, User, utcnow
from app.models import (
    DEFAULT_LIFETIME_DAYS, LIFETIME_CHOICES, MAX_LIFETIME_DAYS, SCOPE_HELP, SCOPES, ServiceAccount,
)
from app.deps import form_fields, get_db, user_dep
from app.security import require_csrf
from app.platform.services import api_tokens, audit, companies, custom_roles, entitlements, ownership, site, sso, token_lists
from app.templating import render

router = APIRouter()

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _user_snapshot(user: User) -> dict[str, Any]:
    """The user fields that are safe to audit. Never includes passwords or hashes."""
    return {
        "email": user.email,
        "display_name": user.display_name,
        "role": user.role,
        "department": user.department,
        "is_active": user.is_active,
        "is_break_glass": bool(user.is_break_glass),
    }


def _get_user_or_404(db: Session, user_id: int | None, actor: User) -> User:
    """The account, or 404 when there is none or it is another company's and ``actor`` is not an Owner (#851)."""
    target = db.get(User, user_id) if user_id is not None else None
    # a person without register access has nothing to edit here (#378)
    if target is None or target.account is None or not companies.person_in_reach(db, actor, target):
        raise HTTPException(status_code=404, detail="User not found")
    return target


from app.platform.services.lock_ids import ADMIN_CHANGE_LOCK_ID  # noqa: E402,F401  (registry, #411; serialises changes that could remove the last admin)


def _would_remove_last_admin(db: Session, user: User, new_role: str, new_active: bool) -> bool:
    """True if applying (new_role, new_active) to `user` would leave zero active admins.

    Takes a transaction lock first, so two admins demoting or deactivating each other at the same moment
    are counted one after the other and the second is refused. Everything read before the lock is then forgotten:
    ``user`` may have become the Owner while this waited (#1005), so the caller asks ``_guard_owner`` again.
    """
    db.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ADMIN_CHANGE_LOCK_ID})
    db.expire_all()
    if user.role != "admin" or not user.is_active:
        return False
    if new_role == "admin" and new_active:
        return False
    others = (
        db.query(User)
        .join(SignInAccount, SignInAccount.person_id == User.id)
        .filter(SignInAccount.role == "admin", User.is_active.is_(True), User.id != user.id)
        .count()
    )
    return others == 0


def _would_remove_last_owner(db: Session, user: User, new_role: str, new_active: bool) -> bool:
    """True if applying (new_role, new_active) to ``user`` would leave zero active Owners (#1005).
    Caller must already hold ADMIN_CHANGE_LOCK_ID (via ``_would_remove_last_admin``)."""
    if not ownership.is_owner(user):
        return False
    if new_role == "admin" and new_active:
        return False
    others = (
        db.query(User)
        .join(SignInAccount, SignInAccount.person_id == User.id)
        .filter(SignInAccount.role == "admin", SignInAccount.is_owner.is_(True),
                User.is_active.is_(True), User.id != user.id)
        .count()
    )
    return others == 0


def _validate_password_pair(form: dict[str, Any], password_field: str, confirm_field: str, min_length: int) -> list[str]:
    password = form.get(password_field) or ""
    confirm = form.get(confirm_field) or ""
    if not password:
        return ["Password is required."]
    if password != confirm:
        return ["The password and its confirmation must match."]
    return security.password_problems(password, min_length)


def _split_role(value: str) -> tuple[str, int | None]:
    """2.47.0: a role choice from the person form. ``custom:<id>`` is ("custom", id); anything else is returned as
    it is (a built-in role name, or a value the checks refuse), with no custom role id."""
    if value.startswith("custom:"):
        digits = value[len("custom:"):]
        return "custom", int(digits) if digits.isdigit() else None
    return value, None


def _edit_values(target: User) -> dict[str, Any]:
    """The edit form's values for a user that is stored as it is."""
    return {
        "display_name": target.display_name or "",
        "department": target.department or "",
        "role": f"custom:{target.custom_role_id}" if target.role == "custom" else target.role,
        "is_active": target.is_active,
        "is_break_glass": bool(target.is_break_glass),
    }


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


def _users_list_response(request: Request, db: Session, error: str | None = None, tab: str = "users") -> Response:
    """Render the People and sign-in list, with an error line when a refusal needs one.

    tab "users" lists Register users (every account whose role is not Staff); tab "end_users" lists End users (the
    Staff accounts). A person with no account (``sign_in=False``) is in neither list (docs/PEOPLE-AREAS-SPEC.md
    design call 9). The role filter runs in SQL, joined to the account."""
    from app.platform.services import admin_lists

    query = db.query(User).join(SignInAccount, SignInAccount.person_id == User.id)
    if tab == "end_users":
        query = query.filter(SignInAccount.role == "staff")
    else:
        query = query.filter(SignInAccount.role != "staff")
    users, listing = admin_lists.accounts(db, request.state.user, request.query_params, tab == "end_users", query)
    # 2.47.0: a custom-role person's badge shows the role's name.
    role_ids = {u.custom_role_id for u in users if u.custom_role_id}
    custom_names = dict(db.query(CustomRole.id, CustomRole.name).filter(CustomRole.id.in_(role_ids)).all())
    return render(request, "admin_users.html", nav=tab, tab=tab, users=users, now=utcnow(), error=error,
                  limited_ids=limited_user_ids(db, [u.id for u in users]), custom_names=custom_names, **listing)


@router.get("/admin/users")
def users_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    return _users_list_response(request, db)


@router.get("/admin/users/end-users")
def end_users_list(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    return _users_list_response(request, db, tab="end_users")


def limited_user_ids(db: Session, user_ids: list[int]) -> set[int]:
    """2.44.0: the people whose access is limited by tag, directly or through a team (for the users list)."""
    from app.models import AccessLimit, TeamMember

    if not user_ids:
        return set()
    direct = db.query(AccessLimit.user_id).filter(AccessLimit.user_id.in_(user_ids))
    via = db.query(TeamMember.user_id).join(AccessLimit, AccessLimit.team_id == TeamMember.team_id).filter(
        TeamMember.user_id.in_(user_ids))
    return {row[0] for row in direct.union(via)}


MFA_MAX_FAILURES = 100  # services/local_mfa.MAX_FAILURES (checked by tests/test_local_mfa_foundation.py)


def _user_form_context(
    request: Request,
    *,
    is_new: bool,
    target: User | None,
    form_action: str,
    title: str,
    values: dict[str, Any],
    errors: list[str],
) -> dict[str, Any]:
    return {
        "nav": "users",
        "title": title,
        "form_action": form_action,
        "back_url": "/admin/users",
        "submit_label": "Create user" if is_new else "Save changes",
        "values": values,
        "errors": errors,
        "is_new": is_new,
        "user_id": None if target is None else target.id,
        "email_display": "" if target is None else target.email,
        "entra_connected": target is not None and target.entra_object_id is not None,
        # 2.18.0: the authenticator app state on the edit page, and whether Remove is offered (never for yourself).
        "mfa_has_app": target is not None and target.mfa_enabled_at is not None,
        "mfa_enabled_at": None if target is None else target.mfa_enabled_at,
        "mfa_locked": target is not None and (target.mfa_failures or 0) >= MFA_MAX_FAILURES,
        "mfa_is_self": target is not None and request.state.user is not None and target.id == request.state.user.id,
        "min_password_length": request.app.state.settings.min_password_length,
        "ROLES": list(constants.ROLES),
        "CUSTOM_ROLES": (
            custom_roles.all_roles(request.state.db)
            if entitlements.current(request).can_read(entitlements.INTELLIGENCE)
            else []
        ),  # 2.47.0: the "Custom roles" group of the role select
        **_invitation_context(request, target),
        **_limit_context(request, target),
    }


def _limit_context(request: Request, target: User | None) -> dict[str, Any]:
    """2.44.0 (docs/TAG-ACCESS-SPEC.md design calls 14 and 15): the person's limit tags, every tag, and the Owner
    controls (only an Owner may make or unmake one; an Owner cannot be limited)."""
    from app.platform import extensions
    from app.platform.services import entitlements
    from app.register.services import tags as tag_service

    db: Session = request.state.db
    actor = request.state.user
    if target is None:
        return {"all_tags": [], "limit_tag_ids": [], "target_is_owner": False, "can_set_owner": False,
                "can_limit": False}
    can_manage_tags = extensions.load().has("ee.intelligence") and entitlements.active_can_write(
        entitlements.INTELLIGENCE
    )
    return {
        "all_tags": tag_service.all_tags(db),
        "limit_tag_ids": [t.id for t in tag_service.limits_of(db, user=target)],
        "target_is_owner": bool(target.is_owner),
        "can_set_owner": can_manage_tags and bool(actor is not None and actor.is_owner) and target.role == "admin",
        "can_limit": can_manage_tags and not target.is_owner and target.role != "staff",
    }


def _guard_owner(user: User, target: User) -> None:
    """Only an active Owner changes an Owner's account (design call 15, #1005)."""
    if target.is_owner and not ownership.is_owner(user):
        raise HTTPException(status_code=403, detail="Only an Owner can change an Owner's account")


def _invitation_context(request: Request, target: User | None) -> dict[str, Any]:
    """Invitation emails (2.16.0): what the New user and edit pages need to offer or explain them.

    invite_ready: the account and register settings allow an invitation.
    invite_problem: why an invitation is unavailable, or None.
    open_invitation: the newest invitation to ``target`` still usable, or None.
    """
    from app.models import UserInvitation
    from app.platform.services import invitations

    db = request.state.db
    # New accounts are active and cannot yet have a break-glass exception.
    candidate = target or User(is_active=True, is_break_glass=False)
    problem = invitations.can_invite(db, request.app, candidate) or invitations.base_url_problem(
        site.register_address(db), bool(request.app.state.settings.session_https_only))
    context: dict[str, Any] = {"invite_ready": not problem, "invite_problem": problem, "open_invitation": None,
                               "invite_valid_hours": invitations.VALID_HOURS}
    if target is not None:
        context["open_invitation"] = (db.query(UserInvitation)
                                      .filter(UserInvitation.user_id == target.id, UserInvitation.used_at.is_(None),
                                              UserInvitation.cancelled_at.is_(None),
                                              UserInvitation.expires_at > utcnow())
                                      .order_by(UserInvitation.id.desc()).first())
    return context


@router.get("/admin/users/new")
def new_user_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    return render(
        request,
        "admin_user_form.html",
        **_user_form_context(
            request,
            is_new=True,
            target=None,
            form_action="/admin/users/new",
            title="New user",
            values={},
            errors=[],
        ),
    )


@router.post("/admin/users/new")
def new_user(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    email = str(form.get("email") or "").strip().lower()
    display_name = str(form.get("display_name") or "").strip()
    role_value = str(form.get("role") or "").strip()
    role, custom_id = _split_role(role_value)
    department = str(form.get("department") or "").strip()

    errors: list[str] = []
    if not email:
        errors.append(FieldError("Email is required.", "email"))
    elif not _EMAIL_RE.match(email):
        errors.append(FieldError("Email must look like a valid email address.", "email"))
    elif len(email) > 254:  # matches the users.email column; reject cleanly rather than at insert
        errors.append(FieldError("Email must be at most 254 characters.", "email"))
    elif db.query(User).filter(User.email == email).first() is not None:
        errors.append(FieldError("A user with that email already exists.", "email"))
    if not display_name:
        errors.append(FieldError("Name is required.", "display_name"))
    elif len(display_name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "display_name"))
    if role == "custom":
        if not entitlements.current(request).can_write(entitlements.INTELLIGENCE):
            errors.append(FieldError("Custom roles require an active Assizio Intelligence licence.", "role"))
        elif custom_id is None or db.get(CustomRole, custom_id) is None:
            errors.append(FieldError("Choose a role from the list.", "role"))
    elif role not in constants.ROLES:
        errors.append(FieldError("Role must be one of the known roles.", "role"))
    if len(department) > 200:
        errors.append(FieldError("Department must be at most 200 characters.", "department"))
    # Invitation emails (2.16.0): "invite" = "yes" creates the account with no password and emails a link.
    invite = str(form.get("invite") or "").strip() == "yes"
    if invite:
        from app.platform.services import invitations, mail, sso

        probe = User(email=email or "x@example.invalid", display_name=display_name, role=role if role in constants.ROLES else "viewer",
                     is_active=True, is_break_glass=False)
        if not mail.load(db).ready:
            errors.append("Email sending is not set up, so an invitation cannot be sent. Set it up under Settings, Email and notifications, "
                          "or set a password now.")
        elif not sso.password_allowed(sso.current_policy(request.app), probe):
            errors.append("Password sign-in is switched off (Settings, People and sign-in, Sign-in), so this person signs in with Microsoft "
                          "and needs no invitation.")
        else:
            problem = invitations.base_url_problem(site.register_address(db),
                                                   bool(request.app.state.settings.session_https_only))
            if problem:
                errors.append(problem)
    else:
        errors.extend(
            _validate_password_pair(
                form, "password", "confirm_password", request.app.state.settings.min_password_length
            )
        )

    values = {
        "email": email,
        "display_name": display_name,
        "role": role_value,
        "department": department,
        "invite": "yes" if invite else "",
    }
    if errors:
        return render(
            request,
            "admin_user_form.html",
            **_user_form_context(
                request,
                is_new=True,
                target=None,
                form_action="/admin/users/new",
                title="New user",
                values=values,
                errors=errors,
            ),
        )

    new_user_row = User(
        email=email,
        display_name=display_name,
        # 2.47.0: a custom role is given after the person exists (custom_roles.assign), so the row starts as Staff.
        role="staff" if role == "custom" else role,
        department=department or None,
        password_hash=None if invite else security.hash_password(form.get("password") or ""),
        is_active=True,
        company_id=user.company_id,  # #851: an account joins the company of the Admin who adds it
    )
    db.add(new_user_row)
    try:
        db.flush()
    except IntegrityError:
        # The same address created twice at once (a double click); the first one stands (2.12.0).
        db.rollback()
        request.session["flash"] = f"A user with the email address {email} already exists."
        return RedirectResponse(url="/admin/users", status_code=303)
    audit.record(
        db,
        user.email,
        "create",
        "user",
        new_user_row.id,
        f"Created user {new_user_row.display_name} ({new_user_row.email})",
        changes=audit.diff({}, _user_snapshot(new_user_row)),
    )
    if role == "custom":
        try:
            custom_roles.assign(db, new_user_row, "custom", custom_id, user.email)
        except custom_roles.RoleError as exc:
            db.rollback()
            return render(
                request,
                "admin_user_form.html",
                **_user_form_context(
                    request,
                    is_new=True,
                    target=None,
                    form_action="/admin/users/new",
                    title="New user",
                    values=values,
                    errors=[FieldError(str(exc), "role")],
                ),
            )
    flash = f"User {new_user_row.display_name} created."
    if invite:
        from app.platform.services import branding as branding_service
        from app.platform.services import invitations

        sent = invitations.send(db, request.app, new_user_row, site.register_address(db), user,
                                branding_service.load(db, request.app.state.settings))
        # The account stays even when the email fails; the edit page can send a new invitation.
        flash = f"{flash} {sent.message}" if sent.ok else f"{flash} {sent.message} Send it again from the user's page."
    db.commit()
    request.session["flash"] = flash
    return RedirectResponse(url="/admin/users", status_code=303)


@router.get("/admin/users/{user_id}/edit")
def edit_user_page(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    target = _get_user_or_404(db, user_id, user)
    return render(
        request,
        "admin_user_form.html",
        **_user_form_context(
            request,
            is_new=False,
            target=target,
            form_action=f"/admin/users/{target.id}/edit",
            title=f"Edit {target.display_name}",
            values=_edit_values(target),
            errors=[],
        ),
    )


@router.post("/admin/users/{user_id}/edit")
def edit_user(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    target = _get_user_or_404(db, user_id, user)
    _guard_owner(user, target)

    display_name = str(form.get("display_name") or "").strip()
    department = str(form.get("department") or "").strip()
    role_value = str(form.get("role") or "").strip()
    role, custom_id = _split_role(role_value)
    is_active = str(form.get("is_active") or "") == "on"
    requested_break_glass = str(form.get("is_break_glass") or "") == "on"
    # A demotion or a deactivation drops the break-glass flag; it is not a request for the flag.
    # Any other tick stays an explicit request, which the check below refuses for a user who
    # cannot be break-glass.
    loses_the_flag_either_way = (
        bool(target.is_break_glass) and target.role == "admin" and target.is_active
        and (role != "admin" or not is_active)
    )
    new_break_glass = requested_break_glass and not loses_the_flag_either_way
    policy = sso.current_policy(request.app)

    errors: list[str] = []
    if not display_name:
        errors.append(FieldError("Name is required.", "display_name"))
    elif len(display_name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "display_name"))
    if role == "custom":
        changing_custom = target.role != "custom" or target.custom_role_id != custom_id
        if changing_custom and not entitlements.current(request).can_write(entitlements.INTELLIGENCE):
            errors.append(FieldError("Custom roles require an active Assizio Intelligence licence.", "role"))
        elif custom_id is None or db.get(CustomRole, custom_id) is None:
            errors.append(FieldError("Choose a role from the list.", "role"))
    elif role not in constants.ROLES:
        errors.append(FieldError("Role must be one of the known roles.", "role"))
    if len(department) > 200:
        errors.append(FieldError("Department must be at most 200 characters.", "department"))
    last_admin = _would_remove_last_admin(db, target, role, is_active)
    _guard_owner(user, target)
    if last_admin:
        errors.append("This user is the last active admin and cannot be demoted or deactivated.")
    elif target.id == user.id and role != "admin":
        errors.append(FieldError("You cannot remove your own admin role.", "role"))
    elif target.id == user.id and not is_active:
        errors.append("You cannot deactivate your own account.")
    elif _would_remove_last_owner(db, target, role, is_active):
        errors.append("This user is the last active Owner and cannot be demoted or deactivated.")
    else:
        problem = sso.break_glass_problem(db, target, role, is_active, new_break_glass, policy)
        if problem:
            errors.append(problem)  # validation error: the re-render below saves nothing

    values = {
        "display_name": display_name,
        "department": department,
        "role": role_value,
        "is_active": is_active,
        "is_break_glass": requested_break_glass,
    }
    if errors:
        return render(
            request,
            "admin_user_form.html",
            **_user_form_context(
                request,
                is_new=False,
                target=target,
                form_action=f"/admin/users/{target.id}/edit",
                title=f"Edit {target.display_name}",
                values=values,
                errors=errors,
            ),
        )

    # 2.47.0: a custom role, or taking one away, goes through custom_roles.assign (audited with its own entry); a
    # built-in role between built-in roles keeps the path below. Refused before anything is changed.
    if role == "custom" or target.role == "custom":
        try:
            custom_roles.assign(db, target, role, custom_id, user.email)
        except custom_roles.RoleError as exc:
            db.rollback()
            return render(
                request,
                "admin_user_form.html",
                **_user_form_context(
                    request,
                    is_new=False,
                    target=target,
                    form_action=f"/admin/users/{target.id}/edit",
                    title=f"Edit {target.display_name}",
                    values=values,
                    errors=[FieldError(str(exc), "role")],
                ),
            )

    old = _user_snapshot(target)
    target.display_name = display_name
    target.department = department or None
    target.role = role
    if role != "admin":
        target.is_owner = False  # 2.44.0: only an Admin can be an Owner (only an Owner gets here for one)
    security.set_account_active(db, target, is_active)
    changes = audit.diff(old, _user_snapshot(target))
    if changes:
        audit.record(
            db,
            user.email,
            "update",
            "user",
            target.id,
            f"Updated user {target.display_name} ({target.email})",
            changes=changes,
        )
    # The same check ran above with the same values, so this cannot fail here. It writes its
    # own audit entry when the flag changes, which is why nothing above records is_break_glass.
    sso.set_break_glass(db, target, new_break_glass, user.email, policy)
    db.commit()
    request.session["flash"] = f"User {target.display_name} updated."
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/entra/unlink")
def unlink_entra(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
) -> Response:
    """Disconnect a user's Microsoft account; an admin may fix a wrong link whatever the reason."""
    target = _get_user_or_404(db, user_id, user)
    _guard_owner(user, target)
    if target.entra_object_id is None:
        request.session["flash"] = "No Microsoft account is connected."
    elif target.id == user.id and sso.unlink_problem(db, target, sso.current_policy(request.app)):
        # Your own link: the Account page's rule, so an admin cannot lock themselves out (2.23.1).
        request.session["flash"] = sso.unlink_problem(db, target, sso.current_policy(request.app))
    else:
        # Someone else's link: admins fix wrong links even when that would strand that account.
        sso.unlink(db, target, user.email)
        request.session["flash"] = f"Disconnected the Microsoft account of {target.email}."
    db.commit()
    return RedirectResponse(url=f"/admin/users/{target.id}/edit", status_code=303)


@router.post("/admin/users/{user_id}/password")
def reset_password(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    target = _get_user_or_404(db, user_id, user)
    _guard_owner(user, target)
    errors = _validate_password_pair(
        form, "new_password", "confirm_password", request.app.state.settings.min_password_length
    )
    if errors:
        return render(
            request,
            "admin_user_form.html",
            **_user_form_context(
                request,
                is_new=False,
                target=target,
                form_action=f"/admin/users/{target.id}/edit",
                title=f"Edit {target.display_name}",
                values=_edit_values(target),
                errors=errors,
            ),
        )

    target.password_hash = security.hash_password(form.get("new_password") or "")
    from app.platform.services import password_reset

    password_reset.cancel_open(db, target)  # 2.19.0: open reset links stop working
    target.failed_logins = 0
    target.locked_until = None
    audit.record(
        db,
        user.email,
        "password_reset",
        "user",
        target.id,
        f"Reset password for {target.email}",
        changes=None,
    )
    db.commit()
    if target.id == user.id:
        security.start_session(request, target)  # an admin resetting their own password stays signed in
    request.session["flash"] = f"Password reset for {target.email}."
    return RedirectResponse(url=f"/admin/users/{target.id}/edit", status_code=303)


@router.post("/admin/users/{user_id}/unlock")
def unlock_user(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
) -> Response:
    """Clear a sign-in lock and the failed count without changing the password (2.14.0). Audited."""
    target = _get_user_or_404(db, user_id, user)
    _guard_owner(user, target)
    if not target.failed_logins and target.locked_until is None and not target.mfa_failures:
        request.session["flash"] = f"{target.email} is not locked."
        return RedirectResponse(url="/admin/users", status_code=303)
    changes = {"failed_logins": [target.failed_logins, 0],
               "locked_until": [target.locked_until.isoformat() if target.locked_until else None, None],
               "mfa_failures": [target.mfa_failures, 0]}  # 2.18.0: the wrong-code lock clears here only
    target.failed_logins = 0
    target.locked_until = None
    target.mfa_failures = 0
    audit.record(db, user.email, "unlock", "user", target.id, f"Unlocked the account of {target.email}", changes)
    db.commit()
    request.session["flash"] = f"{target.email} is unlocked and can sign in again."
    return RedirectResponse(url="/admin/users", status_code=303)


@router.post("/admin/users/{user_id}/deactivate")
def deactivate_user(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
) -> Response:
    target = _get_user_or_404(db, user_id, user)
    _guard_owner(user, target)
    last_admin = _would_remove_last_admin(db, target, target.role or "", False)
    _guard_owner(user, target)
    if last_admin:
        return _users_list_response(
            request, db, error="This user is the last active admin and cannot be deactivated."
        )
    if target.id == user.id:
        return _users_list_response(request, db, error="You cannot deactivate your own account.")
    if _would_remove_last_owner(db, target, target.role or "", False):
        return _users_list_response(
            request, db, error="This user is the last active Owner and cannot be deactivated."
        )
    # A deactivated user never keeps the break-glass flag, so the question is asked with False.
    problem = sso.break_glass_problem(
        db, target, target.role or "", False, False, sso.current_policy(request.app)
    )
    if problem:
        return _users_list_response(request, db, error=problem)

    old = _user_snapshot(target)
    security.set_account_active(db, target, False)
    audit.record(
        db,
        user.email,
        "deactivate",
        "user",
        target.id,
        f"Deactivated user {target.display_name} ({target.email})",
        changes=audit.diff(old, _user_snapshot(target)),
    )
    # Audits its own entry when the flag clears, which is why the diff above stops short of it.
    sso.set_break_glass(db, target, False, user.email, sso.current_policy(request.app))
    db.commit()
    request.session["flash"] = f"User {target.display_name} deactivated."
    return RedirectResponse(url="/admin/users", status_code=303)


# ---------------------------------------------------------------------------
# API tokens
# ---------------------------------------------------------------------------


def _tokens_context(
    request: Request,
    db: Session,
    *,
    new_token: str | None = None,
    error: str | None = None,
    values: dict[str, Any] | None = None,
    rotated: str | None = None,
) -> dict[str, Any]:
    return {
        "nav": "tokens",
        **token_lists.token_page(db, request.state.user, request.query_params,
                                 personal_only=not entitlements.active_can_read(entitlements.INTELLIGENCE)),
        "scopes": SCOPES,  # 2.23.0: scope -> label, for the permission checkboxes and the list
        "scope_help": SCOPE_HELP,  # 3.1.0: scope -> what it allows, one line under each checkbox
        "new_token": new_token,
        "rotated": rotated,
        "error": error,
        "values": values or {},
        # 3.13.0 (#540): how long a token lasts, who owns it, and when the list warns
        "lifetime_choices": LIFETIME_CHOICES,
        "default_lifetime": DEFAULT_LIFETIME_DAYS,
        "max_lifetime": MAX_LIFETIME_DAYS,
        "warn_days": api_tokens.WARN_DAYS[0],
        "accounts": token_lists.services(db, request.state.user).filter(
            ServiceAccount.is_active.is_(True)).order_by(ServiceAccount.name).all()
        if entitlements.active_can_write(entitlements.INTELLIGENCE) else [],
    }


@router.get("/admin/tokens")
def tokens_page(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
) -> Response:
    new_token, meta = security.pop_once_token(request, "admin_tokens")
    if meta.get("service") and not entitlements.active_can_read(entitlements.INTELLIGENCE):
        new_token, meta = None, {}
    rotated = meta.get("rotated") if isinstance(meta.get("rotated"), str) else None
    return render(request, "admin_tokens.html", **_tokens_context(request, db, new_token=new_token, rotated=rotated))


@router.post("/admin/tokens/new")
def new_token(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
    form: dict[str, str] = Depends(form_fields),
) -> Response:
    # 2.23.0: the permissions ticked on the form, one checkbox per scope named scope_<scope>. An error page
    # shows the ticks again, so the admin does not lose them. 3.13.0 (#540): the lifetime (90 days unless chosen,
    # never over 365) and the owner, the admin or one of the service accounts.
    owner = str(form.get("owner") or "").strip()
    account = None
    try:
        if owner.startswith("sa:") and not entitlements.current(request).can_write(entitlements.INTELLIGENCE):
            raise api_tokens.FormProblem("Service account tokens require an active Assizio Intelligence licence.", {})
        name, scopes, expiry, kept = api_tokens.read_form(form)
        if owner.startswith("sa:"):
            account = token_lists.services(db, user).filter_by(id=parse_id(owner[3:])).one_or_none()
            if account is None or not account.is_active:
                raise api_tokens.FormProblem("Choose an enabled service account.", {})
        elif owner not in ("", "me"):
            raise api_tokens.FormProblem("Choose who owns the token.", {})
    except api_tokens.FormProblem as exc:
        kept = {**exc.kept, "owner": owner}
        return render(request, "admin_tokens.html", **_tokens_context(request, db, error=str(exc), values=kept))
    row, plaintext = api_tokens.create(db, user, name, scopes, expiry["lifetime_days"], expiry["on"], account)
    db.commit()
    # #123: POST-Redirect-GET so refreshing the page never re-submits and quietly issues a second token.
    security.stash_once_token(request, "admin_tokens", plaintext, meta={"service": account is not None})
    return RedirectResponse(url="/admin/tokens", status_code=303)


def _token_for_change(db: Session, user: User, token_id: int) -> ApiToken:
    row = token_lists.tokens(db, user).filter_by(id=token_id).one_or_none()
    if row is None or (row.service_account_id is not None and not entitlements.active_can_read(entitlements.INTELLIGENCE)):
        raise HTTPException(status_code=404, detail="Token not found")
    if row.service_account_id is not None and not entitlements.active_can_write(entitlements.INTELLIGENCE):
        raise HTTPException(403, "Changing service account tokens requires an active Assizio Intelligence licence.")
    return row


@router.post("/admin/tokens/{token_id}/rotate")
def rotate_token(
    request: Request,
    token_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
) -> Response:
    """3.13.0 (#540): a new token with the same name, permissions and owner; the old one is revoked."""
    row = _token_for_change(db, user, token_id)
    if row.creator is not None:
        _guard_owner(user, row.creator)
    if not row.is_active:
        request.session["flash"] = f"Token {row.name} is already revoked, so it cannot be rotated."
        return RedirectResponse(url="/admin/tokens", status_code=303)
    if row.service_account is not None:
        if not row.service_account.is_active:
            request.session["flash"] = f"Enable the service account {row.service_account.name} before rotating its token."
            return RedirectResponse(url="/admin/tokens", status_code=303)
    new, plaintext = api_tokens.rotate(db, user, row)
    db.commit()
    # #1009: as for a new token (#123), so the token is never in the answer to a POST and a refresh rotates nothing.
    if new.service_account_id is None:
        security.stash_once_token(request, "admin_tokens", plaintext, meta={"rotated": new.name})
    else:
        security.stash_once_token(request, "admin_tokens", plaintext, meta={"rotated": new.name, "service": True})
    return RedirectResponse(url="/admin/tokens", status_code=303)


@router.post("/admin/tokens/{token_id}/revoke")
def revoke_token(
    request: Request,
    token_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(user_dep("admin")),
    csrf_ok: bool = Depends(require_csrf),
) -> Response:
    row = _token_for_change(db, user, token_id)
    if row.creator is not None:
        _guard_owner(user, row.creator)  # #1009: as for rotating it
    api_tokens.revoke(db, user, row)
    db.commit()
    request.session["flash"] = f"Token {row.name} revoked."
    return RedirectResponse(url="/admin/tokens", status_code=303)
