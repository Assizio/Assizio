"""Confirmed product relationships. Visibility comes from the catalogue, never the link."""
from dataclasses import replace

from fastapi import HTTPException
from sqlalchemy import select

from app.connectors.services import software_catalogue as catalogue
from app.models import BusinessApplication, Company, SoftwareApplicationLink, SoftwareDecision, User
from app.platform.services import access, audit, entity_registry
from app.register.services import business_apps
from app.register.services.supplier_directory import _positive_id


def additional_products(db, scope):
    """A reviewed Business app never grants visibility of the product it links to."""
    from app.connectors.services import saas_store

    if not scope.allowed():
        return set()
    linked = replace(scope, reconcile=False)
    pre_install = {
        row
        for row in db.scalars(
            select(SoftwareDecision.product).where(
                SoftwareDecision.company_id == scope.company,
                SoftwareDecision.pre_install.is_(True),
            )
        )
    } if linked.unrestricted else set()
    return {r.product for r in saas_store.load(db, linked).evidence(db, linked) if r.product and r.asset_id} | pre_install


def reviewed_apps(db, scope, products, *, visible_products=None) -> dict[str, set[int]]:
    if not scope.allowed() or not products:
        return {}
    links = entity_registry.product_applications(db, scope.company, set(products))
    if not links:
        return {}
    if visible_products is not None:
        selected = set(links) & set(visible_products)
    else:
        linked = replace(scope, reconcile=False)
        visible = {item.product for item in catalogue.grouped(db, linked, installations=False)}
        selected = set(links) & (visible | additional_products(db, linked))
    return {product: apps for product, apps in links.items() if product in selected}


def change(db, scope, product, actor, form):
    """Caller requires Business app edit permission. Serialise first links with policy reviews."""
    if (not scope.allowed() or not scope.unrestricted or scope.identity != "person"
            or access.current(db) is not None):
        raise HTTPException(403, "Company-wide edit access required.")
    if form.get("confirm") != "yes":
        raise HTTPException(400, "Confirm the relationship before saving.")
    db.execute(select(Company.id).where(Company.id == scope.company).with_for_update()).scalar_one()
    action = form.get("action")
    if action not in {"link", "create", "unlink"}:
        raise HTTPException(400, "Choose an application action.")
    linked = replace(scope, reconcile=False)
    if not any(item.product == product and item.asset_id is not None and item.match != "unknown"
               for item in catalogue.evidence(db, linked)) and product not in additional_products(db, linked):
        raise HTTPException(404, "Verified product not found.")
    links = entity_registry.product_applications(db, scope.company, {product}).get(product, set())
    if action == "create":
        app = BusinessApplication()
        errors = business_apps.apply_form(db, app, dict(name=form.get("name", ""), owner_id=form.get("owner_id"),
                                                       company_id=str(scope.company)))
        if errors:
            raise HTTPException(400, str(errors[0]))
    else:
        app = db.scalar(select(BusinessApplication).where(
            BusinessApplication.id == _positive_id(form.get("application_id")),
            BusinessApplication.company_id == scope.company).with_for_update().execution_options(populate_existing=True))
        if not app:
            raise HTTPException(404, "Application not found.")
    if action == "unlink":
        if app.id not in links:
            raise HTTPException(409, "The relationship changed. Reload this product.")
        link = db.query(SoftwareApplicationLink).filter_by(
            company_id=scope.company, product=product, application_id=app.id).one()
        db.delete(link)
        dec = db.query(SoftwareDecision).filter_by(
            company_id=scope.company, product=product, business_app_id=app.id).one_or_none()
        if dec is not None:
            dec.business_app_id = None
    else:
        owner = db.scalar(select(User.id).where(User.id == app.owner_id, User.company_id == scope.company,
                                                 User.is_active.is_(True)).with_for_update(read=True))
        if owner is None:
            raise HTTPException(400, "Choose an active owner in this company.")
        if action == "create":
            db.add(app)
            db.flush()
            audit.record(db, actor, "create", "business_application", app.id, f"Created {app.name} from software")
        elif app.id in links:
            return app.id
    event = audit.record(db, actor, "unlink" if action == "unlink" else "link", "business_application", app.id,
                         f"Software relationship for {app.name}", audit.diff({}, {
                             "company_id": scope.company, "product": product, "application_id": app.id}))
    if action != "unlink":
        db.add(SoftwareApplicationLink(company_id=scope.company, application_id=app.id, product=product,
                                       audit_id=event.id))
    db.flush()
    return app.id
