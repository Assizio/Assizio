"""Synthetic company reviews. No connector, email or live register is contacted."""

from dataclasses import replace
from datetime import timedelta

import pytest

from app.connectors.services import software_catalogue as cat
from app.models import (
    AssetTag, AuditEvent, PortfolioRevision, PublisherLink, SoftwareDecision, Supplier, Tag, today_utc,
)
from app.register.services import supplier_policy as policy
from tests.helpers_collector_foundation import _company, _connection  # noqa: F401
from tests.test_software_inventory import feed, grant, product  # noqa: F401


def titles(*names, publisher="Microsoft", device="pc"):
    return [replace(product(publisher=publisher, device=device), name=name) for name in names]


def profile(db, scope, context="internal", delivery="installed"):
    result, = policy.directory(db, scope, context, delivery).values()
    return result


def mapped(db, names=("Word", "Clipchamp", "Teams")):
    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, titles(*names))
    vendor = Supplier(name="Microsoft", review_outcome="approved", notes="Shared review")
    db.add(vendor)
    db.flush()
    discovered = profile(db, scope)
    assert discovered.counts["review"] == len(names)
    policy.link(db, scope, next(iter(discovered.publishers)), vendor.id, "publisher",
                actor="reviewer", reason="Verified identity", version=discovered.version)
    db.commit()
    return connection, scope, vendor


def save(db, scope, mode, outcome="", names=(), *, context="internal", delivery="installed", **kwargs):
    current = profile(db, scope, context, delivery)
    chosen = [p.key for p in current.products if p.title in names]
    return policy.decide(db, scope, current.key, context, delivery, actor="Reviewer", reason="Risk review",
                         version=current.version, mode=mode, outcome=outcome, products=chosen, apply=True, **kwargs)


@pytest.mark.parametrize("standing, expected", [("approved", "approved"), ("denied", "review")])
def test_renewed_catalogue_decision_does_not_renew_other_products(db, standing, expected):
    connection, scope, _ = mapped(db, ["Word", "Excel"])
    save(db, scope, "standing", standing)
    key = cat.product_key("Microsoft", "Word")
    cat.decide(db, scope, key, "approved", actor="Reviewer")
    feed(db, connection, titles("Word", "Excel") + titles("Word", "Excel", publisher="MS"))
    cat.change(db, scope, "publisher", "MS", "Microsoft", actor="IT", apply=True)
    assert profile(db, scope).counts["review"] == 2
    cat.decide(db, scope, key, "approved", actor="Reviewer")
    assert {item.title: item.outcome for item in profile(db, scope).products} == {"Word": expected, "Excel": "review"}


def test_overrides_standing_revision_and_acknowledgement(db):
    connection, scope, vendor = mapped(db)
    save(db, scope, "product", "denied", ["Clipchamp"])
    save(db, scope, "product", "review", ["Teams"])
    save(db, scope, "standing", "approved")
    changes = save(db, scope, "standing", "approved")
    assert sum("Keep product decision" in line for line in changes) == 2
    current = profile(db, scope)
    assert current.exceptions == 2 and current.counts == dict(approved=1, conditional=0, denied=1, review=1)
    assert profile(db, scope, "customer").counts["review"] == 3
    # Installed products alone supply no cloud identity, even under a standing supplier rule.
    assert policy.directory(db, scope, delivery="saas") == {}
    assert all(not p.new for p in current.products)
    feed(db, connection, titles("Word", "Clipchamp", "Teams", "Excel"))
    before = profile(db, scope)
    assert [p.title for p in before.products if p.new] == ["Excel"]
    save(db, scope, "acknowledge", names=["Excel"])
    after = profile(db, scope)
    assert not any(p.new for p in after.products) and before.counts == after.counts
    with pytest.raises(ValueError):
        save(db, scope, "acknowledge", names=["Excel"])
    save(db, scope, "clear", names=["Teams"])
    assert profile(db, scope).counts["approved"] == 3
    save(db, scope, "remove")
    current = profile(db, scope)
    assert current.counts["denied"] == 1 and current.counts["review"] == 3
    assert vendor.review_outcome == "approved" and vendor.notes == "Shared review"
    assert "Reviewer" in current.history[0] and "Internal" in current.history[0]
    event = db.query(AuditEvent).filter_by(entity_type="portfolio_decision", action="remove").one()
    assert event.changes["company_id"] == [None, scope.company]
    assert event.changes["reason"] == [None, "Risk review"]


def test_four_counts_expiry_and_bulk_preserve_exceptions(db, monkeypatch):
    names = [f"Tool {i}" for i in range(18)]
    connection, scope, _ = mapped(db, names)
    save(db, scope, "product", "denied", names[:1])
    save(db, scope, "product", "review", names[1:2])
    with pytest.raises(ValueError):
        save(db, scope, "product", "conditional", names[2:3])
    for name in names[2:4]:
        save(db, scope, "product", "conditional", [name], conditions="Managed only", owner="IT",
             review_date=today_utc().isoformat())
    save(db, scope, "standing", "approved")
    assert profile(db, scope).counts == dict(approved=14, conditional=2, denied=1, review=1)
    monkeypatch.setattr(policy, "today_utc", lambda: today_utc() + timedelta(days=1))
    save(db, scope, "all", "approved")
    result = profile(db, scope)
    assert result.counts == dict(approved=14, conditional=0, denied=1, review=3)
    assert sum("expired" in p.explanation for p in result.products) == 2
    feed(db, connection, titles(*names, "New"))
    assert profile(db, scope).counts["approved"] == 15


def test_current_selection_is_finite_and_conflicting_evidence_is_retained(db):
    connection, scope, _ = mapped(db)
    save(db, scope, "selected", "approved", ["Word"], context="partner")
    assert profile(db, scope, "partner").counts["approved"] == 1
    save(db, scope, "all", "approved", context="vendor")
    feed(db, connection, titles("Word", "Clipchamp", "Teams", "New"))
    assert profile(db, scope, "vendor").counts["review"] == 1
    key = cat.product_key("Microsoft", "Word")
    cat.decide(db, scope, key, "denied")
    save(db, scope, "product", "approved", ["Word"])
    word = next(p for p in profile(db, scope).products if p.key == key)
    assert word.outcome == "review" and "Conflicting" in word.explanation
    assert db.query(SoftwareDecision).one().decision == "denied"


def test_company_aliases_roles_and_unlink(db):
    connection, scope, vendor = mapped(db, ["Word"])
    second = _connection(db, "defender", company=_company(db, "Second"))
    feed(db, second, titles("Word"))
    other = grant(second)
    second_view = profile(db, other)
    publisher = next(iter(second_view.publishers))
    policy.link(db, other, publisher, vendor.id, "publisher", version=second_view.version, actor="IT", reason="Checked")
    save(db, other, "standing", "denied")
    save(db, scope, "standing", "approved")
    assert profile(db, other).counts["denied"] == profile(db, scope).counts["approved"] == 1
    feed(db, connection, titles("Word") + titles("Word", publisher="MS") + titles("Excel", publisher="MS Ltd"))
    for alias in ("MS", "MS Ltd"):
        cat.change(db, scope, "publisher", alias, "Microsoft", actor="IT", apply=True)
    current = profile(db, scope)
    assert len(current.products) == 2 and len(current.devices) == 1
    assert current.counts["review"] == 2  # catalogue corrections must not propagate an earlier approval
    reseller = Supplier(name="Reseller")
    db.add(reseller)
    db.flush()
    policy.link(db, scope, publisher, reseller.id, "reseller", version=current.version, actor="IT", reason="Contract")
    current = profile(db, scope)
    assert current.supplier_id == vendor.id and current.links[publisher, "reseller"] == reseller.id
    policy.link(db, scope, publisher, None, "publisher", version=current.version, actor="IT", reason="Split")
    assert profile(db, scope).supplier_id is None and profile(db, other).supplier_id == vendor.id
    assert db.query(PublisherLink).count() == 2 and vendor.notes == "Shared review"


def test_scope_parity_unsupported_grants_and_stale_selection(db):
    connection, scope, _ = mapped(db, ["Word"])
    previous = profile(db, scope)
    feed(db, connection, titles("Hidden", device="other") + titles("Unmatched", device="lost"),
         device="other", serial="S2")
    current = profile(db, scope)
    assert len(current.devices) == 2 and len(current.products) == 2
    with pytest.raises(policy.Conflict):
        policy.decide(db, scope, current.key, "internal", "installed", actor="IT", reason="Reviewed",
                      version=previous.version, mode="all", outcome="approved", products=[], apply=True)
    assert not db.query(PortfolioRevision).count()
    tag = Tag(name="Allowed", name_key="allowed")
    db.add(tag)
    db.flush()
    db.add(AssetTag(asset_id=next(iter(previous.devices)), tag_id=tag.id))
    db.commit()
    for identity in ("person", "service"):
        limited = replace(scope, identity=identity, review=False, reconcile=False, unrestricted=False, tags=frozenset({tag.id}))
        visible = profile(db, limited)
        assert [p.title for p in visible.products] == ["Word"]
        assert visible.devices == previous.devices == next(iter(cat.counts(db, limited).values()))["devices"]
        assert not visible.history and not visible.version
        with pytest.raises(PermissionError):
            save(db, limited, "standing", "approved")
        for blocked in (replace(limited, tags=frozenset()), replace(limited, unrestricted=True),
                        replace(limited, tags=frozenset({True})), replace(limited, company=False),
                        replace(limited, review="yes"), replace(limited, read=False)):
            assert not policy.directory(db, blocked) and not cat.counts(db, blocked)
    assert not policy.directory(db, replace(scope, identity="service", review=False, reconcile=False))
    for denied in (replace(scope, review=False), replace(scope, identity="service")):
        with pytest.raises(PermissionError):
            policy.decide(db, denied, current.key, "internal", "installed", actor="IT", reason="Review",
                          version=current.version, mode="standing", outcome="approved", products=[], apply=True)


def test_product_history_survives_link_and_lapsed_standing_rule(db, monkeypatch):
    connection = _connection(db, "defender")
    scope = grant(connection)
    feed(db, connection, titles("Word", "Clipchamp"))
    save(db, scope, "selected", "denied", ["Clipchamp"])
    vendor = Supplier(name="Confirmed publisher")
    db.add(vendor)
    db.flush()
    discovered = profile(db, scope)
    policy.link(db, scope, next(iter(discovered.publishers)), vendor.id, "publisher",
                actor="IT", reason="Checked publisher", version=discovered.version)
    save(db, scope, "standing", "conditional", owner="IT", conditions="Managed only",
         review_date=today_utc().isoformat())
    current = profile(db, scope)
    assert "Clipchamp" in current.history[1] and current.counts["denied"] == 1
    assert current.standing_outcome == "conditional"
    monkeypatch.setattr(policy, "today_utc", lambda: today_utc() + timedelta(days=1))
    assert profile(db, scope).standing_outcome == "review"
    save(db, scope, "clear", names=["Clipchamp"])
    assert profile(db, scope).counts["review"] == 2
