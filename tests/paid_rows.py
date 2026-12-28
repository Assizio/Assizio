"""Rows a paid edition leaves in a register: companies, tenants, custom roles, tag rules and access limits (#1007).

Making them is paid (``ee/``), and enforcing the ones that exist is Core's. Core's tests of that enforcement cannot call
the paid services, so they store the same rows here. The arguments match the paid services'. Nothing is validated: the
refusals are tested in ee/tests/test_admin_authoring.py.
"""
from __future__ import annotations

from app.models import AccessLimit, Company, CompanyTenant, CustomRole, Tag, TagRule
from app.platform.services import audit, permissions
from app.register.services import tags


def create_company(db, name, actor="test"):
    company = Company(name=name, name_key=name.lower())
    db.add(company)
    db.flush()
    return company


def add_tenant(db, company, tenant_id, actor="test"):
    row = CompanyTenant(company_id=company.id, tenant_id=tenant_id)
    db.add(row)
    db.flush()
    return row


def create_role(db, name, areas=None, actions=()):
    role = CustomRole(name=name, name_key=name.lower(),
                      permissions=permissions.to_json(permissions.Grants(dict(areas or {}), frozenset(actions))))
    db.add(role)
    db.flush()
    return role


def set_limits(db, tag_ids, actor="test", *, user=None, team=None):
    mine = AccessLimit.user_id == user.id if user is not None else AccessLimit.team_id == team.id
    db.query(AccessLimit).filter(mine).delete(synchronize_session=False)
    for tag_id in tag_ids:
        db.add(AccessLimit(tag_id=tag_id, user_id=user.id if user is not None else None,
                           team_id=team.id if team is not None else None))
    db.flush()


def save_rule(db, form, actor="test"):
    """The rule, applied to the whole register, with the one audit row a save writes."""
    tag = db.get(Tag, int(form["tag_id"]))
    rule = TagRule(name=form["name"], name_key=form["name"].lower(), tag_id=tag.id, query=form["query"])
    db.add(rule)
    db.flush()
    added, removed = tags._evaluate(db, rule, record=False)
    audit.record(db, actor, "create", "tag_rule", rule.id, f"Saved the rule {rule.name}",
                 tags._audit_ids(added, removed) if (added or removed) else None)
    return rule


def parse_role_form(form, actions=None):
    """The grants of a role form: ``area_<name>`` = view or edit, and the ticked ``action_<name>``."""
    areas = {key[len("area_"):]: value for key, value in form.items() if key.startswith("area_") and value != "none"}
    chosen = actions if actions is not None else [k[len("action_"):] for k, v in form.items() if k.startswith("action_") and v]
    return permissions.Grants(areas, frozenset(chosen))


def save_role(db, name, grants, actor="test"):
    """The role, with the audit row a save writes."""
    role = create_role(db, name, grants.areas, grants.actions)
    audit.record(db, actor, "create", "custom_role", role.id, f"Added the role {name}")
    return role
