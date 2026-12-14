"""Shared signal-quality contract for rank and calibrated signals.

The contract keeps one meaning for every downstream gate:

- ``confidence`` is a rank/score for manual/ranking models and the calibrated
  win probability for trained models.
- ``probability`` equals ``confidence`` for rank signals. A calibrated signal
  must explicitly set ``confidence_is_calibrated_probability=True`` and supply
  a probability that matches its confidence.
- ``risk_adjusted_edge`` is the probability above a coin flip.
- ``risk_score`` is a 0-1 loss-risk assessment; when omitted it defaults to
  ``1 - probability``.

Downstream gates must not treat a rank score as a calibrated probability.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

CALIBRATION_TOLERANCE = 1e-6


@dataclass(frozen=True)
class SignalQuality:
    confidence: float
    probability: float
    risk_score: float
    risk_adjusted_edge: float
    confidence_is_calibrated_probability: bool


def _clamp(value: float, name: str) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    return max(0.0, min(0.99, float(value)))


def normalize_quality(
    confidence: float,
    *,
    calibrated: bool = False,
    probability: Optional[float] = None,
    risk_score: Optional[float] = None,
) -> SignalQuality:
    """Return a consistent quality record.

    Rank signals ignore any declared probability so a rank score can never be
    mistaken for a calibrated probability. Calibrated signals must declare a
    probability matching their confidence.
    """
    confidence_value = _clamp(confidence, "confidence")
    if calibrated:
        if probability is None:
            raise ValueError("calibrated signals require a probability")
        probability_value = _clamp(probability, "probability")
        if abs(probability_value - confidence_value) > CALIBRATION_TOLERANCE:
            raise ValueError(
                "calibrated confidence must equal probability "
                f"({confidence_value} != {probability_value})"
            )
    else:
        probability_value = confidence_value

    risk = (
        _clamp(risk_score, "risk_score")
        if risk_score is not None
        else 1.0 - probability_value
    )
    edge = max(0.0, probability_value - 0.5)
    quality = SignalQuality(
        confidence=confidence_value,
        probability=probability_value,
        risk_score=risk,
        risk_adjusted_edge=edge,
        confidence_is_calibrated_probability=bool(calibrated),
    )
    validate_quality(quality)
    return quality


def rank_quality(confidence: float) -> SignalQuality:
    return normalize_quality(confidence, calibrated=False)


def calibrated_quality(probability: float) -> SignalQuality:
    return normalize_quality(
        probability,
        calibrated=True,
        probability=probability,
    )


def validate_quality(quality: SignalQuality) -> None:
    """Raise when a quality record violates the shared contract."""
    if quality.confidence_is_calibrated_probability:
        if abs(quality.probability - quality.confidence) > CALIBRATION_TOLERANCE:
            raise ValueError("calibrated confidence must equal probability")
    elif abs(quality.probability - quality.confidence) > CALIBRATION_TOLERANCE:
        raise ValueError("rank signals must derive probability from confidence")
    expected_edge = max(0.0, quality.probability - 0.5)
    if abs(quality.risk_adjusted_edge - expected_edge) > CALIBRATION_TOLERANCE:
        raise ValueError("risk_adjusted_edge must equal max(0, probability - 0.5)")
    for name in ("confidence", "probability", "risk_score", "risk_adjusted_edge"):
        value = getattr(quality, name)
        if not math.isfinite(value) or value < 0.0 or value > 1.0:
            raise ValueError(f"{name} must be finite and in [0, 1]")
