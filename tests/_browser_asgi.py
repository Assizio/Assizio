"""Test-only ASGI factory for Playwright subprocess browser tests.

Passes explicit in-process commercial entitlements to ``app.main.create_app`` so browser tests
can exercise commercial pages without adding any environment-variable bypass to production code.
"""
from __future__ import annotations

from app.main import create_app as _create_app
from app.platform.services import entitlements


def create_app():
    return _create_app(
        entitlements=entitlements.EntitlementState(
            edition="commercial",
            modules=frozenset(entitlements.COMMERCIAL_MODULES),
            source="test",
            status="active",
        )
    )
