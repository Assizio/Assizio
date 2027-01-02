"""The connection tables share one list. Connector set-up tiles are independent of search results."""

from sqlalchemy import Date, and_, cast, func, literal, select
from sqlalchemy.orm import defer

from app.constants import SYNC_CONNECTOR_KINDS
from app.connectors.base import retire_missing
from app.connectors.services import source_presence
from app.models import AccessReview, Asset, Company, Integration, IntegrationRun, User, today_utc, utcnow
from app.platform.services import admin_lists
from app.platform.services.access_reviews import cell_status, review_company
from app.register.services.list_filters import Column, Field


def listing(db, actor, params, availability):
    params, options = admin_lists.settings(db, actor, "admin_integrations", "/integrations", params)
    company = review_company(db, actor, params.get("company_id", actor.company_id))
    # The existing Owner settings overview spans companies. Reviews always select one company.
    selected = None if actor.is_owner and "company_id" not in params else company
    from app.connectors import registry
    from app.platform.services import access

    # A downgrade retains settings. Apply the detail page's read boundary before counts and paging.
    readable = [kind for kind in SYNC_CONNECTOR_KINDS if availability.get(kind)]
    query = db.query(Integration).filter(Integration.kind.in_(readable))
    # A snapshot links sensitive secondary evidence to the connection's own company.
    company_bound = tuple(kind for kind in SYNC_CONNECTOR_KINDS if registry.snapshot_attr(kind))
    if company_bound:
        where = Integration.kind.not_in(company_bound)
        if actor.role == "admin" and access.current(db) is None:
            where = where | (Integration.company_id == actor.company_id)
        query = query.filter(where)
    if selected is not None:
        query = query.filter(Integration.company_id == selected)
    first = dict(query.with_entities(Integration.kind, func.min(Integration.id)).group_by(Integration.kind).all())
    query = query.join(Company, Company.id == Integration.company_id).options(
        defer(Integration.secrets_encrypted), defer(Integration.collector_secrets), defer(Integration.settings))
    fields = [Field("name", "Connection", "text", Integration.name),
              Field("kind", "Source", "text", Integration.kind),
              Field("enabled", "Status", "boolean", Integration.enabled),
              Field("last_run", "Last sync", "date", cast(Integration.last_run_at, Date))]
    columns = [Column("name", "Connection", True)]
    multiple = db.query(Company.id).offset(1).first() is not None
    if selected is None and multiple:
        fields.append(Field("company", "Company", "text", Company.name))
        columns.append(Column("company", "Company"))
    else:
        columns.append(Column("review", "Access review"))
    columns.extend([Column("enabled", "Status"), Column("last_run", "Last sync"), Column("actions", "Actions", True)])
    # Stream the filtered list through the pager's validity check. The counts and
    # the page use the same review as the badge, including missing or inactive owners.
    show_reviews = selected is not None or not multiple
    due_only = show_reviews and params.get("review") == "due"
    today = today_utc()
    summary = dict(total=0, healthy=0, due=0)
    if show_reviews:
        query = (query.outerjoin(AccessReview, and_(
            AccessReview.company_id == company, AccessReview.kind == "integration",
            AccessReview.subject_id == Integration.id))
            .outerjoin(User, and_(User.id == AccessReview.owner_id, User.company_id == company, User.is_active))
            .add_columns(AccessReview, User.display_name))

    def include(item):
        row, review, owner = item if show_reviews else (item, None, None)
        due = show_reviews and cell_status(review, owner, today, "integration")[0] == "warn"
        summary["total"] += 1
        healthy = row.last_status == "ok" if row.kind in company_bound else row.last_status not in ("error", "partial")
        summary["healthy"] += int(row.enabled and healthy)
        summary["due"] += int(due)
        return due or not due_only

    rows, context = admin_lists.page(query.order_by(Integration.kind, Integration.id), "admin_integrations",
                                      "/integrations", params, fields, columns, Integration.id, valid=include,
                                      legacy=("company_id", "review"), options=options)
    if context["controls"].get("error"):
        summary = dict(total=0, healthy=0, due=0)
    context.update(summary=summary, due_only=due_only, can_filter=show_reviews)
    if show_reviews:
        context.update(reviews={row.id: (review, owner) for row, review, owner in rows},
                       review_kind="integration", review_company=company, review_today=today)
        rows = [row for row, _, _ in rows]
    return rows, context, first, selected


def runs(db, actor, path, params, connection, limit):
    """Filter the existing recent history of the selected connection only."""
    key = "admin_integration_runs"
    params, options = admin_lists.settings(db, actor, key, path, params)
    directory = connection.kind in ("okta", "google_workspace")
    run = IntegrationRun
    latest = (select(run.id).where(run.integration_id == connection.id)
              .order_by(run.id.desc()).limit(limit))
    query = db.query(run).filter(run.id.in_(latest)).order_by(run.id.desc())
    fields = [
        Field("started", "Started", "date", cast(run.started_at, Date)),
        Field("finished", "Finished", "date", cast(run.finished_at, Date)),
        Field("status", "Status", "choice", run.status,
              (("ok", "OK"), ("error", "Error"), ("running", "Running"), ("partial", "Partial"))),
        Field("fetched", "Devices fetched" if directory else "Fetched", "number", run.fetched),
        Field("created", "Devices created" if directory else "Created", "number", run.created),
        Field("updated", "Devices updated" if directory else "Updated", "number", run.updated),
        Field("error", "Summary or warnings" if directory else "Error or warnings", "text", run.error),
    ]
    columns = [Column(f.key, f.label, f.key == "started") for f in fields]
    columns.insert(2, Column("duration", "Duration"))
    return admin_lists.page(query, key, path, params, fields, columns, run.id, size=limit, options=options)


def observed(db, actor, params):
    key, path = "admin_observed_connections", "/admin/observed-connections"
    company = review_company(db, actor, actor.company_id)
    params, options = admin_lists.settings(db, actor, key, path, params)
    query = db.query(Integration.name, Integration.id, Integration.settings).filter(
        Integration.kind == "defender", Integration.company_id == company)
    enabled = func.coalesce(Integration.settings["observe_connections"].as_string() == "yes", False)
    fields = [Field("name", "Connection", "text", Integration.name),
              Field("on", "Observing", "boolean", enabled)]
    columns = [Column("name", "Connection", True), Column("on", "Observing"), Column("run", "Last run")]
    return admin_lists.page(query.order_by(Integration.name, Integration.id), key, path, params,
                            fields, columns, Integration.id, legacy=("company_id",), options=options)


def missing(db, actor, params, kind, grace, integration_id, settings):
    from app.register.services.asset_fields import fields_for
    from app.register.services.search_scope import scope_for

    key, path = f"missing_{kind}", f"/integrations/{kind}/missing"
    params, options = admin_lists.settings(db, actor, key, path, params)
    now = utcnow()
    query, seen = source_presence.missing_query(db, kind, grace, now, integration_id)
    scope = scope_for(actor)
    query = scope.restrict("asset", query.filter(Asset.company_id == actor.company_id))
    fields = [f for f in fields_for(db, scope) if f.key in {"asset_tag", "name", "tags", "stage", "category"}]
    fields.extend([Field("seen", "Last reported", "date", cast(seen, Date)),
                   Field("days", "Days missing", "number", func.floor(func.extract("epoch", literal(now) - seen) / 86400))])
    columns = [Column("asset_tag", "Tag", True), Column("name", "Name"), Column("category", "Category"),
               Column("seen", "Last reported"), Column("days", "Days missing"), Column("stage", "Lifecycle stage")]
    if retire_missing(settings):
        columns.append(Column("retire", "Retired from"))
    rows, listing = admin_lists.page(
        query, key, path, params, fields, columns, Asset.id, options=options, legacy=("integration_id",),
    )
    return [source_presence.MissingMachine(asset, last, (now - last).days) for asset, last in rows], listing
