"""Core helpers for tests, shared with ee/tests/test_observed_rules.py."""

from __future__ import annotations

from app.models import User


def _admin(db) -> User:
    return db.query(User).filter_by(email="admin@example.test").one()
