"""Core My items Action Hub (#637, DDR-038): extensible, staff-safe personal action queues and recent activity.

Assizio Core stays completely independent of commercial extensions: optional packages under ``ee/``
contribute role-appropriate, staff-safe personal action queues via ``Extension.my_items_providers``.
Every extension queue is gated fail-closed on ``entitlements.can_read(spec.entitlement)`` (with POST
action buttons additionally requiring ``can_write``), all rendered URLs are strictly validated as
control-char-free same-origin relative paths, and ``staff`` users never receive deep links into the
register.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.models import Asset, AssetCheckout, AssetConfirmation, AssetMove, User
from app.platform import extensions
from app.platform.services import entitlements as ent_service
from app.register.services.search_scope import own_items_clause, scope_for

MY_ITEMS_TABS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("actions", "Needs action"),
    ("assets", "My assets & loans"),
    ("recent", "Recent activity"),
)
VALID_TABS = frozenset(key for key, _ in MY_ITEMS_TABS)
MAX_REL_PATH_LEN = 512


def _safe_rel_path(url: str | None) -> str | None:
    """Permit only same-origin relative paths free of control chars, whitespace, or scheme/netloc."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or len(cleaned) > MAX_REL_PATH_LEN:
        return None
    if not cleaned.startswith("/") or cleaned.startswith(("//", "/\\")):
        return None
    if any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" or ch.isspace() for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return None
    return cleaned


def _safe_item_href(url: str | None, user: User, entitlements: Any) -> str | None:
    """Enforce DDR-038 Staff-Safe Card Contract & entitlement path gating on extension deep links."""
    if user.role == "staff":
        return None
    safe = _safe_rel_path(url)
    if not safe:
        return None
    if entitlements is not None and isinstance(entitlements, ent_service.EntitlementState):
        if not ent_service.path_allowed(entitlements, safe.partition("?")[0]):
            return None
    return safe


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


@dataclass(frozen=True)
class ActionButton:
    label: str
    action_url: str
    aria_label: str
    style: str = "primary"  # "primary", "secondary", or "danger"
    confirm_text: str | None = None
    fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ActionItem:
    item_id: str
    title: str
    subtitle: str = ""
    kind_badge: str = ""
    meta_line: str = ""
    tone: str = "warn"  # "bad" | "warn" | "info" | "ok" | "muted"
    href: str | None = None  # ONLY set when viewer holds permission to open target
    buttons: tuple[ActionButton, ...] = ()
    status_badge: str = ""
    status_badge_tone: str = "muted"
    diff_field: str = ""
    diff_before: str = ""
    diff_after: str = ""
    warning_text: str = ""


@dataclass(frozen=True)
class ActionQueue:
    key: str
    title: str
    badge_text: str
    badge_tone: str = "warn"
    purpose: str = ""
    items: tuple[ActionItem, ...] = ()
    total: int | None = None  # Count before a provider caps its visible slice.


@dataclass(frozen=True)
class RecentActivityItem:
    at: datetime
    kind_label: str
    summary: str
    outcome_label: str
    outcome_tone: str = "ok"
    href: str | None = None


def _sanitize_queue(
    queue: ActionQueue,
    user: User,
    entitlements: Any,
    *,
    can_write: bool,
) -> ActionQueue | None:
    """Validate URLs, enforce staff-safe links, strip duplicate CSRF keys & gate POSTs on write access."""
    if not queue.items:
        return None
    safe_items: list[ActionItem] = []
    for item in queue.items:
        safe_buttons: list[ActionButton] = []
        if can_write:
            for btn in item.buttons:
                safe_action = _safe_rel_path(btn.action_url)
                if not safe_action:
                    continue
                safe_fields = tuple(
                    (str(k), str(v))
                    for k, v in btn.fields
                    if str(k).strip().lower() != "csrf_token"
                )
                safe_buttons.append(
                    ActionButton(
                        label=btn.label,
                        action_url=safe_action,
                        aria_label=btn.aria_label,
                        style=btn.style if btn.style in {"primary", "secondary", "danger"} else "primary",
                        confirm_text=btn.confirm_text,
                        fields=safe_fields,
                    )
                )
        safe_items.append(
            ActionItem(
                item_id=item.item_id,
                title=item.title,
                subtitle=item.subtitle,
                kind_badge=item.kind_badge,
                meta_line=item.meta_line,
                tone=item.tone if item.tone in {"bad", "warn", "info", "ok", "muted"} else "warn",
                href=_safe_item_href(item.href, user, entitlements),
                buttons=tuple(safe_buttons),
                status_badge=item.status_badge,
                status_badge_tone=item.status_badge_tone if item.status_badge_tone in {"bad", "warn", "info", "ok", "muted"} else "muted",
                diff_field=item.diff_field,
                diff_before=item.diff_before,
                diff_after=item.diff_after,
                warning_text=item.warning_text,
            )
        )
    return ActionQueue(
        key=queue.key,
        title=queue.title,
        badge_text=queue.badge_text,
        badge_tone=queue.badge_tone if queue.badge_tone in {"bad", "warn", "info", "ok", "muted"} else "warn",
        purpose=queue.purpose,
        items=tuple(safe_items),
        total=queue.total if type(queue.total) is int and queue.total >= len(safe_items) else None,
    )


def collect_extension_queues(db: Session, user: User, entitlements: Any) -> list[ActionQueue]:
    """Collect pending personal action queues from entitled extensions in bounded queries."""
    queues: list[ActionQueue] = []
    for spec in extensions.load().my_items_providers():
        if spec.entitlement and (entitlements is None or not entitlements.can_read(spec.entitlement)):
            continue
        can_write = (not spec.entitlement) or bool(entitlements is not None and entitlements.can_write(spec.entitlement))
        result = spec.provider(db, user, kind="pending")
        if not result:
            continue
        for raw_q in result:
            if isinstance(raw_q, ActionQueue):
                sanitized = _sanitize_queue(raw_q, user, entitlements, can_write=can_write)
                if sanitized is not None:
                    queues.append(sanitized)
    return queues


def recent_activity(
    db: Session,
    user: User,
    entitlements: Any,
    *,
    can_view_assets: bool,
    limit: int = 25,
) -> list[RecentActivityItem]:
    """Return the signed-in person's recent completed actions across Core & entitled extensions.

    Called only when the ``recent`` tab is active so the default My items load incurs zero extra SQL.
    Strictly applies ``scope_for(user).asset_clause()`` and ``own_items_clause(user.id)`` for ``staff``
    so demoted editors, email reuse, and tag-limited sessions can never leak out-of-scope assets.
    """
    scope = scope_for(user)
    asset_clause = scope.asset_clause()
    allow_asset_links = can_view_assets and user.role != "staff"
    items: list[RecentActivityItem] = []

    confirmations_q = (
        db.query(AssetConfirmation, Asset)
        .join(Asset, AssetConfirmation.asset_id == Asset.id)
        .filter(
            Asset.company_id == user.company_id,
            asset_clause,
            AssetConfirmation.user_id == user.id,
        )
    )
    if not allow_asset_links:
        confirmations_q = confirmations_q.filter(
            AssetConfirmation.kind == "owner",
            own_items_clause(user.id, checkouts=True),
        )
    for conf, asset in (
        confirmations_q
        .order_by(AssetConfirmation.confirmed_at.desc(), AssetConfirmation.id.desc())
        .limit(limit)
        .all()
    ):
        items.append(
            RecentActivityItem(
                at=_naive_utc(conf.confirmed_at),
                kind_label="Owner confirmation",
                summary=f"{asset.asset_tag} · {asset.name}",
                outcome_label="Confirmed",
                outcome_tone="ok",
                href=f"/assets/{asset.id}" if allow_asset_links else None,
            )
        )

    accepted = (
        db.query(AssetCheckout, Asset)
        .join(Asset, AssetCheckout.asset_id == Asset.id)
        .filter(
            Asset.company_id == user.company_id,
            asset_clause,
            AssetCheckout.user_id == user.id,
            AssetCheckout.accepted_at.isnot(None),
        )
        .order_by(AssetCheckout.accepted_at.desc(), AssetCheckout.id.desc())
        .limit(limit)
        .all()
    )
    for chk, asset in accepted:
        if chk.accepted_at is None:
            continue
        items.append(
            RecentActivityItem(
                at=_naive_utc(chk.accepted_at),
                kind_label="Device checkout",
                summary=f"{asset.asset_tag} · {asset.name}",
                outcome_label="Accepted",
                outcome_tone="ok",
                href=f"/assets/{asset.id}" if allow_asset_links else None,
            )
        )

    received_q = (
        db.query(AssetMove, Asset)
        .join(Asset, AssetMove.asset_id == Asset.id)
        .filter(
            Asset.company_id == user.company_id,
            asset_clause,
            AssetMove.status == "received",
            AssetMove.to_user_id == user.id,
            AssetMove.received_at.isnot(None),
        )
    )
    if not allow_asset_links:
        received_q = received_q.filter(own_items_clause(user.id, checkouts=True))
    for mv, asset in (
        received_q
        .order_by(AssetMove.received_at.desc(), AssetMove.id.desc())
        .limit(limit)
        .all()
    ):
        if mv.received_at is None:
            continue
        items.append(
            RecentActivityItem(
                at=_naive_utc(mv.received_at),
                kind_label="Delivery receipt",
                summary=f"{asset.asset_tag} · {asset.name}",
                outcome_label="Received",
                outcome_tone="ok",
                href=f"/assets/{asset.id}" if allow_asset_links else None,
            )
        )

    for spec in extensions.load().my_items_providers():
        if spec.entitlement and (entitlements is None or not entitlements.can_read(spec.entitlement)):
            continue
        extra = spec.provider(db, user, kind="recent")
        if not extra:
            continue
        for entry in extra:
            if isinstance(entry, RecentActivityItem):
                items.append(
                    RecentActivityItem(
                        at=_naive_utc(entry.at),
                        kind_label=entry.kind_label,
                        summary=entry.summary,
                        outcome_label=entry.outcome_label,
                        outcome_tone=entry.outcome_tone if entry.outcome_tone in {"bad", "warn", "info", "ok", "muted"} else "ok",
                        href=_safe_item_href(entry.href, user, entitlements),
                    )
                )

    items.sort(key=lambda e: e.at, reverse=True)
    return items[:limit]
