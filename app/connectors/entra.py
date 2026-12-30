"""Shared helpers for the Microsoft connectors (Defender for Endpoint, Intune).

Token acquisition against login.microsoftonline.com, safe @odata.nextLink
following and required-setting checks. Facts follow docs/CONNECTORS.md
(checked against Microsoft Learn on 19 Nov 2026).
"""

from __future__ import annotations

import time

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from app.connectors.base import BearerHeaders, ConnectorError, HttpClient, json_body, raise_for_status

# A tenant is either a directory (GUID) id or a domain name. Anything else
# (paths, query strings, '@', '%', ...) is rejected before it can reach a URL.
# Dots are allowed inside a domain name but not as "." / ".." segments, and not
# leading or trailing (they would move or empty the {tenant} path segment).
TENANT_RE = re.compile(r"^(?:[0-9a-fA-F-]{36}|(?!\.)(?!.*\.\.)(?!.*\.$)[A-Za-z0-9.-]+)$")

TOKEN_HOST = "login.microsoftonline.com"
MAX_PAGES = 10_000  # safety cap for nextLink following


def get_token(http: HttpClient, tenant_id: str, client_id: str, client_secret: str, scope: str) -> str:
    """POST a client-credentials token and return the access token (see get_token_info)."""
    return get_token_info(http, tenant_id, client_id, client_secret, scope)[0]


class TokenCache:
    """Client-credentials token reused until five minutes before it expires, then fetched again."""

    REFRESH_MARGIN = 300  # seconds

    def __init__(self, fetch):
        self._fetch = fetch  # () -> (token, expires_in seconds)
        self._token: str | None = None
        self._deadline = 0.0

    def __call__(self) -> str:
        if self._token is None or time.monotonic() >= self._deadline:
            token, expires_in = self._fetch()
            self._token = token
            if expires_in > self.REFRESH_MARGIN + 60:
                lifetime = expires_in - self.REFRESH_MARGIN
            else:
                # Short-lived token: refresh halfway through its life, and never
                # cache longer than the token itself lives.
                lifetime = max(1, expires_in // 2)
            self._deadline = time.monotonic() + lifetime
        return self._token


def get_token_info(http: HttpClient, tenant_id: str, client_id: str, client_secret: str, scope: str) -> tuple[str, int]:
    """POST a client-credentials token and return (access token, lifetime in seconds; 3600 if not given).

    The tenant id is validated first so a malformed value can never be
    interpolated into the URL. The client secret and the token never appear
    in any exception message.
    """
    if not TENANT_RE.match(tenant_id or ""):
        raise ConnectorError("Invalid tenant id: must be a directory (GUID) id or a domain name.")
    url = f"https://{TOKEN_HOST}/{tenant_id}/oauth2/v2.0/token"
    resp = http.post(
        url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": scope,
        },
    )
    if resp.status_code >= 400:
        try:
            raise_for_status(resp, "Token request")
        except ConnectorError as exc:
            raise ConnectorError(f"{exc}{entra_error(resp)}") from None
    body = json_body(resp, "Token request")
    token = body.get("access_token") if isinstance(body, dict) else None
    if not token:
        raise ConnectorError("Token request: no access_token in response")
    try:
        expires_in = int(body.get("expires_in", 3600))
    except (TypeError, ValueError):
        expires_in = 3600
    return token, expires_in


def bearer_headers(http: HttpClient, tenant_id: str, client_id: str, client_secret: str, scope: str,
                   extra: dict | None = None) -> BearerHeaders:
    """Request headers whose token is renewed before it expires, so a crawl that outlasts one token (about an hour)
    keeps working. The first token is fetched now, so wrong credentials fail before any paging."""
    cache = TokenCache(lambda: get_token_info(http, tenant_id, client_id, client_secret, scope))
    cache()
    return BearerHeaders(cache, {"Accept": "application/json", **(extra or {})})


_ENTRA_ERROR = re.compile(r"^[a-z_]{1,40}$")
# Hints for the AADSTS codes a misconfigured app registration most often gets (Microsoft Learn,
# "Microsoft Entra authentication and authorization error codes", checked 27 Nov 2026).
ENTRA_HINTS = {
    7000215: "the client secret is wrong; use the secret's value, not its ID",
    7000222: "the client secret has expired; create a new one",
    700016: "no application with this client ID in the tenant",
    90002: "the tenant was not found; check the directory (tenant) ID",
}


def entra_error(resp) -> str:
    """Microsoft Entra's error and AADSTS code from a failed token answer, with a hint (2.6.0).

    Only the `error` word and the numeric `error_codes` are read, never `error_description`, which
    carries trace ids and may name the application. Returns "" when the answer holds neither.
    """
    try:
        body = resp.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    word = body.get("error")
    word = word if isinstance(word, str) and _ENTRA_ERROR.fullmatch(word) else None
    codes = body.get("error_codes")
    number = next((c for c in codes if isinstance(c, int) and not isinstance(c, bool) and 0 < c < 10**8), None) \
        if isinstance(codes, list) else None
    if word is None and number is None:
        return ""
    parts = [p for p in (word, f"AADSTS{number}" if number is not None else None) if p]
    hint = ENTRA_HINTS.get(number) if number is not None else None
    return f"; Microsoft Entra error {' '.join(parts)}" + (f": {hint}" if hint else "")


def follow_next_links(http: HttpClient, first_url: str, headers: Mapping, allowed_host: str, *, strict=False) -> Iterator[dict]:
    """GET `first_url` and follow @odata.nextLink, yielding each item of `value`.

    nextLink is only followed when it stays on `allowed_host` over https, carries
    no credentials and no port other than 443; anything else raises. Stops after
    MAX_PAGES pages with a ConnectorError (same contract as Defender and Snow).
    """
    url = first_url
    visited: set[str] = set()
    for _ in range(MAX_PAGES):
        visited.add(url)
        resp = http.get(url, headers=headers)
        raise_for_status(resp, "API request")
        body = json_body(resp, "API request")
        if not isinstance(body, dict) or not isinstance(body.get("value"), list):
            raise ConnectorError("API request: the answer has no list.")
        for item in body["value"]:
            if isinstance(item, dict):
                yield item
            elif strict:
                raise ConnectorError("API request: invalid inventory item.")
        next_link = body.get("@odata.nextLink")
        if strict and next_link is not None and (not next_link or not body["value"]):
            raise ConnectorError("API request: incomplete inventory page.")
        if not next_link:
            return
        if not isinstance(next_link, str) or next_link in visited:
            # A next link that points back at a page already read would loop until MAX_PAGES (2.12.0).
            raise ConnectorError("The API sent a next-page link it had already sent; stopping.")
        parsed = urlparse(next_link)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != allowed_host.lower():
            raise ConnectorError("Refusing to follow nextLink to another host")
        if parsed.username or parsed.password:
            raise ConnectorError("Refusing to follow nextLink with embedded credentials")
        port: int | str | None
        try:
            port = parsed.port
        except ValueError:
            port = "invalid"  # malformed port text ("https://host:abc/"): refuse below
        if port not in (None, 443):
            raise ConnectorError("Refusing to follow nextLink with an unexpected port")
        url = next_link
    raise ConnectorError("Too many pages from the API; stopping to avoid an endless loop.")


def require(mapping: dict, keys) -> dict:
    """Return {key: value} for every key; raise ConnectorError('Missing setting: <key>') for blanks.

    Only the key is ever echoed, never the value (which may be a secret).
    """
    values = {}
    for key in keys:
        value = mapping.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise ConnectorError(f"Missing setting: {key}")
        values[key] = value
    return values


# --------------------------------------------------------------------------- directory (2.9.0)
# People and teams import for owner confirmation. Facts checked on Microsoft Learn, 28 Nov 2026:
# "List users" (GET /v1.0/users; application permission User.Read.All, least privileged, admin
# consent required; default page 100, maximum $top 999; $skip not supported; @odata.nextLink holds
# the whole next-page URL, to be used as given); "user resource type" (department, at most 64
# characters, accountEnabled and userType are returned only when named in $select; userType is
# Member or Guest); "ID token claims reference" (the oid claim is what Graph returns as a user's id);
# "Microsoft Graph error responses" (body {"error": {"code", "message", ...}}; code is the
# machine-readable value, message is not for display).
GRAPH_HOST = "graph.microsoft.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
USERS_PATH = "/v1.0/users"
USERS_SELECT = "id,displayName,mail,userPrincipalName,department,accountEnabled,userType"
USERS_URL = f"https://{GRAPH_HOST}{USERS_PATH}?$select={USERS_SELECT}&$top=999"
MAX_DIRECTORY_USERS = 50_000
MAX_DIRECTORY_PAGES = 200
_GRAPH_ERROR_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,79}$")
_OBJECT_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
GRAPH_HINTS = {
    401: "the token was refused; check the tenant, client ID and secret",
    403: "the app registration lacks the User.Read.All application permission, or admin consent was not granted",
    429: "Microsoft is limiting requests; try again later",
}


def graph_error(resp) -> str:
    """The Graph error code from a failed answer, checked against a strict pattern, or ""."""
    try:
        body = resp.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and _GRAPH_ERROR_CODE.fullmatch(code) else ""


def _check_users_link(link: str) -> None:
    """A next-page link is followed only to https://graph.microsoft.com/v1.0/users (port 443, no credentials)."""
    parsed = urlparse(link)
    port: int | str | None
    try:
        port = parsed.port
    except ValueError:
        port = "invalid"
    if (parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST or port not in (None, 443)
            or parsed.username or parsed.password or parsed.path != USERS_PATH or parsed.fragment):
        raise ConnectorError("User list: refusing to follow a next-page link that leaves graph.microsoft.com/v1.0/users.")


def list_directory_users(http: HttpClient, tenant_id: str, client_id: str, client_secret: str) -> list[dict]:
    """Every user in the directory as Graph returns them (USERS_SELECT fields), capped and checked.

    Raises ConnectorError naming the step ("Token request" or "User list") and, for Graph, its error
    code; never the secret, the token or Graph's message text. Items that are not objects are dropped.
    """
    headers = bearer_headers(http, tenant_id, client_id, client_secret, GRAPH_SCOPE)
    url = USERS_URL
    users: list[dict] = []
    visited: set[str] = set()
    for _ in range(MAX_DIRECTORY_PAGES):
        visited.add(url)
        try:
            resp = http.get(url, headers=headers)
        except ConnectorError as exc:
            raise ConnectorError(f"User list: {exc}") from None
        if resp.status_code >= 400:
            code = graph_error(resp)
            hint = GRAPH_HINTS.get(resp.status_code, "Microsoft Graph refused the request")
            raise ConnectorError(f"User list: HTTP {resp.status_code}{' ' + code if code else ''}: {hint}.")
        body = json_body(resp, "User list")
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, list):
            raise ConnectorError("User list: the answer has no list of users.")
        users.extend(item for item in value if isinstance(item, dict))
        if len(users) > MAX_DIRECTORY_USERS:
            raise ConnectorError(f"User list: more than {MAX_DIRECTORY_USERS} users; stopping.")
        link = body.get("@odata.nextLink")
        if not link:
            return users
        if not isinstance(link, str):
            raise ConnectorError("User list: the next-page link is not text.")
        _check_users_link(link)
        if link in visited:
            raise ConnectorError("User list: the API sent a next-page link it had already sent; stopping.")
        url = link
    raise ConnectorError(f"User list: stopped after {MAX_DIRECTORY_PAGES} pages.")


def object_id(value) -> str | None:
    """A Graph user id (an Entra object id, a GUID) in lower case, or None for anything else."""
    return value.lower() if isinstance(value, str) and _OBJECT_ID.fullmatch(value) else None


# --------------------------------------------------------------------------- licences (2.38.0, trimmed 3.6.0)
# Licences from Microsoft 365 (docs/M365-LICENCES-SPEC.md). Facts checked on Microsoft Learn, 2 Dec 2026: "List
# subscribedSkus" (GET /v1.0/subscribedSkus, application permission LicenseAssignment.Read.All, only $select
# supported); "user resource type" (assignedLicenses "including inherited (group-based) licenses" and
# licenseAssignmentStates, both only on $select); "List licenseDetails" (application permissions not supported, so
# the users listing is the way to see holders). Since 3.6.0 (#418) the subscriptions listing
# (GET /directory/subscriptions, Organization.Read.All) is no longer read, and the products listing asks only for the
# product's identity and status, not Microsoft's counts.
SKUS_PATH = "/v1.0/subscribedSkus"
SKUS_SELECT = "skuId,skuPartNumber,appliesTo,capabilityStatus"
SKUS_URL = f"https://{GRAPH_HOST}{SKUS_PATH}?$select={SKUS_SELECT}"
LICENCE_USERS_SELECT = ("id,displayName,mail,userPrincipalName,userType,accountEnabled,assignedLicenses,"
                        "licenseAssignmentStates")
LICENCE_USERS_URL = f"https://{GRAPH_HOST}{USERS_PATH}?$select={LICENCE_USERS_SELECT}&$top=999"
MAX_LICENCE_ROWS = 5_000  # products in one tenant
LICENCE_HINTS = {
    401: "the token was refused; check the tenant, client ID and secret",
    403: ("the app registration lacks a permission this listing needs (LicenseAssignment.Read.All for products, "
          "User.Read.All for who holds them), or admin consent was not granted again after adding it"),
    429: "Microsoft is limiting requests; try again later",
}


def _graph_list(http: HttpClient, headers: Mapping, first_url: str, path: str, step: str, max_rows: int,
                max_pages: int) -> list[dict]:
    """Every object of one Graph listing, following next-page links only on graph.microsoft.com and ``path``."""
    url = first_url
    rows: list[dict] = []
    visited: set[str] = set()
    for _ in range(max_pages):
        visited.add(url)
        try:
            resp = http.get(url, headers=headers)
        except ConnectorError as exc:
            raise ConnectorError(f"{step}: {exc}") from None
        if resp.status_code >= 400:
            code = graph_error(resp)
            hint = LICENCE_HINTS.get(resp.status_code, "Microsoft Graph refused the request")
            raise ConnectorError(f"{step}: HTTP {resp.status_code}{' ' + code if code else ''}: {hint}.")
        body = json_body(resp, step)
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, list):
            raise ConnectorError(f"{step}: the answer has no list.")
        rows.extend(item for item in value if isinstance(item, dict))
        if len(rows) > max_rows:
            raise ConnectorError(f"{step}: more than {max_rows} rows; stopping.")
        link = body.get("@odata.nextLink")
        if not link:
            return rows
        if not isinstance(link, str):
            raise ConnectorError(f"{step}: the next-page link is not text.")
        parsed = urlparse(link)
        port: int | str | None
        try:
            port = parsed.port
        except ValueError:
            port = "invalid"
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST or port not in (None, 443)
                or parsed.username or parsed.password or parsed.path != path or parsed.fragment):
            raise ConnectorError(f"{step}: refusing to follow a next-page link that leaves graph.microsoft.com{path}.")
        if link in visited:
            raise ConnectorError(f"{step}: the API sent a next-page link it had already sent; stopping.")
        url = link
    raise ConnectorError(f"{step}: stopped after {max_pages} pages.")


def list_licences(http: HttpClient, tenant_id: str, client_id: str,
                  client_secret: str) -> tuple[list[dict], list[dict]]:
    """(products, users) as Graph returns them, each listing read in full before returning.

    Raises ConnectorError naming the step ("Token request", "Products" or "Users") and, for Graph, the HTTP status
    and error code; never the secret, the token or Graph's message text."""
    headers = bearer_headers(http, tenant_id, client_id, client_secret, GRAPH_SCOPE)
    skus = _graph_list(http, headers, SKUS_URL, SKUS_PATH, "Products", MAX_LICENCE_ROWS, 50)
    users = _graph_list(http, headers, LICENCE_USERS_URL, USERS_PATH, "Users", MAX_DIRECTORY_USERS,
                        MAX_DIRECTORY_PAGES)
    return skus, users


def guid(value) -> str | None:
    """A GUID in lower case, or None for anything else (skuId, group id)."""
    return object_id(value)


# --------------------------------------------------------------------------- directory (2.45.0)
# Users, enterprise apps and AI agents (docs/M365-DIRECTORY-SPEC.md). Facts checked on Microsoft Learn, 3 Dec 2026:
# "List users" (userType Member or Guest, only on $select); "List unifiedRoleAssignments" and "List roleDefinitions"
# (GET /roleManagement/directory/roleAssignments and /roleDefinitions, RoleManagement.Read.Directory); "List
# servicePrincipals" (Application.Read.All, page size at most 100; enterprise apps carry the tag
# WindowsAzureActiveDirectoryIntegratedApp); "List owners of a service principal", "List appRoleAssignments granted
# to a service principal" (/appRoleAssignments) and "granted for a service principal" (/appRoleAssignedTo), all
# Application.Read.All; "List oauth2PermissionGrants" (Directory.Read.All); "List agentIdentity objects" and "List
# agentIdentity owners" (AgentIdentity.Read.All). Sponsors need AgentIdentity.ReadWrite.All, so they are not read.
DIRECTORY_PARTS = {  # part -> (what it reads, the permission it needs)
    "accounts": ("accounts", "User.Read.All"),
    "roles": ("admin roles", "RoleManagement.Read.Directory"),
    "apps": ("enterprise apps", "Application.Read.All"),
    "grants": ("delegated permissions", "Directory.Read.All"),
    "agents": ("AI agents", "AgentIdentity.Read.All"),
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md call 1): optional, and also needs an Entra ID P1 or P2 licence.
    "signins": ("last sign-in times", "AuditLog.Read.All"),
    # 4.8.0 (#965): first-class NHI ingestion (App Registrations, SP sign-in activity, PIM eligible roles, role groups).
    "app_registrations": ("app registrations", "Application.Read.All"),
    "sp_signins": ("service principal sign-ins", "AuditLog.Read.All"),
    "pim_roles": ("PIM eligible roles", "RoleEligibilitySchedule.Read.Directory"),
    "role_groups": ("role-assignable groups", "GroupMember.Read.All"),
}
SP_PATH = "/v1.0/servicePrincipals"
APPLICATIONS_PATH = "/v1.0/applications"
SP_SIGNINS_PATH = "/beta/reports/servicePrincipalSignInActivities"
PIM_ELIGIBILITY_PATH = "/v1.0/roleManagement/directory/roleEligibilitySchedules"
AGENTS_PATH = "/v1.0/servicePrincipals/microsoft.graph.agentIdentity"
ROLE_ASSIGNMENTS_PATH = "/v1.0/roleManagement/directory/roleAssignments"
ROLE_DEFINITIONS_PATH = "/v1.0/roleManagement/directory/roleDefinitions"
GRANTS_PATH = "/v1.0/oauth2PermissionGrants"
ENTERPRISE_TAG = "WindowsAzureActiveDirectoryIntegratedApp"
ROLE_GROUPS_FILTER = "isAssignableToRole eq true"
APP_SELECT = (
    "id,appId,displayName,accountEnabled,publisherName,servicePrincipalType,"
    "appOwnerOrganizationId,verifiedPublisher,signInAudience,passwordCredentials,keyCredentials"
)
APPLICATIONS_SELECT = (
    "id,appId,displayName,signInAudience,verifiedPublisher,passwordCredentials,"
    "keyCredentials,web,spa,publicClient"
)
DIRECTORY_USERS_SELECT = "id,displayName,mail,userPrincipalName,userType,accountEnabled,createdDateTime"
# Last sign-in (3.6.0, #422). Microsoft Learn, "List users" and "signInActivity resource type" (8 Dec 2026):
# signInActivity must be $selected, needs AuditLog.Read.All and Entra ID P1 or P2, caps $top at 500 and is not
# returned for a user who never signed in (or not since April 2020). A tenant without the licence gets an error whose
# code names it (Authentication_RequestFromNonPremiumTenantOrB2CTenant).
SIGN_INS_SELECT = "id,signInActivity"
SIGN_IN_FIELDS = ("lastSignInDateTime", "lastNonInteractiveSignInDateTime", "lastSuccessfulSignInDateTime")
UNLICENSED_MARK = "NonPremium"
UNLICENSED_MARKS = ("nonpremium", "aadpremiumlicenserequired", "premiumlicense", "licenserequired", "notlicensed")
MAX_APPS = 2_000
MAX_APPLICATIONS = 2_000
MAX_SP_SIGNINS = 5_000
MAX_PIM_SCHEDULES = 10_000
MAX_ROLE_GROUPS = 500
MAX_ROLE_GROUP_MEMBERS = 2_000
MAX_AGENTS = 2_000
MAX_ROLE_ASSIGNMENTS = 20_000
MAX_GRANTS = 50_000
MAX_PER_APP = 5_000  # owners, permissions held or assignments of one app
_CREDENTIAL_SAFE_FIELDS = (
    "keyId", "displayName", "hint", "startDateTime", "endDateTime",
    "usage", "type", "customKeyIdentifier",
)


def _strip_credential_secrets(rows: object) -> list[dict]:
    """Strip any secret material (``secretText``, ``key``, ``privateKey``) from Graph credential arrays."""
    if not isinstance(rows, list):
        return []
    cleaned: list[dict] = []
    for item in rows[:100]:
        if not isinstance(item, dict):
            continue
        cleaned.append({k: item[k] for k in _CREDENTIAL_SAFE_FIELDS if k in item})
    return cleaned


class PartError(ConnectorError):
    """One part of the directory read failed; ``status`` is Microsoft's HTTP status (0 when there was none)."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


@dataclass
class DirectoryRead:
    """What one directory read returned. A part that failed has no rows and an entry in ``errors``."""
    accounts: list[dict] = field(default_factory=list)
    role_definitions: dict[str, str] = field(default_factory=dict)   # role definition id -> display name
    role_assignments: list[dict] = field(default_factory=list)
    apps: list[dict] = field(default_factory=list)      # each with "owners", "held" and "assigned" added
    resource_roles: dict[str, dict] = field(default_factory=dict)  # resource sp id -> {"name", "roles": {id: value}}
    grants: list[dict] = field(default_factory=list)
    agents: list[dict] = field(default_factory=list)    # each with "owners" added
    errors: dict[str, str] = field(default_factory=dict)  # part -> message
    forbidden: set[str] = field(default_factory=set)     # parts Microsoft refused with 403
    # 3.6.0: object id -> {"lastSignInDateTime": ..., ...} (text as Graph gave it, only the fields present). Empty
    # when the part failed; ``unlicensed`` is True when Microsoft said the tenant has no P1 or P2 licence.
    signins: dict[str, dict] = field(default_factory=dict)
    unlicensed: bool = False
    # 4.8.0 (#965): App Registrations, SP sign-ins, PIM eligible roles, role-assignable security groups.
    app_registrations: list[dict] = field(default_factory=list)
    sp_signins: dict[str, dict] = field(default_factory=dict)
    pim_roles: list[dict] = field(default_factory=list)
    role_groups: dict[str, dict] = field(default_factory=dict)
    sp_signins_unlicensed: bool = False
    pim_unlicensed: bool = False


def _rows(http: HttpClient, headers: Mapping, url: str, path: str | tuple[str, ...], step: str, max_rows: int,
          max_pages: int = 500) -> list[dict]:
    """Every object of one listing; next-page links only on graph.microsoft.com and ``path`` (or one of several
    paths, for listings whose next link names another path). Raises PartError."""
    paths = (path,) if isinstance(path, str) else path
    rows: list[dict] = []
    visited: set[str] = set()
    for _ in range(max_pages):
        visited.add(url)
        try:
            resp = http.get(url, headers=headers)
        except ConnectorError as exc:
            raise PartError(f"{step}: {exc}") from None
        if resp.status_code >= 400:
            code = graph_error(resp)
            raise PartError(f"{step}: HTTP {resp.status_code}{' ' + code if code else ''}.", resp.status_code)
        try:
            body = json_body(resp, step)
        except ConnectorError as exc:
            raise PartError(str(exc)) from None
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, list):
            raise PartError(f"{step}: the answer has no list.")
        rows.extend(item for item in value if isinstance(item, dict))
        if len(rows) > max_rows:
            raise PartError(f"{step}: more than {max_rows} rows; stopping.")
        link = body.get("@odata.nextLink")
        if not link:
            return rows
        if not isinstance(link, str):
            raise PartError(f"{step}: the next-page link is not text.")
        parsed = urlparse(link)
        port: int | str | None
        try:
            port = parsed.port
        except ValueError:
            port = "invalid"
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() != GRAPH_HOST or port not in (None, 443)
                or parsed.username or parsed.password or parsed.path not in paths or parsed.fragment):
            raise PartError(f"{step}: refusing to follow a next-page link that leaves graph.microsoft.com{paths[0]}.")
        if link in visited:
            raise PartError(f"{step}: the API sent a next-page link it had already sent; stopping.")
        url = link
    raise PartError(f"{step}: stopped after {max_pages} pages.")


def _one(http: HttpClient, headers: Mapping, url: str, step: str) -> dict:
    try:
        resp = http.get(url, headers=headers)
    except ConnectorError as exc:
        raise PartError(f"{step}: {exc}") from None
    if resp.status_code >= 400:
        code = graph_error(resp)
        raise PartError(f"{step}: HTTP {resp.status_code}{' ' + code if code else ''}.", resp.status_code)
    try:
        body = json_body(resp, step)
    except ConnectorError as exc:
        raise PartError(str(exc)) from None
    return body if isinstance(body, dict) else {}


def _url(path: str, **query: str) -> str:
    from urllib.parse import quote

    parts = [f"{key}={quote(value, safe=',/()$')}" for key, value in query.items()]
    return f"https://{GRAPH_HOST}{path}" + ("?" + "&".join(parts) if parts else "")


def _ids(rows: list[dict]) -> list[str]:
    return [oid for oid in (object_id(row.get("id")) for row in rows) if oid]


def list_directory(http: HttpClient, tenant_id: str, client_id: str, client_secret: str) -> DirectoryRead:
    """Read the five parts of the directory. A refused token raises ConnectorError (nothing can be read); a part
    Microsoft refuses or that fails is recorded in ``errors`` (``forbidden`` for 403) and the others carry on."""
    headers = bearer_headers(http, tenant_id, client_id, client_secret, GRAPH_SCOPE)
    read = DirectoryRead()

    def part(name: str, run) -> None:
        try:
            run()
        except PartError as exc:
            if exc.status == 403:
                read.forbidden.add(name)
            read.errors[name] = str(exc)[:300]

    def accounts() -> None:
        read.accounts = _rows(http, headers, _url(USERS_PATH, **{"$select": DIRECTORY_USERS_SELECT, "$top": "999"}),
                              USERS_PATH, "Accounts", MAX_DIRECTORY_USERS)

    def roles() -> None:
        definitions = _rows(http, headers, _url(ROLE_DEFINITIONS_PATH, **{"$select": "id,displayName"}),
                            ROLE_DEFINITIONS_PATH, "Role definitions", 5_000)
        names = {str(row.get("id")): str(row.get("displayName") or "")[:200] for row in definitions if row.get("id")}
        assignments = _rows(http, headers, _url(ROLE_ASSIGNMENTS_PATH), ROLE_ASSIGNMENTS_PATH, "Role assignments",
                            MAX_ROLE_ASSIGNMENTS)
        read.role_definitions, read.role_assignments = names, assignments

    def apps() -> None:
        found = _rows(http, headers, _url(SP_PATH, **{"$filter": f"tags/Any(x: x eq '{ENTERPRISE_TAG}')",
                                                       "$select": APP_SELECT, "$top": "100"}),
                      SP_PATH, "Enterprise apps", MAX_APPS)
        resources: dict[str, dict] = {}
        valid_apps: list[dict] = []
        for app in found:
            app["passwordCredentials"] = _strip_credential_secrets(app.get("passwordCredentials"))
            app["keyCredentials"] = _strip_credential_secrets(app.get("keyCredentials"))
            oid = object_id(app.get("id"))
            if not oid:
                continue
            valid_apps.append(app)
            base = f"{SP_PATH}/{oid}"
            app["owners"] = _ids(_rows(http, headers, _url(base + "/owners", **{"$select": "id"}), base + "/owners",
                                       "App owners", MAX_PER_APP))
            app["held"] = _rows(http, headers, _url(base + "/appRoleAssignments"), base + "/appRoleAssignments",
                                "App permissions", MAX_PER_APP)
            assigned = _rows(http, headers, _url(base + "/appRoleAssignedTo",
                                                 **{"$select": "principalType,principalId"}),
                             base + "/appRoleAssignedTo", "App assignments", MAX_PER_APP)
            app["assigned"] = [str(row.get("principalType") or "") for row in assigned]
            app["assigned_users"] = sorted({oid for oid in (object_id(row.get("principalId")) for row in assigned
                                                            if row.get("principalType") == "User") if oid})
            for held in app["held"]:
                rid = object_id(held.get("resourceId"))
                if rid and rid not in resources:
                    sp = _one(http, headers, _url(f"{SP_PATH}/{rid}", **{"$select": "id,displayName,appRoles"}),
                              "Permission names")
                    roles_of = {str(r.get("id")): str(r.get("value") or "")[:120]
                                for r in (sp.get("appRoles") or []) if isinstance(r, dict) and r.get("id")}
                    resources[rid] = {"name": str(sp.get("displayName") or "")[:200], "roles": roles_of}
        read.apps, read.resource_roles = valid_apps, resources

    def grants() -> None:
        read.grants = _rows(http, headers, _url(GRANTS_PATH), GRANTS_PATH, "Delegated permissions", MAX_GRANTS)

    def agents() -> None:
        found = _rows(http, headers, _url(AGENTS_PATH, **{"$top": "100"}), AGENTS_PATH, "AI agents", MAX_AGENTS)
        for agent in found:
            oid = object_id(agent.get("id"))
            if oid:
                path = f"{SP_PATH}/{oid}/microsoft.graph.agentIdentity/owners"
                agent["owners"] = _ids(_rows(http, headers, _url(path, **{"$select": "id"}), path, "Agent owners",
                                             MAX_PER_APP))
        read.agents = found

    def signins() -> None:
        try:
            found = _rows(http, headers, _url(USERS_PATH, **{"$select": SIGN_INS_SELECT, "$top": "500"}),
                          USERS_PATH, "Last sign-in", MAX_DIRECTORY_USERS)
        except PartError as exc:
            if UNLICENSED_MARK in str(exc):
                read.unlicensed = True
            raise
        times: dict[str, dict] = {}
        for row in found:
            oid = object_id(row.get("id"))
            activity = row.get("signInActivity")
            if not oid:
                continue
            times[oid] = ({key: activity[key] for key in SIGN_IN_FIELDS if isinstance(activity.get(key), str)}
                          if isinstance(activity, dict) else {})
        read.signins = times

    def app_registrations() -> None:
        found = _rows(
            http, headers,
            _url(APPLICATIONS_PATH, **{"$select": APPLICATIONS_SELECT, "$top": "100"}),
            APPLICATIONS_PATH, "App registrations", MAX_APPLICATIONS,
        )
        fic_refused = False
        valid_app_regs: list[dict] = []
        for app_reg in found:
            app_reg["passwordCredentials"] = _strip_credential_secrets(app_reg.get("passwordCredentials"))
            app_reg["keyCredentials"] = _strip_credential_secrets(app_reg.get("keyCredentials"))
            oid = object_id(app_reg.get("id"))
            if not oid:
                continue
            valid_app_regs.append(app_reg)
            owners_path = f"{APPLICATIONS_PATH}/{oid}/owners"
            try:
                app_reg["owners"] = _ids(
                    _rows(http, headers, _url(owners_path, **{"$select": "id"}), owners_path,
                          "App registration owners", MAX_PER_APP)
                )
            except PartError as exc:
                if exc.status == 404:
                    app_reg["owners"] = []
                else:
                    raise
            if fic_refused:
                app_reg["federated_credentials"] = None
                continue
            fic_path = f"{APPLICATIONS_PATH}/{oid}/federatedIdentityCredentials"
            try:
                fics = _rows(
                    http, headers,
                    _url(fic_path, **{"$select": "id,name,issuer,subject,audiences"}),
                    fic_path, "Federated credentials", 200,
                )
                app_reg["federated_credentials"] = [
                    {
                        "id": str(f.get("id") or "")[:200],
                        "name": str(f.get("name") or "")[:300],
                        "issuer": str(f.get("issuer") or "")[:300],
                        "subject": str(f.get("subject") or "")[:300],
                    }
                    for f in fics if isinstance(f, dict)
                ]
            except PartError as exc:
                if exc.status == 403:
                    fic_refused = True
                    app_reg["federated_credentials"] = None
                elif exc.status == 404:
                    app_reg["federated_credentials"] = []
                else:
                    raise
        read.app_registrations = valid_app_regs

    def sp_signins() -> None:
        try:
            found = _rows(
                http, headers,
                _url(SP_SIGNINS_PATH, **{"$top": "999"}),
                SP_SIGNINS_PATH, "Service principal sign-ins", MAX_SP_SIGNINS,
            )
        except PartError as exc:
            low = str(exc).lower()
            if any(mark in low for mark in UNLICENSED_MARKS):
                read.sp_signins_unlicensed = True
            raise
        by_app: dict[str, dict] = {}
        for row in found:
            aid = guid(row.get("appId"))
            if not aid:
                continue
            times: dict[str, str] = {}
            for key in (
                "lastSignInActivity",
                "delegatedClientSignInActivity",
                "delegatedResourceSignInActivity",
                "applicationAuthenticationClientSignInActivity",
                "applicationAuthenticationResourceSignInActivity",
            ):
                block = row.get(key)
                if isinstance(block, dict) and isinstance(block.get("lastSignInDateTime"), str):
                    times[key] = block["lastSignInDateTime"]
            by_app[aid] = times
        read.sp_signins = by_app

    def pim_roles() -> None:
        try:
            found = _rows(
                http, headers,
                _url(PIM_ELIGIBILITY_PATH, **{"$top": "100"}),
                PIM_ELIGIBILITY_PATH, "PIM eligible roles", MAX_PIM_SCHEDULES,
            )
        except PartError as exc:
            low = str(exc).lower()
            if any(mark in low for mark in UNLICENSED_MARKS):
                read.pim_unlicensed = True
            raise
        if found and not read.role_definitions:
            try:
                definitions = _rows(
                    http, headers, _url(ROLE_DEFINITIONS_PATH, **{"$select": "id,displayName"}),
                    ROLE_DEFINITIONS_PATH, "Role definitions", 5_000,
                )
                read.role_definitions = {
                    str(row.get("id")): str(row.get("displayName") or "")[:200]
                    for row in definitions if row.get("id")
                }
            except PartError:
                pass
        read.pim_roles = found

    def role_groups() -> None:
        groups = _rows(
            http, headers,
            _url(GROUPS_PATH, **{"$filter": ROLE_GROUPS_FILTER, "$select": "id,displayName", "$top": "100"}),
            GROUPS_PATH, "Role-assignable groups", MAX_ROLE_GROUPS,
        )
        out: dict[str, dict] = {}
        for grp in groups:
            gid = object_id(grp.get("id"))
            if not gid or gid in out:
                continue
            members_path = f"{GROUPS_PATH}/{gid}/members"
            try:
                member_rows = _rows(
                    http, headers,
                    _url(members_path, **{"$select": "id", "$top": "999"}),
                    members_path, "Role group members", MAX_ROLE_GROUP_MEMBERS,
                )
            except PartError as exc:
                if exc.status == 404:
                    member_rows = []
                else:
                    raise
            out[gid] = {
                "name": str(grp.get("displayName") or "")[:300],
                "members": _ids(member_rows),
            }
        read.role_groups = out

    for name, run in (
        ("accounts", accounts),
        ("roles", roles),
        ("apps", apps),
        ("grants", grants),
        ("agents", agents),
        ("signins", signins),
        ("app_registrations", app_registrations),
        ("sp_signins", sp_signins),
        ("pim_roles", pim_roles),
        ("role_groups", role_groups),
    ):
        part(name, run)
    return read


# --------------------------------------------------------------------------- SharePoint sites (2.46.0)
# docs/CONNECTORS-FIXES-2.46.0-SPEC.md. Facts checked on Microsoft Learn, 3 Dec 2026: "site: getAllSites"
# (GET /sites/getAllSites, application Sites.Read.All, follow @odata.nextLink; the example's next link is
# /v1.0/sites/oneDrive.getAllSites); "site resource type" (isPersonalSite; no group id on the site, the group's team site
# is /groups/{group-id}/sites/root); "List groups" (groupTypes/any(c:c eq 'Unified') for Microsoft 365 groups;
# GroupMember.Read.All is among the application permissions); "List group owners" (GroupMember.Read.All, least
# privileged; no owners for Exchange, distribution or on-premises groups).
SITES_PARTS = {  # part -> (what it reads, the permission it needs)
    "sites": ("sites", "Sites.Read.All"),
    "owners": ("site owners from Microsoft 365 groups", "GroupMember.Read.All"),
    # 3.6.0 (#422, docs/IDENTITY-SPEC.md call 7): "List group members" (GroupMember.Read.All among its application
    # permissions, page size at most 999); Microsoft 365 groups cannot have groups as members, so the direct members
    # are the whole membership.
    "members": ("members of Microsoft 365 groups", "GroupMember.Read.All"),
}
ALL_SITES_PATH = "/v1.0/sites/getAllSites"
ALL_SITES_NEXT_PATHS = (ALL_SITES_PATH, "/v1.0/sites/oneDrive.getAllSites")
GROUPS_PATH = "/v1.0/groups"
UNIFIED_FILTER = "groupTypes/any(c:c eq 'Unified')"
MAX_SITES = 20_000
MAX_GROUPS = 10_000
MAX_GROUP_OWNERS = 500
MAX_GROUP_MEMBERS = 25_000
USER_TYPE = "#microsoft.graph.user"


@dataclass
class SitesRead:
    """What one SharePoint read returned. ``sites`` holds the non-personal sites as Graph gave them; ``groups`` maps a
    group id to {"name", "site_id" (or None), "owners" (object ids, or None when that group's owners were not read in
    full)}. A part that failed has an entry in ``errors`` (``forbidden`` for 403); ``group_errors`` counts groups whose
    root site or owners could not be read. Each group also has "members" (user object ids, or None when its members
    were not read in full, 3.6.0); ``member_errors`` counts groups whose members could not be read."""
    sites: list[dict] = field(default_factory=list)
    groups: dict[str, dict] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    forbidden: set[str] = field(default_factory=set)
    group_errors: int = 0
    member_errors: int = 0


def list_sites(http: HttpClient, tenant_id: str, client_id: str, client_secret: str) -> SitesRead:
    """Read every SharePoint site and, for each Microsoft 365 group, its root site and owners. A refused token raises
    ConnectorError; a refused or failed part is recorded and the other part carries on. A group whose root site or
    owners cannot be read is left out of the matching (its site keeps what it had), never treated as having none."""
    headers = bearer_headers(http, tenant_id, client_id, client_secret, GRAPH_SCOPE)
    read = SitesRead()
    try:
        found = _rows(http, headers, _url(ALL_SITES_PATH), ALL_SITES_NEXT_PATHS, "Sites", MAX_SITES)
        read.sites = [s for s in found
                      if isinstance(s.get("id"), str) and s.get("id") and s.get("isPersonalSite") is not True]
    except PartError as exc:
        if exc.status == 403:
            read.forbidden.add("sites")
        read.errors["sites"] = str(exc)[:300]
    try:
        groups = _rows(http, headers, _url(GROUPS_PATH, **{"$filter": UNIFIED_FILTER}), GROUPS_PATH, "Groups",
                       MAX_GROUPS)
    except PartError as exc:
        if exc.status == 403:
            read.forbidden.add("owners")
        read.errors["owners"] = str(exc)[:300]
        read.errors["members"] = "Members: the groups could not be listed."
        return read
    members_refused = False
    for group in groups:
        gid = object_id(group.get("id"))
        if not gid or gid in read.groups:
            continue
        entry: dict[str, Any] = {"name": str(group.get("displayName") or "")[:300], "site_id": None, "owners": None, "members": None}
        read.groups[gid] = entry
        try:
            site = _one(http, headers, _url(f"{GROUPS_PATH}/{gid}/sites/root"), "Group site")
            sid = site.get("id")
            entry["site_id"] = sid[:300] if isinstance(sid, str) and sid else None
        except PartError:
            read.group_errors += 1  # any failure, 404 included: Learn does not say what a group with no site answers
            read.groups.pop(gid)
            continue
        if entry["site_id"] is None:
            continue
        path = f"{GROUPS_PATH}/{gid}/owners"
        try:
            entry["owners"] = _ids(_rows(http, headers, _url(path, **{"$select": "id"}), path, "Group owners",
                                         MAX_GROUP_OWNERS))
        except PartError as exc:
            read.group_errors += 1
            if exc.status == 403:
                read.forbidden.add("owners")
                read.errors["owners"] = str(exc)[:300]
        if members_refused:
            read.member_errors += 1
            continue
        path = f"{GROUPS_PATH}/{gid}/members"
        try:
            rows = _rows(http, headers, _url(path, **{"$select": "id", "$top": "999"}), path, "Group members",
                         MAX_GROUP_MEMBERS)
            entry["members"] = _ids([row for row in rows if row.get("@odata.type", USER_TYPE) == USER_TYPE])
        except PartError as exc:
            read.member_errors += 1
            if exc.status == 403:  # the permission is missing: asking for every other group would only repeat it
                members_refused = True
                read.forbidden.add("members")
                read.errors["members"] = str(exc)[:300]
    return read
