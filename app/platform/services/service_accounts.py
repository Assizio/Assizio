"""Service accounts (3.13.0, #540; docs/WRITE-TOKENS-SPEC.md "Expiry and service accounts").

A service account is a non-person identity for an integration, a separate entity from the people in the register. It has
a name, a description, a role (Viewer reads, Editor may also make changes with the permissions its tokens hold) and
tokens of its own. Disabling it stops every token it owns at once; enabling it brings them back (a token's own expiry
still applies). It is not removed when the person who set it up leaves: ``created_by`` is set to NULL.

Setting one up and changing it is paid: ee/intelligence/platform/services/service_account_admin.py (#1007). An account
that exists keeps its role and its tokens, whichever edition runs, so what is here answers only who a token acts as.
"""
from __future__ import annotations

from sqlalchemy.orm import Session
from sqlalchemy.orm import make_transient_to_detached

from app.models import ServiceAccount, SignInAccount, User

_CACHE_KEY = "service_account_principals"


def principal(db: Session, account: ServiceAccount) -> User:
    """The stand-in person a service account's token acts as.

    The API and the search scope work on a ``User``. The stand-in carries the account's name and role, a negative id
    (never a real person's) and no sign-in of its own. It is attached to the request's session as already stored, so
    nothing is inserted: it never reaches the people list, a licence count or the database. Cached per session."""
    cache = db.info.setdefault(_CACHE_KEY, {})
    found = cache.get(account.id)
    if (found is not None and found.role == account.role and found.company_id == account.company_id
            and found.is_active == account.is_active and found.display_name == account.name):
        return found
    if found is not None:
        db.expunge(found.account)
        db.expunge(found)

    ident = -int(account.id)
    # Administrative allocation supplies no inventory entitlement. Legacy services have no company.
    user = User(sign_in=False, id=ident, email=f"service-account-{account.id}@service-account.invalid",
                display_name=account.name, is_active=account.is_active, company_id=account.company_id)
    sign_in = SignInAccount(person_id=ident, role=account.role)
    for target, table in ((user, User.__table__), (sign_in, SignInAccount.__table__)):
        for column in table.columns:  # every column loaded, so nothing is ever fetched for a row that does not exist
            if column.key not in target.__dict__:
                setattr(target, column.key, False if column.type.python_type is bool else
                        (0 if column.type.python_type is int and not column.primary_key else None))
    user.account = sign_in
    make_transient_to_detached(sign_in)
    make_transient_to_detached(user)
    db.add(user)
    cache[account.id] = user
    return user
