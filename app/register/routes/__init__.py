"""Routes of the register domain.

ROUTER_MODULES lists the modules here that define a ``router``, in the order they are registered: FastAPI
answers a URL with the first route that matches, so a fixed path must come before a ``{param}`` path it would
otherwise be taken for. app/main.py includes the domains in its DOMAINS order. A new route module is listed here;
tests/test_domain_layout.py fails when one is missing.
"""

ROUTER_MODULES = [
    "assets",
    "asset_merge",  # /assets/{id}/merge: merge a duplicate asset into the one that stays (3.13.0, #537)
    "reconciliation",  # /reconciliation: duplicate/conflict review queue, Do-Not-Merge rules & decisions (Wave 13, #638)
    "disposal",  # /disposals batches, disposal evidence, Receive and the bulk stage change (3.13.0, #204)
    "saved_filters",  # saved filters per person on the asset list (2.22.0)
    "short_links",  # /a/{tag} short links and Staff device confirmation
    "historical_counts",  # read-only historical stock-take archive and missing-mark clearing
    "repairs",  # /repairs and the repair actions on an asset, behind the repairs module (3.13.0, #205)
    "moves",  # /moves and the Move action on an asset (3.13.0, #206)
    "contracts",
    "business_apps",  # /business-apps: the business application register (3.10.0, #520 Slice 1C)
    "software",
    "supplier_decisions",  # company product and portfolio reviews
    "lookups",  # people, suppliers, locations
    "quickadd",  # inline "add supplier / location / person" and the vendor catalogue lookup
    "classification",  # admin /admin/classification page: the level list (1.3.0)
    "categories",  # admin /admin/categories page: the category list (1.4.0)
    "tags_admin",  # admin /admin/tags page: the tag list (2.44.0; in every edition from #1007)
    "fields",  # admin /admin/fields page: the custom field list (1.5.0)
    "my_assets",  # /my-assets: own assets and confirming them (2.9.0)
    "people_import",  # admin /admin/people-import: Entra and CSV import of people and teams (2.9.0)
    "teams",  # /teams pages and /reports/confirmations (2.9.0, task W3)
    "search",  # asset search for the command palette, JSON (2.32.0)
]
