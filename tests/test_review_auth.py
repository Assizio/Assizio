"""Fresh work-account confirmation never matches by email or creates a new identity."""
import time

import pytest

from app import security
from app.models import User
from app.platform.services import sso
from tests.test_sso_foundation import OID, TENANT, configure, fake_msal


@pytest.mark.parametrize("result", ["verified", "old", "missing", "unlinked", "wrong", "no_mfa", "cancelled"])
def test_work_account_review_requires_current_link_and_fresh_claims(app, db, fake_msal, result):
    assert configure(app, db) == []
    actor = db.query(User).filter_by(email="admin@example.test").one()
    actor.entra_tenant_id, actor.entra_object_id = TENANT, OID
    db.commit()
    size = db.query(User).count()
    key = app.state.settings.encryption_key

    def stamp(user):
        return security.credential_stamp(user, app.state.settings.secret_key)

    started = sso.begin(db, key, sso.INTENT_REVIEW, "/admin/access-reviews", actor, stamp(actor),
                        confirmation="target")
    payload = sso.read_flow_cookie(key, started.cookie)
    response = {"state": payload["flow"]["state"]}
    fake_msal.claims.update(auth_time=int(time.time()), preferred_username=actor.email)
    if result == "old":
        fake_msal.claims["auth_time"] -= 60
    if result == "missing":
        del fake_msal.claims["auth_time"]
    if result == "unlinked":
        actor.entra_object_id = actor.entra_tenant_id = None
        db.commit()
    if result == "wrong":
        fake_msal.claims["oid"] = "bbbbbbbb-1111-2222-3333-1234567890ab"
    if result == "no_mfa":
        fake_msal.claims["amr"] = ["pwd"]
    if result == "cancelled":
        response["error"] = "access_denied"
    before = actor.last_sign_in_at
    if result == "verified":
        done = sso.complete(db, key, started.cookie, response, stamp)
        assert done.intent == sso.INTENT_REVIEW and done.confirmation == "target" and done.user.id == actor.id
    else:
        with pytest.raises(sso.SsoError):
            sso.complete(db, key, started.cookie, response, stamp)
    assert actor.last_sign_in_at == before and db.query(User).count() == size
    assert actor.entra_object_id == (None if result == "unlinked" else OID)
