"""Admin and support lists. Apply shared conditions to the caller's authorised query before paging."""

from urllib.parse import urlencode

from sqlalchemy import Date, and_, case, cast
from sqlalchemy.orm import selectinload
from starlette.datastructures import QueryParams

from app.constants import ROLE_NAMES
from app.models import AccessReview, AuditEvent, ProblemReport, SignInAccount, User, today_utc
from app.platform.services import problem_reports as reports
from app.platform.services.access_reviews import review_company
from app.register.services import list_filters as filters
from app.register.services.list_filters import Column, Field


def ownership(db, actor, company, kind, ids):
    """Only attach responsibility for the selected company and permitted rows on this page."""
    review_company(db, actor, company)
    rows = (db.query(AccessReview, User.display_name)
            .outerjoin(User, and_(AccessReview.owner_id == User.id, User.company_id == company, User.is_active))
            .filter(AccessReview.company_id == company, AccessReview.kind == kind, AccessReview.subject_id.in_(ids)))
    return dict(reviews={row.subject_id: (row, owner) for row, owner in rows},
                review_kind=kind, review_company=company, review_today=today_utc())


def settings(db, user, key, path, params):
    from app.register.services import list_views

    resolved = list_views.resolve(db, user, key, params)
    return resolved, dict(list_views.options(db, user, key, path), all_url=path + "?all=1")


def page(query, key, path, params, fields, columns, identity, *, legacy=(), size=100, options=None, valid=None,
         export=False, defaults=None):
    """Use the same permitted field list for quick search, grouped filters and sorting."""
    keys = ("q", "expr", "columns", "sort", "dir", "page", *legacy)
    params = QueryParams([(k, v) for k, v in params.multi_items() if k in keys])
    defaults = [c.key for c in columns] if defaults is None else defaults
    raw = params.get("page", "1")
    wanted = max(1, int(raw)) if raw.isascii() and raw.isdecimal() and len(raw) <= 10 else 1
    rows = []
    try:
        if any(len(params.getlist(k)) > 1 for k in keys):
            raise filters.FilterError("Supply each list setting once.")
        query = query.filter(filters.predicate(filters.parse(params, fields), fields))
        q = params.get("q", "").strip()
        if q:
            search = {"v": 1, "root": {"match": "any", "children": [
                {"field": f.key, "op": "contains", "values": [q]} for f in fields if f.kind == "text"
            ]}}
            query = query.filter(filters.predicate(search, fields))
        if "sort" in params or "dir" in params:
            field = next((f for f in fields if f.key == params.get("sort")), None)
            direction = params.get("dir", "asc")
            if field is None or field.column is None or direction not in ("asc", "desc"):
                raise filters.FilterError("Choose an available sort field and direction.")
            order = field.column.desc() if direction == "desc" else field.column.asc()
            query = query.order_by(None).order_by(order.nullslast(), identity)
        if valid is None:
            total = query.order_by(None).count()
        else:
            total = 0
            for item in query.yield_per(size):
                if valid(item):
                    if not export and total < wanted * size:
                        if total % size == 0:
                            rows = []
                        rows.append(item)
                    total += 1
        model = filters.controls(key, path, params, fields, columns, defaults, total, **(options or {}))
    except filters.FilterError as error:
        model = dict(key=key, action=path, all_url=path + "?all=1", count=0, error=str(error), selected=[])
        rows = []
        total = 0
    pages = max(1, (total + size - 1) // size)
    number = min(pages, wanted)

    def link(n):
        return path + "?" + urlencode({**params, "page": n})

    labels = {c.key: c.label for c in columns}
    context = dict(controls=model, labels=labels, total=total, page=number, pages=pages,
                   prev_url=link(number - 1) if number > 1 else None,
                   next_url=link(number + 1) if number < pages else None)
    if total and export:
        rows = (item for item in query.yield_per(size) if valid(item)) if valid is not None else query.yield_per(size)
    elif total and valid is None:
        rows = query.offset((number - 1) * size).limit(size).all()
    return rows, context


def audit_page(query, params, options):
    fields = [Field("at", "When", "date", cast(AuditEvent.at, Date)),
              Field("actor", "Actor", "text", AuditEvent.actor),
              Field("action", "Action", "text", AuditEvent.action),
              Field("entity", "Entity", "text", AuditEvent.entity_type),
              Field("summary", "Summary", "text", AuditEvent.summary)]
    columns = [Column(f.key, f.label, f.key == "at") for f in fields] + [Column("changes", "Changes")]
    return page(query, "audit", "/audit", params, fields, columns, AuditEvent.id,
                legacy=("entity_type", "actor", "action", "from", "to"), options=options)


def report_page(db, params, *, support, user=None):
    options = {}
    if not support:
        params, options = settings(db, user, "admin_problem_reports", "/admin/problem-reports", params)
    kind = params.get("kind", "")
    query = db.query(ProblemReport).order_by(ProblemReport.created_at.desc(), ProblemReport.id.desc())
    if kind in reports.KINDS:
        query = query.filter(ProblemReport.kind == kind)
    fields = [Field("kind", "Report", "choice", ProblemReport.kind, tuple(reports.KIND_LABELS.items())),
              Field("status", "Status", "choice", ProblemReport.status, tuple(reports.STATUS_LABELS.items())),
              Field("name", "From", "text", ProblemReport.reporter_name),
              Field("sent", "Sent", "date", cast(ProblemReport.created_at, Date)),
              Field("path", "Page", "text", ProblemReport.page_path)]
    if support:
        key, path = "support_reports", "/support/reports"
        fields.append(Field("notice", "Notice", "choice", ProblemReport.delivery_state,
                            (("sent", "Sent"), ("pending", "Waiting"), ("not_set", "Kept here"))))
        columns = [Column(f.key, f.label, f.key == "kind") for f in fields]
    else:
        key, path = "admin_problem_reports", "/admin/problem-reports"
        fields.append(Field("title", "Title", "text", ProblemReport.title))
        query = query.options(selectinload(ProblemReport.replies))
        columns = []  # The administrator reads conversation cards, the support operator sees a table.
    rows, context = page(query, key, path, params, fields, columns, ProblemReport.id, legacy=("kind",), options=options)
    return dict(context, reports=rows, kind=kind if kind in reports.KINDS else "")


def accounts(db, actor, params, staff, query):
    key = "admin_end_users" if staff else "admin_users"
    path = "/admin/users/end-users" if staff else "/admin/users"
    params, options = settings(db, actor, key, path, params)
    company = review_company(db, actor, params.get("company_id", actor.company_id))
    query = query.filter(User.company_id == company)
    role = case((SignInAccount.is_owner.is_(True), "owner"), else_=SignInAccount.role)
    choices = [("staff", "Staff")] if staff else [
        (k, v) for k, v in ROLE_NAMES.items() if k != "staff"] + [("owner", "Owner")]
    fields = [Field("name", "Name", "text", User.display_name),
              Field("email", "Email", "text", User.email),
              Field("role", "Role", "choice", role, choices),
              Field("active", "Active", "boolean", User.is_active),
              Field("local", "Local sign-in", "boolean", SignInAccount.password_hash.is_not(None)),
              Field("microsoft", "Microsoft", "boolean", SignInAccount.entra_object_id.is_not(None)),
              Field("last_used", "Last sign-in", "date", cast(SignInAccount.last_sign_in_at, Date))]
    if not staff:
        fields.append(Field("emergency", "Break-glass", "boolean", SignInAccount.is_break_glass))
    columns = [Column(f.key, f.label, f.key == "name") for f in fields]
    columns.extend([Column("locked", "Locked"), Column("state", "Entra account"), Column("actions", "Actions", True)])
    # DDR-020: the usual columns fit at 1440 px; the rest stay under Columns.
    defaults = ["name", "role", "last_used", "state", "actions"]
    rows, listing = page(query.order_by(User.display_name, User.id), key, path, params, fields, columns, User.id,
                         legacy=("company_id",), options=options, defaults=defaults)
    listing["review_company"] = company
    return rows, listing
