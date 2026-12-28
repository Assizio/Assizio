"""Replacing a recovery set requires a valid proof and honours the sign-in lock."""
from app import security
from app.models import AuditEvent
from app.platform.services import local_mfa
from tests.test_local_mfa_pages import _CODE_RE, _enrol, _role_client, _user


def test_replace_codes_once_and_audit(app, db):
    user = _user(db)
    _, old = _enrol(app, db, user)
    client, csrf = _role_client(app, user)
    response = client.post("/account/mfa/codes", data={"csrf_token": csrf, "code": old[0]})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    new = set(_CODE_RE.findall(response.text))
    assert len(new) == local_mfa.RECOVERY_CODES and new.isdisjoint(old)
    assert not _CODE_RE.search(client.get("/account/mfa").text)
    event = db.query(AuditEvent).filter_by(action="mfa_codes", entity_id=user.id).one()
    assert event.actor == user.email and event.summary == "Made new recovery codes"
    # Use an unspent old code so consuming the proof alone cannot pass this test.
    assert not local_mfa.check(db, app, user, old[1]).ok
    code = new.pop()
    assert local_mfa.check(db, app, user, code).method == "recovery"
    assert not local_mfa.check(db, app, user, code).ok
    assert local_mfa.remaining_codes(db, user) == len(new)


def test_failed_regeneration_locks_even_a_valid_proof(app, db):
    user = _user(db)
    _, old = _enrol(app, db, user)
    client, csrf = _role_client(app, user)
    for code in ["invalid"] * security.LOCKOUT_THRESHOLD + [old[0]]:
        page = client.post("/account/mfa/codes", data={"csrf_token": csrf, "code": code})
        assert page.status_code == 200 and local_mfa.INVALID in page.text
        assert not _CODE_RE.search(page.text)
    db.refresh(user)
    assert user.locked_until is not None
    assert local_mfa.remaining_codes(db, user) == len(old)
    assert not db.query(AuditEvent).filter_by(action="mfa_codes", entity_id=user.id).count()
