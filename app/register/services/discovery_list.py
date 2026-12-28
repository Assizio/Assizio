"""Scoped, paged list of assets awaiting triage."""
from math import ceil

from app.models import Asset, User
from app.register.services import classification, evidence_lists as lists
from app.register.services.assets import like_pattern
from app.register.services.search_scope import scope_for
from app.templating import render

LABELS = {"name": "Name", "asset_tag": "Asset ID", "category": "Category", "source": "Source",
          "last_seen": "Last seen", "notes": "Notes"}
SIZE = 100


def page(request, db, user, page):
    params = lists.resolve(db, user, "discovery", request.query_params)
    reader = scope_for(user)
    query = db.query(Asset).filter(Asset.discovered.is_(True), Asset.company_id == user.company_id,
                                   reader.asset_clause(), lists.predicate(db, user, params))
    if params.get("q"):
        query = query.filter(Asset.name.ilike(like_pattern(params["q"].strip()), escape=chr(92)))
    total = query.count()
    pages = max(1, ceil(total / SIZE))
    try:
        number = min(pages, max(1, int(params.get("page", page))))
    except (ValueError, TypeError):
        number = 1
    assets = query.order_by(Asset.last_seen.desc().nullslast(), Asset.created_at.desc(), Asset.id.desc()).offset(
        (number-1)*SIZE).limit(SIZE).all()
    model = lists.model(db, user, "discovery", "/discovered", params, LABELS, total, required=("name",))
    users = db.query(User).filter(User.is_active.is_(True), User.company_id == user.company_id)
    return render(request, "discovered.html", nav="discovered", assets=assets, total=total,
                  page=number, pages=pages, controls=model, labels=LABELS,
                  prev_url=lists.page_url("/discovered", params, number-1) if number > 1 else None,
                  next_url=lists.page_url("/discovered", params, number+1) if number < pages else None,
                  users=users.order_by(User.display_name).all() if reader.allows("person") else [],
                  classification_choices=classification.choices(db))
