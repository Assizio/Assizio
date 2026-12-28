"""ApiToken issue and lookup (app/platform/models.py) and the api_user dependency."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from app.models import User, utcnow
from app.models import ApiToken, hash_token, issue_token, user_for_token
from app.product import TOKEN_PREFIX
from app.deps import api_user


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()


def test_issue_stores_only_the_hash(db):
    row, plaintext = issue_token(db, "Reporting", _admin(db))
    db.commit()
    assert plaintext.startswith(TOKEN_PREFIX)
    assert len(plaintext) > 40
    assert row.token_sha256 == hash_token(plaintext)
    stored = db.query(ApiToken).one()
    assert plaintext not in (stored.name, stored.token_sha256)


def test_lookup_returns_creator_and_records_use(db):
    admin = _admin(db)
    row, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    assert user_for_token(db, plaintext).id == admin.id
    db.refresh(row)
    assert row.last_used_at is not None


def test_lookup_rejects_bad_revoked_and_orphaned_tokens(db):
    admin = _admin(db)
    row, plaintext = issue_token(db, "Reporting", admin)
    db.commit()
    assert user_for_token(db, "") is None
    assert user_for_token(db, plaintext[len(TOKEN_PREFIX):]) is None  # prefix required
    assert user_for_token(db, plaintext + "x") is None
    assert user_for_token(db, TOKEN_PREFIX + "x" * 500) is None
    row.is_active = False
    db.commit()
    assert user_for_token(db, plaintext) is None
    row.is_active = True
    admin.is_active = False
    db.commit()
    assert user_for_token(db, plaintext) is None


def test_last_used_is_not_rewritten_on_every_call(db):
    row, plaintext = issue_token(db, "Reporting", _admin(db))
    recent = utcnow() - timedelta(seconds=10)
    row.last_used_at = recent
    db.commit()
    user_for_token(db, plaintext)
    db.refresh(row)
    assert row.last_used_at == recent


def _probe_client(app) -> TestClient:
    router = APIRouter()

    @router.get("/api/v1/_probe")
    def probe(user: User = Depends(api_user)) -> dict:
        return {"email": user.email}

    app.include_router(router)
    return TestClient(app, follow_redirects=False)


def test_api_user_accepts_bearer_token_and_session(app, db, admin_client):
    row, plaintext = issue_token(db, "Reporting", _admin(db))
    db.commit()
    client = _probe_client(app)
    ok = client.get("/api/v1/_probe", headers={"Authorization": f"Bearer {plaintext}"})
    assert ok.status_code == 200
    assert ok.json() == {"email": "admin@example.test"}
    assert admin_client.get("/api/v1/_probe").status_code == 200  # session cookie


def test_api_user_rejects_with_json_401(app, admin_client):
    client = _probe_client(app)
    anonymous = client.get("/api/v1/_probe")
    assert anonymous.status_code == 401
    assert anonymous.headers["content-type"].startswith("application/json")
    assert client.get("/api/v1/_probe", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/v1/_probe", headers={"Authorization": "Basic abc"}).status_code == 401
    # a bad bearer header is not rescued by a valid session cookie
    assert admin_client.get("/api/v1/_probe", headers={"Authorization": "Bearer nope"}).status_code == 401
