"""Home's live suggestion counts and priority preview. The full list remains the reference."""
from datetime import timedelta
from heapq import nsmallest

from sqlalchemy import Date, String, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on

from app import constants
from app.collaboration.services import suggestions as checks
from app.models import Asset, SuggestionDismissal, utcnow
from app.platform.services import access


def _due_checks(today, now, limits):
    """Check, effective date, fingerprint field, eligibility and full detail reader."""
    warranty = Asset.warranty_end
    yield ("warranty", warranty, "warranty_end",
           and_(Asset.category == "hardware",
                warranty.between(today - timedelta(days=checks.WARRANTY_ENDED_DAYS),
                                 today + timedelta(days=limits["warranty"]))),
           checks._warranty, today)
    yield ("unseen", cast(Asset.last_seen, Date), "last_seen",
           Asset.last_seen < now - timedelta(days=limits["unseen"]), checks._unseen, now)
    support = func.coalesce(Asset.support_end, Asset.end_of_life)
    yield ("end_of_support", support, case((Asset.support_end.is_not(None), "support_end"), else_="end_of_life"),
           support <= today + timedelta(days=limits["end_of_support"]), checks._end_of_support, today)


def _preview(db, today, tags, limit, check, due, field, eligible):
    """Apply the latest dismissal before counting. Include the last day's ties for Python's exact name order."""
    d = SuggestionDismissal
    latest = (select(d.asset_id, d.until, d.fingerprint)
              .where(d.check_key == check, d.asset_id.is_not(None))
              .ext(distinct_on(d.asset_id)).order_by(d.asset_id, d.dismissed_at.desc(), d.id.desc()).subquery())
    fingerprint = cast(field, String) + "=" + func.to_char(due, "YYYY-MM-DD")
    query = (select(Asset.id, Asset.asset_tag, Asset.name, due.label("due"), func.count().over().label("total"))
             .outerjoin(latest, latest.c.asset_id == Asset.id)
             .where(Asset.lifecycle_stage.not_in(constants.INACTIVE_STAGES), eligible,
                    or_(latest.c.asset_id.is_(None), latest.c.until <= today,
                        and_(latest.c.until.is_(None), latest.c.fingerprint != fingerprint))))
    if tags is not None:
        query = query.where(access.asset_clause(tags))
    # An entire import can share one date. Stream even that case, retaining at most 'limit' candidates.
    query = query.order_by(due).fetch(limit, with_ties=True).execution_options(yield_per=256)
    with db.execute(query) as rows:
        top = nsmallest(limit, rows, key=lambda r: (r.due, checks._asset_name(r).lower()))
    return (top[0].total if top else 0), {row.id for row in top}


def preview(db, user, today, limit, *, now=None):
    """Return counts in check order and up to limit fully described live suggestions."""
    now = now or utcnow()
    limits = checks.thresholds(db)
    assets = checks.can_view(db, user, "asset")
    identity = not db.info.get("work_filter_active") and checks.can_view(db, user, checks.IDENTITY_KIND)
    installed, tags = access.installed_for(db, user)
    if not installed:
        tags = access.limit_for(db, user)
    if tags == frozenset() or not (assets or identity):
        return checks.counts([]), []
    # Preserve the joint holder, checkout and directory evidence rules of the full list.
    with access.unlimited(db):
        found = checks._leaver(db, today) if assets else []
        if identity:
            found += checks._identity(db, now, limits["dormant_admin"])
    if tags is not None:
        visible = access.visible_among(db, tags, [s.record_id for s in found if s.kind == "asset"])
        found = [s for s in found if s.kind != "asset" or s.record_id in visible]
    found = checks._identity_for(db, user, found)
    checks._dismissals(db, found)
    found = [s for s in found if not checks.is_dismissed(s, today)]
    totals = checks.counts(found)
    if assets:
        for key, due, field, eligible, reader, at in _due_checks(today, now, limits):
            totals[key], ids = _preview(db, today, tags, limit, key, due, field, eligible)
            if ids:
                found.extend(reader(db, at, limits[key], ids))
    return totals, nsmallest(limit, found, key=checks._order)
