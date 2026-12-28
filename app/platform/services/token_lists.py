"""Service identities and API token tables on the existing administration pages."""

from sqlalchemy import Date, case, cast, func, or_
from sqlalchemy.orm import defer, selectinload

from app.models import ApiToken, ServiceAccount, User, utcnow
from app.platform.services import admin_lists
from app.platform.services.access_reviews import review_company
from app.register.services.list_filters import Column, Field


def services(db, actor):
    # Legacy service accounts have no company. Never substitute the creator's company.
    company = review_company(db, actor, actor.company_id)
    return db.query(ServiceAccount).filter(ServiceAccount.company_id == company)


def service_page(db, actor, params):
    params, options = admin_lists.settings(db, actor, "admin_service_accounts", "/admin/service-accounts", params)
    live = (db.query(ApiToken.service_account_id.label("account_id"), func.count(ApiToken.id).label("total"))
            .filter(ApiToken.service_account_id.is_not(None), ApiToken.is_active.is_(True), ApiToken.expires_at > utcnow())
            .group_by(ApiToken.service_account_id).subquery())
    count = func.coalesce(live.c.total, 0)
    query = (services(db, actor).outerjoin(live, live.c.account_id == ServiceAccount.id)
             .add_columns(count).order_by(ServiceAccount.name, ServiceAccount.id))
    fields = [Field("name", "Name", "text", ServiceAccount.name),
              Field("description", "Description", "text", ServiceAccount.description),
              Field("role", "Role", "choice", ServiceAccount.role, (("viewer", "Viewer"), ("editor", "Editor"))),
              Field("tokens", "Live tokens", "number", count),
              Field("created", "Created", "date", cast(ServiceAccount.created_at, Date)),
              Field("active", "Status", "boolean", ServiceAccount.is_active)]
    columns = [Column(f.key, f.label, f.key == "name") for f in fields]
    columns.append(Column("review", "Access review"))
    rows, listing = admin_lists.page(query, "admin_service_accounts", "/admin/service-accounts", params,
                                      fields, columns, ServiceAccount.id, options=options)
    listing.update(admin_lists.ownership(db, actor, actor.company_id, "service", [a.id for a, _ in rows]))
    return dict(listing, accounts=[account for account, _ in rows],
                counts={account.id: n for account, n in rows})


def tokens(db, actor):
    company = review_company(db, actor, actor.company_id)
    service_ids = services(db, actor).with_entities(ServiceAccount.id)
    return db.query(ApiToken).filter(or_(
        ApiToken.created_by.in_(db.query(User.id).filter(User.company_id == company)),
        ApiToken.service_account_id.in_(service_ids)))


def token_page(db, actor, params, *, personal_only=False):
    params, options = admin_lists.settings(db, actor, "admin_tokens", "/admin/tokens", params)
    query = tokens(db, actor).options(defer(ApiToken.token_sha256), selectinload(ApiToken.creator),
                                      selectinload(ApiToken.service_account))
    if personal_only:
        query = query.filter(ApiToken.service_account_id.is_(None))
    status = case((ApiToken.is_active.is_(False), "revoked"),
                  (ApiToken.expires_at <= utcnow(), "expired"), else_="active")
    fields = [Field("name", "Name", "text", ApiToken.name),
              Field("expiry", "Expires", "date", cast(ApiToken.expires_at, Date)),
              Field("created", "Created", "date", cast(ApiToken.created_at, Date)),
              Field("last_used", "Last used", "date", cast(ApiToken.last_used_at, Date)),
              Field("status", "Status", "choice", status,
                    (("active", "Active"), ("expired", "Expired"), ("revoked", "Revoked")))]
    columns = [Column(f.key, f.label, f.key == "name") for f in fields]
    columns[1:1] = [Column("permissions", "Permissions"), Column("owner", "Owner")]
    columns.append(Column("actions", "Actions", True))
    rows, listing = admin_lists.page(query.order_by(ApiToken.created_at.desc(), ApiToken.id.desc()),
                                      "admin_tokens", "/admin/tokens", params, fields, columns, ApiToken.id,
                                      options=options)
    return dict(listing, tokens=rows)
