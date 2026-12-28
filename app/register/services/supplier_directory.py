"""Web adapter for shared suppliers and company-specific software portfolios."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import HTTPException
from sqlalchemy import select

from app.connectors.services.software_catalogue import Scope
from app.ids import parse_id
from app.models import Asset, Company, Supplier, User
from app.platform.services import access, permissions
from app.register.services import supplier_policy as policy


DEVICE_PAGE = 100  # affected devices to a page on a supplier


def _can_switch(user, unrestricted):
    return unrestricted and user.role == "admin" and user.is_owner is True


def _positive_id(value):
    token = str(value)
    if not token.isascii() or not token.isdecimal() or len(token) > 10 or not 0 < int(token) <= 2147483647:
        raise HTTPException(400, "Choose a valid record.")
    return int(value)


def scope_for_user(db, user, company_id, *, require_supplier=True) -> Scope:
    """Only the signed-in register user and their installed grants can supply a web scope."""
    if not isinstance(user, User) or not user.is_active or (require_supplier and not permissions.can(db, user, "suppliers")):
        raise HTTPException(403, "Supplier access required.")
    installed, tags = access.installed_for(db, user)
    if not installed or tags != access.current(db):
        raise HTTPException(403, "Access limits unavailable.")
    company = _positive_id(company_id)
    unrestricted = tags is None
    if company != user.company_id and not _can_switch(user, unrestricted):
        raise HTTPException(403, "Choose your own company.")
    if db.get(Company, company) is None:
        raise HTTPException(404, "Company not found.")
    read = permissions.can(db, user, "assets")
    return Scope(company=company, read=read, unrestricted=unrestricted,
                 tags=frozenset() if unrestricted else tags,
                 review=read and unrestricted and permissions.can(db, user, "suppliers", "edit"))


def profile_url(key, company_id, context, delivery):
    path = f"/suppliers/{key[2:]}" if key.startswith("s-") else f"/suppliers/publishers/{key}"
    return path + "?" + urlencode(dict(company_id=company_id, context=context, delivery=delivery))


def filters(db, user, params):
    scope = scope_for_user(db, user, params.get("company_id", user.company_id))
    context, delivery = params.get("context", "internal"), params.get("delivery", "installed")
    if context not in policy.CONTEXTS or delivery not in policy.DELIVERIES:
        raise HTTPException(400, "Choose a valid use context and delivery type.")
    company = db.get(Company, scope.company)
    companies = db.scalars(select(Company).order_by(Company.name_key)).all() if _can_switch(
        user, scope.unrestricted) else [company]
    return dict(scope=scope, company=company, supplier_company=company, companies=companies,
                context=context, delivery=delivery, policy=policy)


def profiles(db, view, *, history=False):
    if not view["scope"].allowed():
        return {}
    return policy.directory(db, view["scope"], view["context"], view["delivery"], history=history)


def asset_filter(scope):
    """The original direct supplier count is separate from discovered installations."""
    if not scope.allowed():
        return False
    return Asset.company_id == scope.company


def detail(db, user, params, key):
    from dataclasses import replace
    from app.register.services import evidence_lists as lists, link_evidence, supplier_list

    params = lists.resolve(db, user, "supplier_devices", params)
    view = filters(db, user, params)
    subset = bool(params.get("q")) or "expr" in params
    if subset:
        view["scope"] = replace(view["scope"], review=False)
    profile = profiles(db, view, history=not subset).get(key)
    if not profile and key.startswith("p-"):
        raise HTTPException(404, "Publisher not found.")
    scope = view["scope"]
    url = profile_url(key, scope.company, view["context"], view["delivery"])
    suffix = "&" + urlencode({"expr": params["expr"]}) if "expr" in params else ""
    if profile:
        reader = lists.graph_scope(db, user, scope.company, params)
        if isinstance(reader, lists.Subset):
            profile = supplier_list.narrowed(profile, reader.ids)
    view.update(profile=profile, profile_url=url + suffix, portfolio_suffix=suffix,
                portfolio_filtered=subset, portfolio_query=params.get("q", ""))
    if profile:
        product = None
        if "product" in params:
            product = next((p for p in profile.products if p.key == params["product"]), None)
            if product is None:
                raise HTTPException(404, "Product not found.")
        devices = product.devices if product else profile.devices
        # Avoid a query per product. The catalogue has already removed unmatched and hidden devices.
        rows = db.execute(select(Asset.id, Asset.asset_tag, Asset.name)
                          .where(asset_filter(scope), Asset.id.in_(devices))
                          .order_by(Asset.asset_tag)).all()
        options = select(Supplier.id, Supplier.name).order_by(Supplier.name)
        if not scope.review:
            options = options.where(Supplier.id.in_(set(profile.links.values())))
        organisations = db.execute(options).all()
        labels = {"asset_tag": "Asset tag", "device": "Device", "darktrace_last_seen": "Last seen by Darktrace"}
        controls = lists.model(db, user, "supplier_devices", url.split("?")[0], params, labels, len(rows),
                               required=("asset_tag",), defaults=["asset_tag", "device"])
        dates = link_evidence.source_dates(db, scope) if controls and "darktrace_last_seen" in controls["selected"] else {}
        pages = max(1, -(-len(rows) // DEVICE_PAGE))
        page = min(parse_id(params.get("page", "")) or 1, pages)
        start = (page - 1) * DEVICE_PAGE

        def page_url(number):
            return lists.page_url(url.split("?")[0], params, number) + "#devices"

        view.update(device_controls=controls, device_labels=labels, dates=dates,
                    devices=rows[start:start + DEVICE_PAGE], device_count=len(rows), device_product=product,
                    organisations=organisations, page=page, pages=pages,
                    prev_url=page_url(page - 1) if page > 1 else "", next_url=page_url(page + 1) if page < pages else "",
                    organisation_names={row.id: row.name for row in organisations})
    return view


def change_link(db, user, form):
    view = filters(db, user, form)
    scope = view["scope"]
    if not scope.review:
        raise HTTPException(403, "Company-wide supplier editing permission required.")
    publisher, role = form.get("publisher"), form.get("role")
    if role not in policy.ROLES or not publisher or not form.get("version"):
        raise HTTPException(400, "Choose a publisher and its role.")
    target = None if form.get("action") == "unlink" else _positive_id(form.get("supplier_id"))
    try:
        policy.link(db, scope, publisher, target, role, actor=user.email, reason=form.get("reason", ""),
                    version=form["version"], context=view["context"], delivery=view["delivery"])
    except policy.Conflict as exc:
        raise HTTPException(409, "This portfolio changed. Reopen the directory to check the current links.") from exc
    except PermissionError as exc:
        raise HTTPException(403, "Company-wide supplier editing permission required.") from exc
    except LookupError as exc:
        raise HTTPException(404, "Publisher or supplier not found.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    db.commit()
    return "/suppliers?" + urlencode(dict(tab="discovered", company_id=scope.company,
                                         context=view["context"], delivery=view["delivery"]))
