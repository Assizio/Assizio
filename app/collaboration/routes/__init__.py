"""Routes of the collaboration domain.

ROUTER_MODULES lists the modules here that define a ``router``, in the order they are registered: FastAPI
answers a URL with the first route that matches, so a fixed path must come before a ``{param}`` path it would
otherwise be taken for. app/main.py includes the domains in its DOMAINS order. A new route module is listed here;
tests/test_domain_layout.py fails when one is missing.
"""

ROUTER_MODULES = [
    "discussion",  # comments, follows, mentions and notes on records (#267)
    "notifications",  # the notification centre and its preferences (#268)
    "service_desk",  # selection, sending records to the service desk, requests, bulk tags and export (#266)
    "suggestions",  # /suggestions and the thresholds (#97)
    "requests",  # software requests recorded from the service desk (1.1)
    "owner_confirmation_admin",  # admin /admin/owner-confirmation: default frequency (2.9.0, task W4)
    "checkouts",  # check-out, return and acceptance POSTs (2.10.0)
    "checkout_pages",  # check-out report, terms admin page (2.10.0, task W5)
]
