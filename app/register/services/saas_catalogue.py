"""Adapt permitted activity and SaaS evidence to the existing catalogue and export filters."""
from dataclasses import dataclass, replace

from fastapi import HTTPException
from sqlalchemy import select

from app.connectors.services import freshness, saas_evidence, saas_store, software_usage
from app.models import Asset
from app.register.services import software_query as query, supplier_policy as policy
from app.reporting.services.coverage_dates import stamp

EVIDENCE = {"configuration": "Configured", "assignment": "Assigned", "installation": "Installed",
            "network": "Network sighting", "activity": "Measured activity"}
AI = {"service": "AI service", "feature": "AI feature", "none": "No AI", "unknown": "Unknown"}
PURPOSES = {**policy.CONTEXTS, "unknown": "Unclassified"}
EXTRA = ("evidence_kind", "ai", "purpose", "tenant_id", "workspace_id")
COLUMNS = ("delivery", "tenant_id", "workspace_id", "ownership", "purpose", "decision", "kind", "confidence",
           "ai", "risk", "sanction", "metric", "unit", "value", "window_start", "window_end", "last_activity",
           "configured_name", "enabled", "assigned_users", "sso", "provider", "stream_id", "transactions",
           "upload_bytes", "download_bytes", "source_risk", "edition", "module", "publisher_ref",
           "subscribed_seats", "assigned_accounts", "channel", "feature_ref", "model_developer_ref")


@dataclass
class ActivityRow(query.Observation):
    detail: saas_evidence.OperatorEvidence


def validate(params, delivery):
    for name, choices in (("evidence_kind", EVIDENCE), ("ai", AI), ("purpose", PURPOSES)):
        if name in params and params[name] not in choices:
            raise HTTPException(400, "Choose a supported evidence filter.")
    versioned = params.get("version") or params.get("unknown_version")
    if delivery == "saas":
        if versioned or params.get("evidence_kind") == "installation" or "new" in params:
            raise HTTPException(400, "Cloud services do not have installation versions or standing rules.")
    elif ("tenant_id" in params or "workspace_id" in params or "ai" in params
          or (versioned and params.get("evidence_kind") not in (None, "installation"))):
        raise HTTPException(400, "Choose compatible delivery and evidence filters.")


def _matches(row, params):
    detail = getattr(row, "detail", None)
    for key in EXTRA:
        if key not in params:
            continue
        field = "kind" if key == "evidence_kind" else key
        value = getattr(detail, field, "installation" if field == "kind" else "unknown")
        if value != params[key]:
            return False
    return True


def products(db, scope, params, *, people=False, now=None, compact=False, memo=None, only=None):
    delivery, context = params.get("delivery", "installed"), params.get("context", "internal")
    validate(params, delivery)
    if not scope.allowed():
        return []
    if delivery == "saas":
        rows = tuple(saas_evidence.evidence(db, scope))
        profiles = policy.saas_profiles(db, scope, context, rows, history=False)
        products = {p.key: query.Product(p.key, p.title, profile.name, profile.key, profile.supplier_id,
                                        "application", p.outcome, p.explanation)
                    for profile in profiles.values() for p in profile.products}
    else:
        products = {p.key: p for p in query.products(db, scope, context, delivery, people=people, now=now,
                                                    unseen=params.get("tab") == "approved", compact=compact,
                                                    memo=memo, only=only)}
        rows = () if params.get("version") or params.get("unknown_version") else tuple(
            saas_store.load(db, scope, delivery).evidence(db, scope, delivery=delivery))
        if rows:
            # Activity has no version and cannot create an installation on another device.
            installed = {p.key: p.devices for p in products.values()}
            rows = tuple(replace(r, title=products[r.product].title) for r in rows
                         if r.asset_id in installed.get(r.product, ()))
    if rows:
        ids = {r.asset_id for r in rows if r.asset_id and r.product in products}
        assets = {a.id: a for a in db.execute(select(Asset.id, Asset.asset_tag, Asset.hostname).where(
            Asset.company_id == scope.company, Asset.id.in_(ids)))}
        states = {s.integration_id: s for s in freshness.for_scope(db, scope, now=now)}
        for row in rows:
            asset = assets.get(row.asset_id)
            if not asset or row.product not in products:
                continue
            source = states.get(row.integration_id)
            state = source.state if source else "unknown"
            if source and state == "current" and row.observed_at < source.cutoff:
                state = "delayed"
            products[row.product].rows.append(ActivityRow(asset.id, row.source, None, row.observed_at,
                row.imported_at or row.observed_at, state, asset.asset_tag, asset.hostname or "", None, None, row))
    items = list(products.values())
    if any(k in params for k in EXTRA):
        items = [replace(p, rows=matches) for p in items if (matches := [r for r in p.rows if _matches(r, params)])]
    return sorted(items, key=lambda p: (p.title.casefold(), p.publisher.casefold(), p.key))


def panel(product):
    rows = tuple(r.detail for r in product.rows if isinstance(r, ActivityRow))
    figures = software_usage.usage(rows)
    overlaps = frozenset((m.integration_id, m.record_id) for m in figures.measurements if m.overlaps)
    return software_usage.Report(rows, figures, frozenset(product.devices), overlaps)


def export_fields(row):
    if not isinstance(row, ActivityRow):
        return ["installed" if name == "delivery" else "installation" if name == "kind" else ""
                for name in COLUMNS]
    values = []
    for name in COLUMNS:
        value = getattr(row.detail, name, None)
        if value is not None and name in ("window_start", "window_end", "last_activity"):
            value = stamp(value)
        values.append(value if value is not None else "")
    return values
