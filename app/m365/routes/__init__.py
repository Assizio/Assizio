"""Routes of the m365 domain.

ROUTER_MODULES lists the modules here that define a ``router``, in the order they are registered: FastAPI
answers a URL with the first route that matches, so a fixed path must come before a ``{param}`` path it would
otherwise be taken for. app/main.py includes the domains in its DOMAINS order. A new route module is listed here;
tests/test_domain_layout.py fails when one is missing.
"""

ROUTER_MODULES = [
    "licences",  # Microsoft 365 licences: who holds what, leavers who hold one, import (2.38.0; trimmed 3.6.0)
]
