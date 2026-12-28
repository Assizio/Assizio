"""Product identity: the product name and the identifiers derived from it.

The name shown on screen is Assizio (2.32.1; it was the placeholder "Asset Register"). From 2.49.0 the cookie
names and the token prefix carry the name too (docs/ROADMAP-LOGO-SPEC.md): renaming the session cookie signs
everyone out once (said in the release notes and docs/DEPLOY.md), and tokens issued with an older prefix keep
working because supported prefixes stay in LEGACY_TOKEN_PREFIXES.
"""

from __future__ import annotations

DEFAULT_PRODUCT_NAME = "Assizio"  # the product name, always (3.5.0, #417: it is no longer a setting)
SESSION_COOKIE = "assizio_session"  # 2.49.0; was "asset_register_session" (renamed in 1.2.0 before that)
TOKEN_PREFIX = "asz_"  # new API tokens (2.49.0); makes leaked tokens easy to spot in secret scanners
LEGACY_TOKEN_PREFIXES: tuple[str, ...] = (
    "areg_",  # 1.2.0 to 2.48.x
)
# Short-lived cookie that carries a Microsoft sign-in in progress across the trip to Entra and
# back (2.2.0, app/platform/services/sso.py). Path-scoped to /auth/entra; renaming it (2.49.0, was
# "asset_register_sso") only breaks sign-ins in flight at the moment of the upgrade.
SSO_FLOW_COOKIE = "assizio_sso"
