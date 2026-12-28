"""Business applications (3.10.0, #520 Slice 1C): the ISO 27001 register of business applications and SaaS.

Rules:
- A business application is written here only. It is not the software a connector finds on devices: that stays
  software assets and the per-device rollup (app/connectors/services/software_posture.py).
- It belongs to one company. Its contracts and infrastructure assets must be in the same company: a link across
  companies is refused (CompanyMismatch), so a register hosting several companies never mixes them.
- The list's at-a-glance badges are worked out for a whole page in a fixed number of statements:
  Unowned (no owner and no owning team), Unclassified (no data classification), PII without DPA (processes personal
  data through a supplier with no data processing agreement on record) and Expiring contract (an open linked contract
  that ended or ends within constants.WARNING_DAYS).
- Every change is audited by the routes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Query, Session

from app import constants
from app.ids import parse_id
from app.models import (
    Asset,
    BusinessApplication,
    BusinessApplicationAsset,
    BusinessApplicationContract,
    ClassificationLevel,
    Company,
    Contract,
    Supplier,
    Team,
    User,
    utcnow,
)
from app.platform.services import companies
from app.platform.services.form_errors import FieldError

RATING_FIELDS = ("criticality", "confidentiality", "integrity", "availability")
SNAPSHOT_FIELDS = ("name", "description", "status", "hosting_type", "owner_id", "owner_team_id", *RATING_FIELDS,
                   "processes_pii", "data_classification", "entra_app_id", "supplier_id", "company_id")
FLAGS = {"unowned": "Unowned", "unclassified": "Unclassified", "pii_no_dpa": "PII, supplier missing DPA",
         "expiring": "Expiring contract"}
MAX_ENTRA_ID = 64


class CompanyMismatch(ValueError):
    """A link to a contract or asset of another company, refused."""


def snapshot(app: BusinessApplication) -> dict:
    return {name: getattr(app, name) for name in SNAPSHOT_FIELDS}


def to_form(app: BusinessApplication) -> dict[str, str]:
    def s(value) -> str:
        return "" if value is None else str(value)

    values = {name: s(getattr(app, name)) for name in SNAPSHOT_FIELDS if name != "processes_pii"}
    values["processes_pii"] = "on" if app.processes_pii else ""
    return values


def _choice_id(db: Session, model, raw: str, label: str, field: str, errors: list) -> int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    ident = parse_id(raw)
    if ident is None or db.get(model, ident) is None:
        errors.append(FieldError(f"{label} must be an existing {label.lower()}.", field))
        return None
    return ident


def apply_form(db: Session, app: BusinessApplication, form: dict, user: User | None = None) -> list[str]:
    """Validate the form and set every field that parses onto ``app``. The caller must not commit on errors.

    ``user`` is the person saving: only an Owner may choose another company, and a new record nobody chose a company
    for takes theirs. None only when the caller has already settled the company (Software's company scope)."""
    errors: list[str] = []
    get = lambda key: str(form.get(key) or "").strip()  # noqa: E731

    name = get("name")
    if not name:
        errors.append(FieldError("Name is required.", "name"))
    elif len(name) > 200:
        errors.append(FieldError("Name must be at most 200 characters.", "name"))
    else:
        app.name = name
    app.description = get("description") or None

    status = get("status") or "active"
    if status not in constants.APP_STATUSES:
        errors.append(FieldError("Status must be one of the listed statuses.", "status"))
    else:
        app.status = status
    hosting = get("hosting_type")
    if hosting and hosting not in constants.APP_HOSTING_TYPES:
        errors.append(FieldError("Hosting must be one of the listed kinds.", "hosting_type"))
    else:
        app.hosting_type = hosting or None

    for field in RATING_FIELDS:
        raw = get(field)
        if not raw:
            setattr(app, field, None)
        elif raw.isascii() and raw.isdigit() and int(raw) in constants.RATING_LABELS:
            setattr(app, field, int(raw))
        else:
            errors.append(FieldError(f"{field.title()} must be a rating from 1 to 4, or blank.", field))

    company_raw = get("company_id")
    if company_raw:
        company_id = _choice_id(db, Company, company_raw, "Company", "company_id", errors)
        if company_id is not None and user is not None:
            try:
                companies.check_choice(user, db.get(Company, company_id))
            except companies.CompanyError as exc:
                errors.append(FieldError(str(exc), "company_id"))
                company_id = None
        if company_id is not None and app.id is not None and company_id != app.company_id and _has_links(db, app):
            errors.append(FieldError("Remove the contract and asset links before moving it to another company.",
                                     "company_id"))
        elif company_id is not None:
            app.company_id = company_id
    if app.company_id is None:  # nobody chose: the company of the person adding it (#851)
        app.company_id = companies.own_company(db, user) if user is not None else None

    stored_owner = app.owner_id
    owner_id = _choice_id(db, User, get("owner_id"), "Owner", "owner_id", errors)
    # An owner belongs to the record's company. The one already stored stays, so an unchanged save keeps them.
    if owner_id is not None and owner_id != stored_owner and not companies.belongs(db, owner_id, app.company_id):
        errors.append(FieldError("Owner must be an existing owner.", "owner_id"))
    else:
        app.owner_id = owner_id
    app.owner_team_id = _choice_id(db, Team, get("owner_team_id"), "Team", "owner_team_id", errors)
    app.supplier_id = _choice_id(db, Supplier, get("supplier_id"), "Supplier", "supplier_id", errors)

    classification = get("data_classification")
    if classification and db.query(ClassificationLevel.id).filter(
            ClassificationLevel.name == classification).first() is None:
        errors.append(FieldError("Data classification must be one of the classification levels.",
                                 "data_classification"))
    else:
        app.data_classification = classification or None
    app.processes_pii = str(form.get("processes_pii") or "").strip().lower() in ("on", "yes", "true", "1")

    entra = get("entra_app_id")
    if len(entra) > MAX_ENTRA_ID:
        errors.append(FieldError(f"Entra app ID must be at most {MAX_ENTRA_ID} characters.", "entra_app_id"))
    else:
        app.entra_app_id = entra.lower() or None
    if not errors and app.company_id is not None:
        errors.extend(_duplicates(db, app))
    return errors


def _duplicates(db: Session, app: BusinessApplication) -> list[str]:
    errors = []
    others = db.query(BusinessApplication.id).filter(BusinessApplication.company_id == app.company_id)
    if app.id is not None:
        others = others.filter(BusinessApplication.id != app.id)
    if others.filter(BusinessApplication.name_key == (app.name or "").strip().lower()).first():
        errors.append(FieldError("Another business application in this company has that name.", "name"))
    if app.entra_app_id and others.filter(BusinessApplication.entra_app_id == app.entra_app_id).first():
        errors.append(FieldError("Another business application in this company has that Entra app ID.",
                                 "entra_app_id"))
    return errors


def _has_links(db: Session, app: BusinessApplication) -> bool:
    from app.platform.services import access

    from app.models import SoftwareApplicationLink

    with access.unlimited(db):
        return bool(db.query(SoftwareApplicationLink.id).filter_by(application_id=app.id).first()
                    or db.query(BusinessApplicationContract.id).filter_by(application_id=app.id).first()
                    or db.query(BusinessApplicationAsset.id).filter_by(application_id=app.id).first())


# ------------------------------------------------------------------ links (same company only)
def link_contract(db: Session, app: BusinessApplication, contract: Contract) -> bool:
    """Link a contract; False when already linked. CompanyMismatch for a contract of another company."""
    if contract.company_id != app.company_id:
        raise CompanyMismatch("That contract belongs to another company.")
    if db.query(BusinessApplicationContract.id).filter_by(application_id=app.id, contract_id=contract.id).first():
        return False
    db.add(BusinessApplicationContract(application_id=app.id, contract_id=contract.id))
    db.flush()
    return True


def link_asset(db: Session, app: BusinessApplication, asset: Asset) -> bool:
    """Link an infrastructure asset; False when already linked. CompanyMismatch for an asset of another company."""
    if asset.company_id != app.company_id:
        raise CompanyMismatch("That asset belongs to another company.")
    if db.query(BusinessApplicationAsset.id).filter_by(application_id=app.id, asset_id=asset.id).first():
        return False
    db.add(BusinessApplicationAsset(application_id=app.id, asset_id=asset.id))
    db.flush()
    return True


def confirm_owner(app: BusinessApplication) -> None:
    app.last_owner_confirmed_at = utcnow()


# ------------------------------------------------------------------ badges
def _expiring_clause(today: date):
    soon = today + timedelta(days=constants.WARNING_DAYS)
    return exists(
        select(BusinessApplicationContract.id)
        .join(Contract, Contract.id == BusinessApplicationContract.contract_id)
        .where(BusinessApplicationContract.application_id == BusinessApplication.id,
               Contract.status.in_(constants.OPEN_RENEWAL_STATUSES),
               Contract.end_date.isnot(None), Contract.end_date <= soon))


def _pii_no_dpa_clause():
    return and_(BusinessApplication.processes_pii.is_(True),
                exists(select(Supplier.id).where(Supplier.id == BusinessApplication.supplier_id,
                                                 Supplier.dpa_in_place.is_(False))))


def flag_clause(flag: str, today: date):
    if flag == "unowned":
        return and_(BusinessApplication.owner_id.is_(None), BusinessApplication.owner_team_id.is_(None))
    if flag == "unclassified":
        return or_(BusinessApplication.data_classification.is_(None), BusinessApplication.data_classification == "")
    if flag == "pii_no_dpa":
        return _pii_no_dpa_clause()
    if flag == "expiring":
        return _expiring_clause(today)
    raise ValueError(flag)


def expiring_ids(db: Session, ids, today: date) -> set[int]:
    ids = sorted({int(i) for i in ids})
    if not ids:
        return set()
    return {row[0] for row in db.query(BusinessApplication.id)
            .filter(BusinessApplication.id.in_(ids), _expiring_clause(today)).all()}


def flags_for(app: BusinessApplication, expiring: set[int]) -> list[str]:
    """The flag keys that apply to one application, in FLAGS order (``expiring`` from expiring_ids)."""
    out = []
    if app.is_unowned:
        out.append("unowned")
    if app.is_unclassified:
        out.append("unclassified")
    if app.pii_supplier_without_dpa:
        out.append("pii_no_dpa")
    if app.id in expiring:
        out.append("expiring")
    return out


# ------------------------------------------------------------------ list filters
@dataclass(frozen=True)
class Filters:
    q: str = ""
    status: str = ""
    hosting: str = ""
    company: int | None = None
    flag: str = ""

    def pairs(self) -> list[tuple[str, str]]:
        out = [(k, v) for k, v in (("q", self.q), ("status", self.status), ("hosting", self.hosting),
                                   ("flag", self.flag)) if v]
        if self.company is not None:
            out.append(("company", str(self.company)))
        return out

    @property
    def active(self) -> bool:
        return bool(self.pairs())


def parse_filters(params) -> Filters:
    status = (params.get("status") or "").strip()
    hosting = (params.get("hosting") or "").strip()
    flag = (params.get("flag") or "").strip()
    return Filters(q=(params.get("q") or "").strip()[:200],
                   status=status if status in constants.APP_STATUSES else "",
                   hosting=hosting if hosting in constants.APP_HOSTING_TYPES else "",
                   company=parse_id(params.get("company")) if params.get("company") else None,
                   flag=flag if flag in FLAGS else "")


def apply_filters(query: Query, flt: Filters, today: date) -> Query:
    if flt.q:
        like = f"%{flt.q.lower()}%"
        query = query.filter(or_(func.lower(BusinessApplication.name).like(like),
                                 func.lower(func.coalesce(BusinessApplication.description, "")).like(like)))
    if flt.status:
        query = query.filter(BusinessApplication.status == flt.status)
    if flt.hosting:
        query = query.filter(BusinessApplication.hosting_type == flt.hosting)
    if flt.company is not None:
        query = query.filter(BusinessApplication.company_id == flt.company)
    if flt.flag:
        query = query.filter(flag_clause(flt.flag, today))
    return query


def flag_counts(db: Session, today: date, query=None) -> dict[str, int]:
    """How many applications carry each badge, in one statement."""
    columns = [func.count().filter(flag_clause(key, today)).label(key) for key in FLAGS]
    row = (query.with_entities(*columns) if query is not None else db.query(*columns).select_from(BusinessApplication)).one()
    return {key: int(row[i] or 0) for i, key in enumerate(FLAGS)}
