"""The search access scope (2.37.0, FINAL): which records and which fields a person's search may read.

Rules (2 Dec 2026, issue #84; design calls in docs/SEARCH-SPEC.md):
- Viewer and above find any record they can already open; Staff find only their own items. A support session
  (2.36.0) is not a register session and finds nothing.
- Every search goes through one scope. ``app/register/services/search.py`` reaches the database only through
  ``restrict(kind, query)`` (the rows) and ``fields(kind)`` (the fields matched against), and a kind this module does
  not know raises ``UnknownKind``, so a new result type cannot be added without deciding its access here.
- Access limited by tag (#82) adds its limit in ``asset_clause()``, which every asset query passes through, and must
  decide here what a limited person finds among the other kinds.
- A search never matches a field the person cannot see on the page the result opens, so a result never reveals what
  a hidden field holds. The field names are a fixed vocabulary that app/register/services/search.py turns into SQL.
Levels:
- ``nothing``: no user, an inactive user, or anything that is not a register user. No kinds, no query.
- ``own`` (Staff): assets on their My items page only: active assets where they are the assigned user, the custodian
  or the owner (personally, or through a team they belong to), and any asset checked out to them and not returned.
  Matched against the text of the summary Staff see (portal.STAFF_FIELDS).
- ``register`` (Viewer, Editor, Admin): every record of every kind, as the lists show them, except Microsoft 365
  licence products (2.38.0), which only Editors and Admins find because only they can open the licences pages
  (docs/M365-LICENCES-SPEC.md, design call 22).
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.orm import Query

from app import constants
from app.models import Asset, AssetCheckout, Team, TeamMember, User

LEVEL_NOTHING, LEVEL_OWN, LEVEL_REGISTER = "nothing", "own", "register"
KINDS = ("asset", "person", "team", "contract", "supplier", "request", "location", "licence")
EDITOR_ONLY_KINDS = ("licence",)  # 2.38.0: the licences pages are for Editors and Admins
REGISTER_ROLES = ("viewer", "editor", "admin")
EDITOR_ROLES = ("editor", "admin")
# 2.47.0 (docs/TENANTS-ROLES-SPEC.md design call 14): the area a custom role must view to find each kind.
KIND_AREAS = {"asset": "assets", "location": "assets", "person": "people", "team": "people", "contract": "contracts",
              "supplier": "suppliers", "request": "requests", "licence": "licences"}

# Field vocabularies, in the order services/search.INDEXED_TEXT lists them (each a part of that text).
ASSET_FIELDS = ("asset_tag", "name", "subtype", "description", "owner_group", "department", "classification",
                "serial_number", "hostname", "manufacturer", "model", "os_name", "os_version", "purchase_order",
                "disposal_evidence", "notes", "entra_device_id", "tags", "mac_addresses", "ip_addresses", "details",
                "custom")
# What Staff see of an item on My items (portal.STAFF_FIELDS), text fields only.
ASSET_FIELDS_OWN = ("asset_tag", "name", "serial_number", "manufacturer", "model")
PERSON_FIELDS = ("display_name", "email", "department")  # the People list's columns
TEAM_FIELDS = ("name",)
CONTRACT_FIELDS = ("name", "reference", "notes")  # shown on the contract page to a Viewer
SUPPLIER_FIELDS = ("name", "website", "contact_name", "contact_email", "notes", "country", "company_number",
                   "grc_reference", "certifications")  # the supplier page, Editor and Admin only
SUPPLIER_FIELDS_VIEWER = ("name", "country")  # the text a Viewer sees on the Suppliers list and /suppliers/N (2.40.0)
REQUEST_FIELDS = ("fs_ticket", "application_name", "version_required", "description", "purpose", "requester_email",
                  "application_owner", "deployment", "contract_term", "data_types_processed", "data_storage",
                  "data_location", "data_retention", "grc_reference", "decided_by", "conditions")
LOCATION_FIELDS = ("name", "kind", "address")  # the Locations list's columns
LICENCE_FIELDS = ("product_name", "sku_part_number")  # the licences list's columns (2.38.0)

# 2.41.0 (#250): the fields each list's own search box has always matched. A list matches only those of them the
# person may see (fields() below), so the box never tells anyone what a hidden field holds, and it never gains a field.
LIST_SEARCH_FIELDS = {"person": ("display_name", "email"), "supplier": ("name", "contact_name", "contact_email")}
# 2.41.0 (#251): kinds whose results open the record's own page (2.40.0, Viewer level and above), and its address.
RECORD_PAGES = {"asset": "/assets/{id}", "person": "/people/{id}", "team": "/teams/{id}",
                "contract": "/contracts/{id}", "supplier": "/suppliers/{id}", "request": "/requests/{id}",
                "licence": "/licences/{id}"}


class UnknownKind(KeyError):
    """A result type this scope has no rule for."""


def _check(kind: str) -> None:
    if kind not in KINDS:
        raise UnknownKind(kind)


def own_items_clause(user_id: int, *, checkouts=True):
    """SQL: the asset is on My items for ``user_id`` (assigned, custodian, owner personally or through a team, all
    active; or checked out to them and not returned), as app/register/routes/my_assets.py lists them."""
    team_keys = (select(Team.name_key).join(TeamMember, TeamMember.team_id == Team.id)
                 .where(TeamMember.user_id == user_id))
    checked_out = select(AssetCheckout.asset_id).where(AssetCheckout.user_id == user_id,
                                                       AssetCheckout.returned_at.is_(None))
    in_name = or_(Asset.assigned_user_id == user_id, Asset.custodian_id == user_id, Asset.owner_id == user_id,
                  and_(Asset.owner_id.is_(None), func.lower(func.btrim(Asset.owner_group)).in_(team_keys)))
    return or_(and_(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES), in_name), Asset.id.in_(checked_out) if checkouts else false())


@dataclass(frozen=True)
class SearchScope:
    level: str
    user_id: int | None = None
    role: str | None = None
    # 2.44.0 (#82): the tag ids a limited person is limited to (app/platform/services/access.py), or None.
    tag_limit: frozenset[int] | None = None
    # 2.47.0: for a custom role, the kinds its areas let it view (KIND_AREAS); None for a built-in role.
    custom_kinds: frozenset[str] | None = None
    # 4.8.0 (#965): for a custom role, every permission area it may view (permissions.AREAS); None for built-in roles.
    custom_areas: frozenset[str] | None = None
    # #403: a custom role with edit on suppliers sees the same supplier details an Editor does.
    supplier_edit: bool = False
    company_id: int | None = None
    # #1008: no company reads no company's records. Only a background run that reads as the register itself says so here.
    every_company: bool = False

    def company_clause(self, column):
        """SQL: ``column`` (a company id) is this reader's company. No company matches nothing (#1008)."""
        if self.every_company:
            return true()
        return column == self.company_id if self.company_id is not None else false()

    def kinds(self) -> tuple[str, ...]:
        """The kinds this person's search may return, in KINDS order."""
        if self.tag_limit == frozenset():
            return ()
        if self.level == LEVEL_REGISTER:
            if self.custom_kinds is not None:
                return tuple(kind for kind in KINDS if kind in self.custom_kinds)
            if self.role in EDITOR_ROLES:
                return KINDS
            return tuple(kind for kind in KINDS if kind not in EDITOR_ONLY_KINDS)
        if self.level == LEVEL_OWN:
            return ("asset",)
        return ()

    def allows(self, kind: str) -> bool:
        _check(kind)
        return kind in self.kinds()

    def allows_area(self, area: str) -> bool:
        """May this register reader view records belonging to permission ``area`` (e.g. ``apps``)?"""
        if self.level != LEVEL_REGISTER or self.tag_limit == frozenset():
            return False
        if self.custom_areas is not None:
            return area in self.custom_areas
        if self.custom_kinds is not None:
            return any(KIND_AREAS.get(k) == area for k in self.custom_kinds)
        from app.platform.services import permissions

        if area in permissions.EDITOR_VIEW_AREAS:
            return self.role in EDITOR_ROLES
        return self.role in REGISTER_ROLES

    def asset_clause(self):
        """SQL every asset query passes through: the reader's company, and the limit by tag (2.44.0, #82) for a limited
        person."""
        if self.level == LEVEL_REGISTER:
            if self.tag_limit == frozenset():
                return false()
            company = self.company_clause(Asset.company_id)
            if self.tag_limit:
                from app.platform.services import access

                return and_(company, access.asset_clause(self.tag_limit))
            return company
        if self.level == LEVEL_OWN and self.user_id is not None:
            return and_(self.company_clause(Asset.company_id), own_items_clause(self.user_id))
        return false()

    def restrict(self, kind: str, query: Query) -> Query:
        """``query`` (over ``kind``'s table) limited to the rows this person may open."""
        _check(kind)
        if not self.allows(kind):
            return query.filter(false())
        if kind == "asset":
            return query.filter(self.asset_clause())
        return query  # register level: every person, team, contract, supplier, request, location (and licence)

    def fields(self, kind: str) -> tuple[str, ...]:
        """The fields of ``kind`` this person can see on the page a result opens; empty when the kind is refused."""
        _check(kind)
        if not self.allows(kind):
            return ()
        if kind == "asset":
            return ASSET_FIELDS if self.level == LEVEL_REGISTER else ASSET_FIELDS_OWN
        if kind == "supplier":
            return SUPPLIER_FIELDS if self.role in EDITOR_ROLES or self.supplier_edit else SUPPLIER_FIELDS_VIEWER
        return {"person": PERSON_FIELDS, "team": TEAM_FIELDS, "contract": CONTRACT_FIELDS,
                "request": REQUEST_FIELDS, "location": LOCATION_FIELDS, "licence": LICENCE_FIELDS}[kind]

    def list_search_fields(self, kind: str) -> tuple[str, ...]:
        """The fields the People or Suppliers list's search box may match for this person (#250): the list's own
        fields that fields() allows, in LIST_SEARCH_FIELDS order; empty when the kind is refused."""
        allowed = self.fields(kind)
        return tuple(name for name in LIST_SEARCH_FIELDS[kind] if name in allowed)

    def record_href(self, kind: str, ident: int) -> str | None:
        """The record page a result of ``kind`` opens, or None when it has none this person may open (#251).
        Only the register level opens record pages; every kind in RECORD_PAGES is at the Viewer level or above
        (licences at Editor, which kinds() already enforces)."""
        _check(kind)
        if self.level != LEVEL_REGISTER or not self.allows(kind) or kind not in RECORD_PAGES:
            return None
        return RECORD_PAGES[kind].format(id=int(ident))


NOTHING = SearchScope(LEVEL_NOTHING)


def scope_for(user: object) -> SearchScope:
    """The scope of a signed-in register user. Anything else, a support operator included, gets NOTHING."""
    if not isinstance(user, User) or user.id is None or not user.is_active:
        return NOTHING
    if user.role == "staff":
        return SearchScope(LEVEL_OWN, user.id, user.role, company_id=user.company_id)
    if user.role == "custom":
        from sqlalchemy.orm import object_session

        from app.platform.services import access, permissions

        session = object_session(user)
        if session is None:
            return NOTHING
        grants = permissions.grants_of(session, user)
        kinds = frozenset(kind for kind, area in KIND_AREAS.items() if grants is not None and grants.can(area))
        areas = frozenset(area for area in permissions.AREAS if grants is not None and grants.can(area))
        known, limit = access.installed_for(session, user)
        if not known:
            limit = access.limit_for(session, user)
        return SearchScope(LEVEL_REGISTER, user.id, user.role, limit, custom_kinds=kinds, custom_areas=areas,
                           company_id=user.company_id,
                           supplier_edit=grants is not None and grants.can("suppliers", "edit"))
    if user.role in REGISTER_ROLES:
        from sqlalchemy.orm import object_session

        from app.platform.services import access

        session = object_session(user)
        if session is None:
            return NOTHING  # #394: a detached person cannot be checked for a tag limit, so fail closed
        known, limit = access.installed_for(session, user)
        if not known:
            limit = access.limit_for(session, user)
        return SearchScope(LEVEL_REGISTER, user.id, user.role, limit, company_id=user.company_id)
    return NOTHING
