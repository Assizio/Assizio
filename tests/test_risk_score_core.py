"""Unit tests for Core's shared explainable risk_score contract (Wave 24, #967)."""
from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path

from app.platform.services.risk_score import (
    RISK_BANDS,
    RiskAssessment,
    RiskFactor,
    ToxicCombination,
    assess,
    band_for_score,
    clamp_score,
)


def test_clamp_and_band_boundaries():
    assert clamp_score(-15) == 0
    assert clamp_score(0) == 0
    assert clamp_score(42) == 42
    assert clamp_score(100) == 100
    assert clamp_score(180) == 100

    assert band_for_score(0) == "none"
    assert band_for_score(1) == "low"
    assert band_for_score(24) == "low"
    assert band_for_score(25) == "medium"
    assert band_for_score(49) == "medium"
    assert band_for_score(50) == "high"
    assert band_for_score(74) == "high"
    assert band_for_score(75) == "critical"
    assert band_for_score(100) == "critical"
    assert band_for_score(250) == "critical"
    assert set(RISK_BANDS) == {"none", "low", "medium", "high", "critical"}


def test_assess_orders_deduplicates_clamps_and_roundtrips():
    now = datetime(2026, 12, 31, 12, 0, 0)
    f_low = RiskFactor(
        key="b_factor",
        label="Second factor",
        category="ownership",
        points=15,
        severity="high",
        explanation="No owner recorded.",
        remediation="Assign an owner.",
        framework_controls=("ISO27001:A.5.9",),
    )
    f_dup_weaker = RiskFactor(
        key="b_factor",
        label="Second factor weaker",
        category="ownership",
        points=5,
        severity="low",
        explanation="Should be deduplicated in favour of higher points.",
    )
    f_high = RiskFactor(
        key="a_factor",
        label="Primary factor",
        category="privilege",
        points=70,
        severity="critical",
        explanation="Critical privilege.",
        framework_controls=("ISO27001:A.8.2", "NIS2:Art.21.2(i)"),
    )
    f_zero = RiskFactor(
        key="zero_factor",
        label="Zero points",
        category="general",
        points=0,
        severity="low",
        explanation="Ignored.",
    )
    toxic = ToxicCombination(
        key="combo_1",
        label="Unowned + Privileged",
        bonus_points=30,
        severity="critical",
        matched_factors=("a_factor", "b_factor"),
        explanation="Compound blast radius.",
        remediation="Assign owner and remove static secret.",
        framework_controls=("ISO27001:A.5.17",),
    )

    result = assess(
        (f_low, f_dup_weaker, f_high, f_zero),
        (toxic,),
        calm_notes=("Telemetry check OK", "Telemetry check OK"),
        computed_at=now,
    )
    assert result.raw_points == 115
    assert result.score == 100
    assert result.band == "critical"
    assert [f.key for f in result.factors] == ["a_factor", "b_factor"]
    assert [t.key for t in result.toxic_combinations] == ["combo_1"]
    assert result.calm_notes == ("Telemetry check OK",)
    assert result.framework_controls == ("ISO27001:A.5.17", "ISO27001:A.5.9", "ISO27001:A.8.2", "NIS2:Art.21.2(i)")
    assert "toxic combination" in result.summary.lower()

    restored = RiskAssessment.from_dict(result.as_dict())
    assert restored.score == 100
    assert restored.band == "critical"
    assert [f.key for f in restored.factors] == ["a_factor", "b_factor"]
    assert [t.key for t in restored.toxic_combinations] == ["combo_1"]
    assert restored.computed_at == now

    empty = assess((), ())
    assert empty.score == 0
    assert empty.band == "none"
    assert RiskAssessment.from_dict(None).score == 0


def test_risk_score_module_has_zero_ee_imports():
    path = Path(__file__).resolve().parents[1] / "app" / "platform" / "services" / "risk_score.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("ee"), alias.name
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("ee"), node.module
