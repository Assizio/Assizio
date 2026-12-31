"""Typed Pydantic v2 schemas and opaque HMAC-signed cursor pagination for REST API v1 (Wave 23, Item 25).

Every cursor binds ``(version, resource, sort_spec_hash, filter_hash, caller_scope_hash,
last_sort_tuple, last_id)`` under an HMAC-SHA256 tag derived from ``settings.secret_key`` with
domain separation. Tampered, malformed, cross-resource, cross-caller/cross-company, or
filter-mismatched cursors raise ``CursorError`` (mapped to HTTP 400).

Nullable ``ASC NULLS LAST`` sort keys encode each element as ``[is_null, scalar_value]`` so
keyset continuation never skips or duplicates rows across NULL boundaries.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Generic, TypeVar

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, or_

T = TypeVar("T")

CURSOR_VERSION = 1
CURSOR_DOMAIN = b"assizio-api-v1-cursor-v1"
MAX_CURSOR_LEN = 2048


class CursorError(ValueError):
    """A cursor token was malformed, tampered with, or did not match the current query."""


@dataclass(frozen=True)
class CursorPosition:
    resource: str
    sort_hash: str
    filter_hash: str
    scope_hash: str
    keys: tuple[Any, ...]
    last_id: int


# ------------------------------------------------------------------ Pydantic v2 wire models
class _WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OwnerRef(_WireModel):
    id: int
    display_name: str
    email: str


class AssetOut(_WireModel):
    id: int
    asset_tag: str
    name: str
    category: str
    subtype: str | None = None
    company: str | None = None
    owner: OwnerRef | None = None
    owner_group: str | None = None
    classification: str | None = None
    criticality: int | None = None
    confidentiality: int | None = None
    integrity: int | None = None
    availability: int | None = None
    lifecycle_stage: str
    entered_stage_at: str | None = None
    days_in_stage: int | None = None
    merged_into: int | None = None
    location: str | None = None
    supplier: str | None = None
    purchase_date: str | None = None
    warranty_end: str | None = None
    support_end: str | None = None
    end_of_life: str | None = None
    next_review: str | None = None
    last_reviewed: str | None = None
    serial_number: str | None = None
    hostname: str | None = None
    manufacturer: str | None = None
    model: str | None = None
    os_name: str | None = None
    os_version: str | None = None
    source: str | None = None
    discovered: bool = False
    last_seen: str | None = None
    tags: list[str]
    custom: dict[str, Any]
    seen_by: dict[str, str | None]


class ContractOut(_WireModel):
    id: int
    name: str
    kind: str
    reference: str | None = None
    supplier: str | None = None
    owner: OwnerRef | None = None
    start_date: str | None = None
    end_date: str | None = None
    notice_days: int | None = None
    notice_by: str | None = None
    auto_renew: bool = False
    annual_cost: Any = None
    currency: str | None = None
    quantity: int | None = None
    status: str | None = None
    asset_ids: list[int]


class PersonOut(_WireModel):
    id: int
    display_name: str
    email: str
    department: str | None = None
    role: str | None = None
    is_active: bool
    is_leaver: bool
    entra_account_state: str | None = None
    entra_state_since: str | None = None
    last_sign_in_at: str | None = None
    created_at: str | None = None


class SuggestionOut(_WireModel):
    id: int
    tier: str
    rule_key: str
    rule_label: str
    severity: str
    status: str
    title: str
    rationale: str
    entity_type: str | None = None
    entity_id: int | None = None
    entity_label: str | None = None
    subject_key: str | None = None
    case_owner_id: int | None = None
    confidence: float | None = None
    snoozed_until: str | None = None
    resolved_by: str | None = None
    resolved_at: str | None = None
    dismiss_reason: str | None = None
    last_rechecked_at: str | None = None
    recheck_outcome: str | None = None
    auto_close_policy: str
    evidence_completeness: str
    feed_completeness_note: str
    created_at: str | None = None
    updated_at: str | None = None


class OffsetPage(_WireModel, Generic[T]):
    items: list[T]
    page: int
    limit: int
    total: int


class CursorPage(_WireModel, Generic[T]):
    items: list[T]
    limit: int
    next_cursor: str | None = None
    has_more: bool


# ------------------------------------------------------------------ HMAC-signed cursor helpers
def _derive_key(secret: str) -> bytes:
    if not secret:
        raise CursorError("Cursor signing secret is unavailable.")
    return hmac.new(secret.encode("utf-8"), CURSOR_DOMAIN, hashlib.sha256).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def sort_spec_hash(sort_spec: str) -> str:
    return hashlib.sha256(sort_spec.encode("utf-8")).hexdigest()[:16]


def caller_scope_hash(user: Any, scope: Any) -> str:
    """Bind a cursor tightly to the caller's identity, company, and active tag limit."""
    uid = getattr(user, "id", None)
    cid = getattr(scope, "company_id", None) if scope is not None else getattr(user, "company_id", None)
    tl = getattr(scope, "tag_limit", None) if scope is not None else None
    tag_list = sorted(tl) if tl is not None else None
    raw = json.dumps([uid, cid, tag_list], separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def filter_fingerprint(
    params: Any,
    *,
    exclude: tuple[str, ...] = ("cursor", "page", "limit"),
    normalized: dict[str, Any] | None = None,
) -> str:
    """Canonical hash of effective query filters excluding pagination controls."""
    if normalized is not None:
        canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:16]
    excluded = set(exclude)
    if hasattr(params, "multi_items"):
        pairs = sorted((str(k), str(v)) for k, v in params.multi_items() if str(k) not in excluded)
    elif isinstance(params, dict):
        pairs = []
        for k, v in params.items():
            ks = str(k)
            if ks in excluded:
                continue
            if isinstance(v, (list, tuple)):
                for item in v:
                    pairs.append((ks, str(item)))
            else:
                pairs.append((ks, str(v)))
        pairs.sort()
    else:
        pairs = []
    canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def encode_key_value(value: Any) -> Any:
    """Serialise one sort-key value into a JSON-safe scalar."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (int, float, bool, str)):
        return value
    return str(value)


def encode_cursor(
    secret: str,
    *,
    resource: str,
    sort_spec: str,
    filter_hash: str,
    scope_hash: str = "",
    keys: tuple[Any, ...] | list[Any],
    last_id: int,
) -> str:
    """Build an opaque HMAC-SHA256-signed cursor token."""
    payload = {
        "v": CURSOR_VERSION,
        "r": resource,
        "s": sort_spec_hash(sort_spec),
        "f": filter_hash,
        "sc": scope_hash,
        "k": [encode_key_value(v) for v in keys],
        "id": int(last_id),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=True).encode("utf-8")
    sig = hmac.new(_derive_key(secret), raw, hashlib.sha256).digest()
    return f"{_b64e(raw)}.{_b64e(sig)}"


def decode_cursor(
    secret: str,
    token: str,
    *,
    resource: str,
    sort_spec: str,
    filter_hash: str,
    scope_hash: str = "",
    expected_key_count: int,
) -> CursorPosition:
    """Verify HMAC signature, resource, sort_spec, filter fingerprint, and caller scope."""
    if not isinstance(token, str) or not token or len(token) > MAX_CURSOR_LEN or "." not in token:
        raise CursorError("Invalid cursor.")
    parts = token.split(".")
    if len(parts) != 2:
        raise CursorError("Invalid cursor.")
    raw_b64, sig_b64 = parts
    try:
        raw = _b64d(raw_b64)
        supplied_sig = _b64d(sig_b64)
    except Exception:
        raise CursorError("Invalid cursor.") from None
    expected_sig = hmac.new(_derive_key(secret), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(supplied_sig, expected_sig):
        raise CursorError("Invalid cursor signature.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        raise CursorError("Invalid cursor payload.") from None
    if not isinstance(data, dict):
        raise CursorError("Invalid cursor payload.")
    if data.get("v") != CURSOR_VERSION:
        raise CursorError("Unsupported cursor version.")
    if data.get("r") != resource:
        raise CursorError("Cursor does not match this endpoint.")
    if data.get("s") != sort_spec_hash(sort_spec):
        raise CursorError("Cursor does not match the current sort order.")
    if data.get("f") != filter_hash:
        raise CursorError("Cursor does not match the current filters.")
    if data.get("sc") != scope_hash:
        raise CursorError("Cursor does not match the current caller scope.")
    keys = data.get("k")
    last_id = data.get("id")
    if (
        not isinstance(keys, list)
        or len(keys) != expected_key_count
        or type(last_id) is not int
        or last_id <= 0
    ):
        raise CursorError("Invalid cursor position.")
    return CursorPosition(
        resource=resource,
        sort_hash=data["s"],
        filter_hash=data["f"],
        scope_hash=data["sc"],
        keys=tuple(keys),
        last_id=last_id,
    )


def cursor_secret(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    secret = getattr(settings, "secret_key", "") if settings is not None else ""
    if not secret:
        raise HTTPException(status_code=500, detail="Cursor signing key is not configured.")
    return str(secret)


def check_pagination_mode(request: Request) -> bool:
    """Return True if cursor pagination is active; raise 400 on repeated paging params or page+cursor."""
    for name in ("cursor", "page", "limit"):
        if len(request.query_params.getlist(name)) > 1:
            raise HTTPException(status_code=400, detail=f"Parameter '{name}' must not be repeated.")
    has_cursor = "cursor" in request.query_params
    has_page = "page" in request.query_params
    if has_cursor and has_page:
        raise HTTPException(status_code=400, detail="Parameters 'page' and 'cursor' cannot be used together.")
    return has_cursor


def refuse_repeated_params(request: Request) -> None:
    """Refuse any repeated single-value query parameter with HTTP 400."""
    seen: set[str] = set()
    for key in request.query_params.keys():
        if key in seen:
            continue
        seen.add(key)
        if len(request.query_params.getlist(key)) > 1:
            raise HTTPException(status_code=400, detail=f"Parameter '{key[:60]}' must not be repeated.")


def decode_request_cursor(
    request: Request,
    token: str | None,
    *,
    resource: str,
    sort_spec: str,
    expected_key_count: int,
    scope_hash: str = "",
    normalized_filters: dict[str, Any] | None = None,
    exclude: tuple[str, ...] = ("cursor", "page", "limit"),
) -> tuple[CursorPosition | None, str]:
    """Decode ``token`` (if non-empty) against the request's filter & caller-scope fingerprints."""
    f_hash = filter_fingerprint(request.query_params, exclude=exclude, normalized=normalized_filters)
    if not token:
        return None, f_hash
    try:
        pos = decode_cursor(
            cursor_secret(request),
            token,
            resource=resource,
            sort_spec=sort_spec,
            filter_hash=f_hash,
            scope_hash=scope_hash,
            expected_key_count=expected_key_count,
        )
    except CursorError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return pos, f_hash


def keyset_after_asc(col: Any, id_col: Any, last_val: Any, last_id: int) -> Any:
    """Deterministic keyset predicate for ``ORDER BY col ASC, id_col ASC`` (non-null col)."""
    return or_(col > last_val, and_(col == last_val, id_col > last_id))


def keyset_after_nullable_asc_nullslast(
    nullable_col: Any,
    tie_col: Any,
    id_col: Any,
    last_nullable_val: Any,
    last_tie_val: Any,
    last_id: int,
) -> Any:
    """Deterministic keyset predicate for ``ORDER BY nullable_col ASC NULLS LAST, tie_col ASC, id_col ASC``."""
    tie_after = or_(tie_col > last_tie_val, and_(tie_col == last_tie_val, id_col > last_id))
    if last_nullable_val is None:
        return and_(nullable_col.is_(None), tie_after)
    return or_(
        nullable_col > last_nullable_val,
        nullable_col.is_(None),
        and_(nullable_col == last_nullable_val, tie_after),
    )


def keyset_after_desc3(
    col1: Any,
    col2: Any,
    id_col: Any,
    val1: Any,
    val2: Any,
    last_id: int,
) -> Any:
    """Deterministic keyset predicate for ``ORDER BY col1 DESC, col2 DESC, id_col DESC``."""
    return or_(
        col1 < val1,
        and_(col1 == val1, col2 < val2),
        and_(col1 == val1, col2 == val2, id_col < last_id),
    )


def cursor_response(
    response: Response | None,
    items: list[dict[str, Any]],
    *,
    limit: int,
    next_cursor: str | None,
    has_more: bool,
) -> dict[str, Any]:
    if response is not None and next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
    return {
        "items": items,
        "limit": limit,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }
