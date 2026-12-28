"""Core helpers for tests, shared with ee/tests/test_ai_access_pages.py."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import models


def _user(db, role: str, email: str) -> models.User:
    user = models.User(email=email, display_name=email.split("@")[0].title(), role=role, is_active=True)
    db.add(user)
    db.commit()
    return user


def _signed_in(app, user: models.User) -> TestClient:
    c = TestClient(app, follow_redirects=False)
    response = c.post(f"/test/sign-in/{user.id}")
    assert response.status_code == 200
    c.csrf_token = response.json()["csrf"]
    return c
