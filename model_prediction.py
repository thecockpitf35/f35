# -*- coding: utf-8 -*-
"""Nested multiplier probability contract (Tier-3)."""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class ModelPrediction:
    p_ge_2x: Optional[float]
    p_ge_3x: Optional[float]
    p_ge_5x: Optional[float]
    p_ge_10x: Optional[float]
    model_version: str
    schema_hash: str
    calibrated: bool = False
    uncertainty: Optional[float] = None
    source: str = "threshold_heads"

    def validate(self) -> None:
        probs = (self.p_ge_2x, self.p_ge_3x, self.p_ge_5x, self.p_ge_10x)
        if any(p is None for p in probs):
            raise ValueError("One or more target probabilities are missing")
        for p in probs:
            if not math.isfinite(p) or p < 0.0 or p > 1.0:
                raise ValueError(f"Invalid target probability: {p}")
        # Nested events: >=10 ⇒ >=5 ⇒ >=3 ⇒ >=2
        if not (
            self.p_ge_10x <= self.p_ge_5x + 1e-9
            and self.p_ge_5x <= self.p_ge_3x + 1e-9
            and self.p_ge_3x <= self.p_ge_2x + 1e-9
        ):
            raise ValueError("Nested probability ordering violated")

    def is_usable(self) -> bool:
        try:
            self.validate()
            return True
        except Exception:
            return False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def enforce_nested_monotone(
    p2: float, p3: float, p5: float, p10: float
) -> tuple:
    """Project to monotone nested probabilities (isotonic on the chain)."""
    p10 = max(0.0, min(1.0, float(p10)))
    p5 = max(p10, min(1.0, float(p5)))
    p3 = max(p5, min(1.0, float(p3)))
    p2 = max(p3, min(1.0, float(p2)))
    return p2, p3, p5, p10


def soft_panel2_eligibility(
    prediction: Optional[ModelPrediction],
    *,
    enabled: bool = True,
    min_p_ge_2x: float = 0.42,
    min_p_ge_3x: float = 0.0,
    require_usable: bool = True,
    higher_target: float = 2.0,
) -> Dict[str, Any]:
    """
    Soft eligibility for Panel 2 — never raises stake.
    Returns {eligible: bool, reason: str, prediction: dict|None}.
    Fail-open (eligible=True) when disabled or prediction missing,
    unless require_usable and enabled with strict mode via min thresholds.
    """
    if not enabled:
        return {"eligible": True, "reason": "tier3_gate_disabled", "prediction": None}

    if prediction is None:
        # Fail-open for missing model so existing sieve still governs
        return {"eligible": True, "reason": "no_prediction_fail_open", "prediction": None}

    if require_usable and not prediction.is_usable():
        return {
            "eligible": False,
            "reason": "prediction_not_usable",
            "prediction": prediction.to_dict(),
        }

    p2 = float(prediction.p_ge_2x or 0.0)
    p3 = float(prediction.p_ge_3x or 0.0)
    p5 = float(prediction.p_ge_5x or 0.0)
    p10 = float(prediction.p_ge_10x or 0.0)

    if p2 < min_p_ge_2x:
        return {
            "eligible": False,
            "reason": f"p_ge_2x={p2:.3f}<{min_p_ge_2x:.3f}",
            "prediction": prediction.to_dict(),
        }

    tgt = float(higher_target or 2.0)
    if tgt >= 10.0 and p10 < 0.08:
        return {
            "eligible": False,
            "reason": f"p_ge_10x={p10:.3f}<0.08 for target 10x",
            "prediction": prediction.to_dict(),
        }
    if tgt >= 5.0 and p5 < 0.15:
        return {
            "eligible": False,
            "reason": f"p_ge_5x={p5:.3f}<0.15 for target 5x",
            "prediction": prediction.to_dict(),
        }
    if tgt >= 3.0 and min_p_ge_3x > 0 and p3 < min_p_ge_3x:
        return {
            "eligible": False,
            "reason": f"p_ge_3x={p3:.3f}<{min_p_ge_3x:.3f}",
            "prediction": prediction.to_dict(),
        }

    return {
        "eligible": True,
        "reason": "tier3_soft_pass",
        "prediction": prediction.to_dict(),
    }
