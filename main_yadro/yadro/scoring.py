"""Deterministic risk level. Only violations whose evidence was verified count.

Each counted violation scores weight(severity) x confidence; the item's score S is the maximum.
With the default weights (high=3, medium=2, low=1, info=0) and thresholds (2.1 / 1.2 / 0.5):
  high   needs a high-severity rule at confidence >= 0.7
  medium a high rule at >= 0.4 or a medium rule at >= 0.6
  low    anything scoring >= 0.5
A rule can never produce a level above its own severity.
"""

from __future__ import annotations

from dataclasses import dataclass

from yadro.config import ScoringSettings

LEVELS = ("high", "medium", "low")


@dataclass
class Scored:
    severity: str
    confidence: float
    verified: bool


def risk(violations: list[Scored], cfg: ScoringSettings) -> tuple[str, float]:
    """(risk_level, risk_score in 0..1)."""
    top_weight = max(cfg.weights.values()) or 1
    best = 0.0
    for v in violations:
        if not v.verified:
            continue
        conf = min(max(v.confidence, 0.0), 1.0)
        best = max(best, round(cfg.weights.get(v.severity, 0) * conf, 6))  # 3 x 0.7 must reach 2.1
    for level in LEVELS:
        if best >= cfg.thresholds[level]:
            return level, round(best / top_weight, 4)
    return "none", round(best / top_weight, 4)


def counted(violations: list[Scored], cfg: ScoringSettings) -> list[Scored]:
    return [v for v in violations if v.verified and cfg.weights.get(v.severity, 0) > 0]
