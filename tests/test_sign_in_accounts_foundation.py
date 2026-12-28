"""People and sign-in accounts (2.51.0, docs/PEOPLE-AREAS-SPEC.md): the foundation's promises.

Design call 5: Microsoft sign-in matches the account by tenant and object id only; a directory account linked to a
person (even an admin one) signs nobody in as that person. A person without an account is never given one by setting a
field, and the email branch gives one only through the automatic-account rule, at the Staff level. Call 6: the sign-in
fields read and write through the account, and a person keeps their id for every link.
"""
from __future__ import annotations

import time

import pytest

from app import constants
from app.models import DirectoryAccount, DirectoryRoleAssignment, SignInAccount, User
from app.platform.services import sso

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "33333333-3333-3333-3333-333333333333"
ADMIN_OID = "55555555-5555-5555-5555-555555555555"


def _config(auto_create=True) -> sso.SsoConfig:
    return sso.SsoConfig(enabled=True, tenant_id=TENANT, client_id=CLIENT, require_mfa=False, auto_create=auto_create)


def _claims(oid, username, **over):
    base = {"tid": TENANT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "oid": oid, "aud": CLIENT,
            "exp": int(time.time()) + 600, "preferred_username": username, "name": "Pat"}
    base.update(over)
    return base


def _person(db, email, role="admin", **kw) -> User:
    person = User(email=email, display_name=email.split("@")[0], role=role, **kw)
    db.add(person)
    db.commit()
    return person


def test_a_linked_admin_directory_account_signs_nobody_in_as_its_person(db):
    pat = _person(db, "pat@example.org", role="admin", is_owner=True)
    db.add(DirectoryAccount(tenant_id=TENANT, entra_object_id=ADMIN_OID, user_id=pat.id, display_name="Pat (admin)",
                            email="adm-pat@example.org"))
    db.add(DirectoryRoleAssignment(tenant_id=TENANT, principal_object_id=ADMIN_OID,
                                   role_definition_id="62e90394-69f5-4237-9190-012177145e10", role_name="Global Administrator"))
    db.commit()
    done = sso.resolve_sign_in(db, _config(), _claims(ADMIN_OID, "adm-pat@example.org"))
    assert done.user.id != pat.id  # never the person the directory account is linked to
    assert done.created and done.user.role == constants.DEFAULT_NEW_ROLE == "staff"
    assert not done.user.is_owner
    db.refresh(pat)
    assert pat.entra_object_id is None and pat.role == "admin"  # the person's own account is untouched


def test_with_automatic_accounts_off_the_linked_directory_account_is_refused(db):
    pat = _person(db, "pat@example.org", role="editor")
    db.add(DirectoryAccount(tenant_id=TENANT, entra_object_id=ADMIN_OID, user_id=pat.id, email="adm-pat@example.org"))
    db.commit()
    with pytest.raises(sso.SsoError):
        sso.resolve_sign_in(db, _config(auto_create=False), _claims(ADMIN_OID, "adm-pat@example.org"))


def test_the_identity_is_matched_on_the_account(db):
    pat = _person(db, "pat@example.org", role="editor", entra_tenant_id=TENANT, entra_object_id=ADMIN_OID)
    assert sso.person_for_identity(db, TENANT, ADMIN_OID).id == pat.id
    assert db.get(SignInAccount, pat.id).entra_object_id == ADMIN_OID
    done = sso.resolve_sign_in(db, _config(), _claims(ADMIN_OID, "someone-else@example.org"))
    assert done.user.id == pat.id and not done.created


def test_a_person_without_an_account_gets_one_only_at_the_staff_level(db):
    person = User(email="lee@example.org", display_name="Lee", sign_in=False)
    db.add(person)
    db.commit()
    assert person.account is None and person.role is None
    done = sso.resolve_sign_in(db, _config(), _claims("66666666-6666-6666-6666-666666666666", "lee@example.org"))
    assert done.user.id == person.id and done.created
    assert done.user.role == "staff" and done.user.entra_object_id == "66666666-6666-6666-6666-666666666666"


def test_a_person_without_an_account_is_refused_when_automatic_accounts_are_off(db):
    person = User(email="lee@example.org", display_name="Lee", sign_in=False)
    db.add(person)
    db.commit()
    with pytest.raises(sso.SsoError):
        sso.resolve_sign_in(db, _config(auto_create=False),
                            _claims("66666666-6666-6666-6666-666666666666", "lee@example.org"))
    db.rollback()
    assert db.get(SignInAccount, person.id) is None


def test_setting_a_sign_in_field_never_creates_an_account(db):
    person = User(email="lee@example.org", display_name="Lee", sign_in=False)
    for field, value in (("role", "admin"), ("password_hash", "x"), ("is_owner", True), ("entra_object_id", ADMIN_OID)):
        with pytest.raises(ValueError):
            setattr(person, field, value)
    assert person.account is None


def test_sign_in_fields_go_through_the_account_and_the_person_keeps_its_id(db):
    pat = _person(db, "pat@example.org", role="viewer", password_hash="h")
    account = db.get(SignInAccount, pat.id)
    assert account is not None and account.person_id == pat.id and account.role == "viewer"
    pat.role = "editor"
    db.commit()
    assert db.get(SignInAccount, pat.id).role == "editor"
    # The SQL side joins the account (#404); User.role is not a column
    assert db.query(User).join(SignInAccount, SignInAccount.person_id == User.id).filter(
        SignInAccount.role == "editor").one().id == pat.id
    with pytest.raises(AttributeError, match="join SignInAccount"):
        _ = User.role == "editor"
    db.delete(pat)
    db.commit()
    assert db.get(SignInAccount, account.person_id) is None  # deleting the person deletes the account


def test_the_retired_user_columns_are_gone_and_the_app_writes_to_the_account(db):
    """Migration 0047 (#404) dropped the old sign-in columns from users: writing a person's sign-in fields goes to
    the account, and the users table has no place for them."""
    from datetime import datetime

    from sqlalchemy import text

    from app.models import User

    person = User(email="retired@x.test", display_name="R", role="admin", is_owner=True, password_hash="h",
                  entra_tenant_id="t", entra_object_id="o", mfa_secret="s", mfa_enabled_at=datetime(2026, 1, 1))
    db.add(person)
    db.commit()
    person.failed_logins = 3
    person.locked_until = datetime(2026, 1, 2)
    db.commit()
    columns = set(db.execute(text("SELECT * FROM users LIMIT 0")).keys())
    assert not columns & {"password_hash", "role", "is_owner", "is_break_glass", "failed_logins", "locked_until",
                          "entra_tenant_id", "entra_object_id", "last_sign_in_at", "mfa_secret", "mfa_enabled_at",
                          "mfa_counter", "mfa_last_step", "mfa_failures", "custom_role_id"}
    assert person.account.role == "admin" and person.account.failed_logins == 3
