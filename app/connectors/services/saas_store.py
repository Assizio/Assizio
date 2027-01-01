"""Reviewed identities and append-only provider metadata. The caller commits the transaction."""
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import datetime

from pydantic import TypeAdapter
from sqlalchemy import and_, or_, select

from app.connectors.entra import guid
from app.connectors.services import software_catalogue as catalogue
from app.connectors.services.saas_evidence import EvidenceSet, InstalledLink, Page, SourceLink
from app.connectors.services.saas_identity import DirectoryLink, Service, readable, reconciliation, visible_assets
from app.connectors.services.saas_import import Observation, Reference, parse_batch
from app.connectors.services.software_inventory import digest
from app.models import (Company, CompanyTenant, Contract, Integration, SaasService, SoftwareActivity,
                        SoftwareEvidenceLink, SourceRecord, Supplier, utcnow)
from app.platform.services import audit

REFERENCE = TypeAdapter(Reference)


def _writer(db, scope, actor):
    if not reconciliation(db, scope) or not scope.review or not actor.strip():
        raise PermissionError("Company-wide review and reconciliation are required.")
    db.execute(select(Company.id).where(Company.id == scope.company).with_for_update()).scalar_one()


def _connection(db, company, ident):
    if type(ident) is not int or not db.scalar(select(Integration.id).where(
            Integration.company_id == company, Integration.id == ident).with_for_update(read=True)):
        raise ValueError("Choose a connection in this company.")


def _metadata(row):
    from app.connectors.services.saas_import import PROVIDER_FIELDS
    return {k: v.isoformat() + "Z" if isinstance(v, datetime) else v for k, v in row.model_dump().items()
            if k not in PROVIDER_FIELDS or v is not None}


def ingest(db, scope, integration_id, data, *, actor, provider=None):
    """Validate a complete page and refuse conflicting retries before writing any records."""
    records = parse_batch(data, provider=provider)
    _writer(db, scope, actor)
    _connection(db, scope.company, integration_id)
    from app.platform import extensions

    labels_fn = extensions.load().capability("saas.provider_labels")
    LABELS = labels_fn() if callable(labels_fn) else {}
    kind = db.get(Integration, integration_id).kind
    if kind == "darktrace" or (kind in LABELS or provider) and kind != provider:
        raise ValueError("The file must match the reporting connection.")
    existing = dict(db.execute(select(SoftwareActivity.record_id, SoftwareActivity.metadata_fields).where(
        SoftwareActivity.company_id == scope.company, SoftwareActivity.integration_id == integration_id,
        SoftwareActivity.record_id.in_([r.record_id for r in records]))).all())
    pending = []
    for row in records:
        fields = _metadata(row)
        if row.record_id in existing:
            if existing[row.record_id] != fields:
                raise ValueError("Conflicting source record. No evidence imported.")
        else:
            pending.append((row, fields))
    if pending:
        event = audit.record(db, actor, "import", "software_activity", integration_id,
                             f"Imported {len(pending)} observations for company {scope.company}")
        now = utcnow()
        db.add_all(SoftwareActivity(company_id=scope.company, integration_id=integration_id, audit_id=event.id,
                                    record_id=row.record_id, metadata_fields=fields, imported_at=now,
                                    delivery=row.delivery) for row, fields in pending)
        db.flush()
    return len(pending)


def _service(row):
    return Service(row.company_id, row.service_key, row.title, row.family, row.operator_id,
                   row.tenant_id, row.workspace_id)


def register(db, scope, service, *, actor, contract_id=None):
    _writer(db, scope, actor)
    if service.company_id != scope.company or not db.get(Supplier, service.operator_id):
        raise ValueError("Choose a verified operator and company.")
    for value in (service.service_key, service.tenant_id, service.workspace_id):
        if value is not None:
            REFERENCE.validate_python(value, strict=True)
    if not service.service_key or any(not name.strip() or len(name) > 200 for name in (service.title, service.family)):
        raise ValueError("Provide the product family and service name.")
    if contract_id is not None and not db.scalar(select(Contract.id).where(
            Contract.id == contract_id, Contract.company_id == scope.company).with_for_update(read=True)):
        raise ValueError("Choose a contract in this company.")
    saved = db.scalar(select(SaasService).where(SaasService.company_id == scope.company,
                                               SaasService.product == service.product))
    if saved:
        if _service(saved) != service or saved.contract_id != contract_id:
            raise ValueError("This identity is already registered with different details.")
        return saved.product
    event = audit.record(db, actor, "create", "saas_service", service.operator_id,
                         f"Verified service {service.product} in company {scope.company}",
                         audit.diff({}, dict(asdict(service), contract_id=contract_id)))
    db.add(SaasService(**asdict(service), product=service.product, contract_id=contract_id, audit_id=event.id))
    db.flush()
    return service.product


def link(db, scope, product, *, actor, integration_id=None, product_ref=None, application_id=None,
         object_id=None, sso=None, delivery="saas"):
    """Bind one reviewed source or Entra alias. An import cannot write these links."""
    _writer(db, scope, actor)
    if delivery == "saas":
        service = db.scalar(select(SaasService).where(SaasService.company_id == scope.company,
                                                     SaasService.product == product))
        if not service:
            raise ValueError("Choose a service in this company.")
        tenant, workspace = service.tenant_id, service.workspace_id
    elif delivery == "installed" and any(
            item.product == product and item.asset_id and item.match != "unknown"
            for item in catalogue.evidence(db, replace(scope, reconcile=False))):
        tenant = workspace = None
    else:
        raise ValueError("Choose a verified product.")
    if integration_id is not None:
        _connection(db, scope.company, integration_id)
        REFERENCE.validate_python(product_ref, strict=True)
        if any(v is not None for v in (application_id, object_id, sso)):
            raise ValueError("Review directory and source links separately.")
        lookup = digest(delivery, integration_id, product_ref, tenant, workspace)
    else:
        if (not tenant or tenant != guid(tenant) or product_ref is not None or
                not db.scalar(select(CompanyTenant.id).where(CompanyTenant.company_id == scope.company,
                                                             CompanyTenant.tenant_id == tenant))):
            raise ValueError("Choose a mapped Entra tenant.")
        if (not (application_id or object_id) or any(v is not None and not guid(v)
                for v in (application_id, object_id)) or sso not in (None, "SAML", "OIDC", "Password", "Linked")):
            raise ValueError("Provide a verified client or object ID and a supported sign-on method.")
        application_id, object_id = guid(application_id), guid(object_id)
        lookup = digest("entra", tenant, "object" if object_id else "client", object_id or application_id)
    values = dict(company_id=scope.company, lookup=lookup, product=product, integration_id=integration_id,
                  product_ref=product_ref, application_id=application_id, object_id=object_id, sso=sso, delivery=delivery)
    previous = db.scalar(select(SoftwareEvidenceLink).where(SoftwareEvidenceLink.company_id == scope.company,
                                                          SoftwareEvidenceLink.lookup == lookup))
    if previous:
        if any(getattr(previous, key) != value for key, value in values.items()):
            raise ValueError("This reference already has a different reviewed link.")
        return previous.id
    event = audit.record(db, actor, "link", "software_evidence", None, f"Reviewed software link for {product}",
                         audit.diff({}, values))
    binding = SoftwareEvidenceLink(**values, audit_id=event.id)
    db.add(binding)
    db.flush()
    if application_id or object_id:
        from app.platform import extensions

        reviewed = extensions.load().capability("saas.entra_reviewed")
        if callable(reviewed):
            # One alias can invalidate another product's previously unique match.
            reviewed(db, scope.company, actor=actor)
    return binding.id


def _links(db, scope, delivery, *, providers=None, include_directory=True):
    query = select(SoftwareEvidenceLink).where(
        SoftwareEvidenceLink.company_id == scope.company, SoftwareEvidenceLink.delivery == delivery)
    if providers is not None:
        source = SoftwareEvidenceLink.integration_id
        selected = source.in_(select(Integration.id).where(
            Integration.company_id == scope.company, Integration.kind.in_(providers)))
        # Retain all directory aliases when requested. A competing link can make a match ambiguous.
        query = query.where(or_(selected, source.is_(None)) if include_directory else selected)
    services = {}
    if delivery == "saas":
        services = {s.product: _service(s) for s in db.scalars(select(SaasService).where(
            SaasService.company_id == scope.company,
            SaasService.product.in_(query.with_only_columns(SoftwareEvidenceLink.product))))}
    directory, sources, installed = [], [], []
    for row in db.scalars(query):
        if delivery == "installed" and row.integration_id:
            installed.append(InstalledLink(scope.company, row.integration_id, row.product_ref, row.product, row.product_ref))
        elif service := services.get(row.product):
            if row.integration_id:
                sources.append(SourceLink(row.integration_id, row.product_ref, service))
            elif row.application_id or row.object_id:
                directory.append(DirectoryLink(service, row.application_id, row.object_id, row.sso))
    return EvidenceSet(directory_links=tuple(directory), source_links=tuple(sources), installed_links=tuple(installed))


def provider_evidence(db, scope, providers, *, include_directory=False):
    """Stream reviewed SaaS file sources for an unrestricted reviewer, without retaining report history."""
    if not providers or not scope.review or not reconciliation(db, scope):
        return
    links = _links(db, scope, "saas", providers=providers, include_directory=include_directory)
    if include_directory and links.directory_links:
        yield from links.evidence(db, scope, include_agents=True)
    # A live connection has a unique (company, integration, record_id) in software_activity.
    # Joining its current device here avoids per-connection lookups and excludes moved devices.
    activity, device = SoftwareActivity, SourceRecord
    query = (select(activity.integration_id, Integration.name, device.asset_id,
                    activity.metadata_fields, activity.imported_at)
             .select_from(activity).join(Integration, Integration.id == activity.integration_id)
             .outerjoin(device, and_(device.integration_id == activity.integration_id,
                                     device.external_id == activity.metadata_fields["device_ref"].as_string()))
             .where(activity.company_id == scope.company, Integration.company_id == scope.company,
                    activity.delivery == "saas", Integration.kind.in_(providers),
                    activity.metadata_fields["provider"].as_string() == Integration.kind,
                    or_(device.asset_id.is_(None), device.asset_id.in_(visible_assets(db, scope))))
             .order_by(activity.id))
    rows = ((ident, name, asset, Observation.model_validate(fields), imported)
            for ident, name, asset, fields, imported in db.execute(query.execution_options(yield_per=500)))
    yield from links._project(scope, "saas", True, rows)


def load(db, scope, delivery="saas"):
    """Read only the authorised company's records. Resolve source assets afresh after merges."""
    if not readable(scope):
        return EvidenceSet()
    links = _links(db, scope, delivery)
    records = defaultdict(list)
    times = {}
    query = select(SoftwareActivity).join(Integration).where(SoftwareActivity.company_id == scope.company,
        Integration.company_id == scope.company, SoftwareActivity.delivery == delivery).order_by(SoftwareActivity.id)
    if not reconciliation(db, scope):
        # Filter before deserialising potentially large pages. Recheck current links during projection.
        query = query.where(select(SourceRecord.id).where(
            SourceRecord.integration_id == SoftwareActivity.integration_id,
            SourceRecord.external_id == SoftwareActivity.metadata_fields["device_ref"].as_string(),
            SourceRecord.asset_id.in_(visible_assets(db, scope))).exists())
    for row in db.scalars(query.execution_options(yield_per=500)):
        records[row.integration_id].append(Observation.model_validate(row.metadata_fields))
        times[row.integration_id, row.record_id] = row.imported_at
    pages = tuple(Page(scope.company, ident, tuple(rows[i:i+5000]))
                  for ident, rows in records.items() for i in range(0, len(rows), 5000))
    return replace(links, pages=pages, imported=times)
