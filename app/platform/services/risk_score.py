"""Shared, explainable 0-100 composite risk scoring contract (Wave 24, #967; reusable for #640).

Lives in Assizio Core (``app/platform/services/``) with zero imports from ``ee`` or SQLAlchemy
so Identity risk scoring (Wave 24) and All-Asset risk scoring (Wave 32+, #640) share one
transparent, deterministic data model.

Design invariants:
- Every point in the score is traceable to an explicit ``RiskFactor`` or ``ToxicCombination``.
- Scores are deterministically clamped to ``[0, 100]`` and mapped to five bands:
  ``none`` (0), ``low`` (1-24), ``medium`` (25-49), ``high`` (50-74), ``critical`` (75-100).
- Serialized dictionaries carry only plain primitives (strings, ints, lists) and never secret
  material or raw vendor blobs.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

RISK_BANDS: tuple[str, ...] = ("none", "low", "medium", "high", "critical")
RISK_BAND_LABELS: dict[str, str] = {
    "none": "Calm",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "critical": "Critical",
}
RISK_BAND_TONES: dict[str, str] = {
    "none": "ok",
    "low": "info",
    "medium": "warn",
    "high": "warn",
    "critical": "bad",
}
RISK_BAND_RANK: dict[str, int] = {band: idx for idx, band in enumerate(RISK_BANDS)}

# Inclusive lower thresholds for each non-zero risk band.
BAND_THRESHOLD_CRITICAL = 75
BAND_THRESHOLD_HIGH = 50
BAND_THRESHOLD_MEDIUM = 25
BAND_THRESHOLD_LOW = 1


def clamp_score(raw: int) -> int:
    """Clamp an integer risk score into the inclusive ``0..100`` range."""
    if raw <= 0:
        return 0
    if raw >= 100:
        return 100
    return int(raw)


def band_for_score(score: int) -> str:
    """Map a clamped 0-100 score onto one of ``RISK_BANDS``."""
    val = clamp_score(score)
    if val >= BAND_THRESHOLD_CRITICAL:
        return "critical"
    if val >= BAND_THRESHOLD_HIGH:
        return "high"
    if val >= BAND_THRESHOLD_MEDIUM:
        return "medium"
    if val >= BAND_THRESHOLD_LOW:
        return "low"
    return "none"


@dataclass(frozen=True)
class RiskFactor:
    """One explainable risk driver contributing non-negative points to a composite score."""

    key: str
    label: str
    category: str  # e.g. "privilege", "credential", "ownership", "lifecycle", "provenance", "blast_radius"
    points: int
    severity: str  # "critical" | "high" | "medium" | "low"
    explanation: str
    remediation: str = ""
    remediation_url: str = ""
    framework_controls: tuple[str, ...] = ()
    max_points: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "category": self.category,
            "points": max(0, int(self.points)),
            "max_points": int(self.max_points) if self.max_points is not None else max(0, int(self.points)),
            "severity": self.severity,
            "explanation": self.explanation,
            "remediation": self.remediation,
            "remediation_url": self.remediation_url,
            "framework_controls": list(self.framework_controls),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RiskFactor:
        pts = max(0, int(raw.get("points") or 0))
        raw_max = raw.get("max_points")
        return cls(
            key=str(raw.get("key") or ""),
            label=str(raw.get("label") or ""),
            category=str(raw.get("category") or "general"),
            points=pts,
            severity=str(raw.get("severity") or "low"),
            explanation=str(raw.get("explanation") or ""),
            remediation=str(raw.get("remediation") or ""),
            remediation_url=str(raw.get("remediation_url") or ""),
            framework_controls=tuple(str(c) for c in (raw.get("framework_controls") or ()) if c),
            max_points=max(pts, int(raw_max)) if raw_max is not None else pts,
        )


@dataclass(frozen=True)
class ToxicCombination:
    """Explicit compound-risk multiplier when multiple independent factors co-occur."""

    key: str
    label: str
    bonus_points: int
    severity: str  # "critical" | "high"
    matched_factors: tuple[str, ...]
    explanation: str
    remediation: str = ""
    framework_controls: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "bonus_points": max(0, int(self.bonus_points)),
            "severity": self.severity,
            "matched_factors": list(self.matched_factors),
            "explanation": self.explanation,
            "remediation": self.remediation,
            "framework_controls": list(self.framework_controls),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ToxicCombination:
        return cls(
            key=str(raw.get("key") or ""),
            label=str(raw.get("label") or ""),
            bonus_points=max(0, int(raw.get("bonus_points") or 0)),
            severity=str(raw.get("severity") or "critical"),
            matched_factors=tuple(str(k) for k in (raw.get("matched_factors") or ()) if k),
            explanation=str(raw.get("explanation") or ""),
            remediation=str(raw.get("remediation") or ""),
            framework_controls=tuple(str(c) for c in (raw.get("framework_controls") or ()) if c),
        )


@dataclass(frozen=True)
class RiskAssessment:
    """Complete deterministic, human-explainable risk assessment for one entity."""

    score: int
    band: str
    raw_points: int
    factors: tuple[RiskFactor, ...] = ()
    toxic_combinations: tuple[ToxicCombination, ...] = ()
    calm_notes: tuple[str, ...] = ()
    summary: str = ""
    computed_at: datetime | None = None
    framework_controls: tuple[str, ...] = field(default=())

    @property
    def tone(self) -> str:
        return RISK_BAND_TONES.get(self.band, "muted")

    @property
    def band_label(self) -> str:
        return RISK_BAND_LABELS.get(self.band, self.band.title())

    def as_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "band": self.band,
            "raw_points": self.raw_points,
            "summary": self.summary,
            "computed_at": self.computed_at.isoformat() if self.computed_at else None,
            "factors": [f.as_dict() for f in self.factors],
            "toxic_combinations": [t.as_dict() for t in self.toxic_combinations],
            "calm_notes": list(self.calm_notes),
            "framework_controls": list(self.framework_controls),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> RiskAssessment:
        if not isinstance(raw, Mapping):
            return assess((), ())
        factors = tuple(
            RiskFactor.from_dict(item)
            for item in (raw.get("factors") or ())
            if isinstance(item, Mapping)
        )
        toxics = tuple(
            ToxicCombination.from_dict(item)
            for item in (raw.get("toxic_combinations") or ())
            if isinstance(item, Mapping)
        )
        calm_notes = tuple(str(n) for n in (raw.get("calm_notes") or ()) if n)
        computed_raw = raw.get("computed_at")
        computed_at: datetime | None = None
        if isinstance(computed_raw, str) and computed_raw.strip():
            try:
                parsed = datetime.fromisoformat(computed_raw.strip().replace("Z", "+00:00"))
                computed_at = (
                    parsed.astimezone(timezone.utc).replace(tzinfo=None)
                    if parsed.tzinfo is not None
                    else parsed
                )
            except ValueError:
                computed_at = None
        return assess(factors, toxics, calm_notes=calm_notes, computed_at=computed_at)


def _summary_sentence(
    score: int,
    band: str,
    factors: tuple[RiskFactor, ...],
    toxics: tuple[ToxicCombination, ...],
) -> str:
    if score == 0 or not factors:
        return "No active identity risk factors detected."
    top = ", ".join(f.label.lower() for f in factors[:2])
    if toxics:
        noun = "toxic combination" if len(toxics) == 1 else "toxic combinations"
        return f"{RISK_BAND_LABELS[band]} risk ({score}/100) with {len(toxics)} {noun}; driven by {top}."
    return f"{RISK_BAND_LABELS[band]} risk ({score}/100) driven by {top}."


def assess(
    factors: Iterable[RiskFactor],
    toxic_combinations: Iterable[ToxicCombination] = (),
    *,
    calm_notes: Iterable[str] = (),
    computed_at: datetime | None = None,
) -> RiskAssessment:
    """Combine factors and toxic combinations into a clamped, deterministically ordered ``RiskAssessment``."""
    # Deduplicate by key (keeping the highest-weight entry if a caller supplies duplicates).
    by_factor: dict[str, RiskFactor] = {}
    for item in factors:
        if item.points <= 0:
            continue
        prev = by_factor.get(item.key)
        if prev is None or item.points > prev.points:
            by_factor[item.key] = item

    ordered_factors = tuple(
        sorted(by_factor.values(), key=lambda f: (-int(f.points), f.key))
    )

    by_toxic: dict[str, ToxicCombination] = {}
    for combo in toxic_combinations:
        if combo.bonus_points <= 0:
            continue
        prev_t = by_toxic.get(combo.key)
        if prev_t is None or combo.bonus_points > prev_t.bonus_points:
            by_toxic[combo.key] = combo

    ordered_toxics = tuple(
        sorted(by_toxic.values(), key=lambda t: (-int(t.bonus_points), t.key))
    )

    raw_points = sum(f.points for f in ordered_factors) + sum(t.bonus_points for t in ordered_toxics)
    score = clamp_score(raw_points)
    band = band_for_score(score)

    controls = tuple(
        sorted(
            {
                ctrl
                for f in ordered_factors
                for ctrl in f.framework_controls
            }
            | {
                ctrl
                for t in ordered_toxics
                for ctrl in t.framework_controls
            }
        )
    )
    cleaned_notes = tuple(dict.fromkeys(str(n).strip() for n in calm_notes if str(n).strip()))
    summary = _summary_sentence(score, band, ordered_factors, ordered_toxics)

    return RiskAssessment(
        score=score,
        band=band,
        raw_points=raw_points,
        factors=ordered_factors,
        toxic_combinations=ordered_toxics,
        calm_notes=cleaned_notes,
        summary=summary,
        computed_at=computed_at,
        framework_controls=controls,
    )


__all__ = [
    "BAND_THRESHOLD_CRITICAL",
    "BAND_THRESHOLD_HIGH",
    "BAND_THRESHOLD_LOW",
    "BAND_THRESHOLD_MEDIUM",
    "RISK_BANDS",
    "RISK_BAND_LABELS",
    "RISK_BAND_RANK",
    "RISK_BAND_TONES",
    "RiskAssessment",
    "RiskFactor",
    "ToxicCombination",
    "assess",
    "band_for_score",
    "clamp_score",
]
