"""Core helpers for tests, shared with ee/tests/test_suggestions_inbox_ui.py."""

from __future__ import annotations

from app.models import Suggestion


def _risk(db, asset, severity="critical", rule="compound_pii_risk", status="pending"):
    row = Suggestion(company_id=asset.company_id, tier="deterministic", rule_key=rule,
                     fingerprint=f"{rule}:asset:{asset.id}", severity=severity, entity_type="asset",
                     entity_id=asset.id, title=f"PII asset {asset.name} has a critical vulnerability",
                     rationale="Holds personal data and has a critical CVE.", status=status,
                     evidence_json={"signal_keys": ["has_pii", "critical_vulns"], "critical_vulns": 2,
                                    "internal_url": f"/assets/{asset.id}", "entity_label": asset.name,
                                    "external_links": [{"label": "Defender", "url": "https://security.example.test/d/1"}]})
    db.add(row)
    db.commit()
    return row
