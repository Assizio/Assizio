"""Administrative detail for one integration or assistant grant (#572). No external calls."""

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import case, select

from app.connectors import registry
from app.constants import OUTBOUND_KINDS
from app.models import Collector, Integration, User
from app.platform.services.access_reviews import Subject, review_company


def integration_subject(db, actor: User, company_id: int, integration_id: int) -> Subject:
    """Report configured capabilities. A run time is evidence of an attempt, not successful use."""
    company = review_company(db, actor, company_id)
    has_secret = case((Integration.collector_id.is_not(None), Integration.collector_secrets.is_not(None)),
                      else_=Integration.secrets_encrypted.is_not(None))
    row = db.execute(select(Integration.id, Integration.name, Integration.kind, Integration.settings,
                            Integration.enabled, Integration.last_run_at, Integration.collector_id,
                            has_secret.label("configured"))
                     .where(Integration.company_id == company, Integration.id == integration_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Connection not found.")
    assigned = row.collector_id is not None
    available = assigned and db.scalar(select(Collector.id).where(
        Collector.id == row.collector_id, Collector.company_id == company, Collector.status == "active")) is not None
    if row.kind == "darktrace":
        settings = row.settings if isinstance(row.settings, dict) else {}
        active = bool(row.enabled and available and row.configured and settings.get("transport") == "darktrace-api-v1"
                      and str(settings.get("base_url") or "").strip().lower().startswith("https://"))
        rights = ("Read-only Darktrace API via the assigned collector",) if active else ()
        return Subject("integration", row.id, company, row.name, active, rights, row.last_run_at, usage_known=False)
    manifest = registry.capabilities(row.kind)
    active = (not assigned or available) and registry.is_active(row.kind, row.settings, row.enabled, row.configured, manifest)
    rights = tuple(sorted(manifest.provided(row.settings))) if active else ()
    return Subject("integration", row.id, company, row.name, active, rights, row.last_run_at,
                   usage_known=row.kind not in OUTBOUND_KINDS and bool(manifest.provides))


def assistant_subject(db, app, actor: User, company_id: int, grant_id: int, now: datetime) -> Subject:
    """Use the granting person's permissions. Never treat configured change tools as blanket consent."""
    from app.platform import extensions

    fn = extensions.load().capability("ai.assistant_subject")
    if fn is None:
        raise HTTPException(404, "Connection not found.")
    return fn(db, app, actor, company_id, grant_id, now)
