"""Decision for the cycle-driven signal model.

Acceptance in an early or mid cycle trades with the streak (continuation).
Rejection in a late cycle trades against it (mean reversion). The payout floor
is a hard filter, not a calculation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from .c8_trigger import TriggerMeasurement
from .calibration import CycleDrivenCalibration
from .cycle import SevenCandleCycle
from .features import CycleFeatureResult
from .streak import Streak


@dataclass(frozen=True)
class CycleDecision:
    direction: int
    trade_type: str
    probability: float
    reason: str
    streak: Streak
    cycle: SevenCandleCycle
    trigger: TriggerMeasurement

    def __post_init__(self) -> None:
        if self.direction not in (-1, 1):
            raise ValueError("decision direction must be -1 or 1")
        if self.trade_type not in ("continuation", "mean_reversion"):
            raise ValueError(f"Unknown trade type: {self.trade_type}")
        if not math.isfinite(self.probability) or not 0.0 < self.probability < 1.0:
            raise ValueError("decision probability must be in (0, 1)")


def decide(
    streak: Streak,
    cycle: SevenCandleCycle,
    trigger: TriggerMeasurement,
    features: CycleFeatureResult,
    calibration: CycleDrivenCalibration,
    payout: Optional[float] = None,
    probability: Optional[float] = None,
) -> Optional[CycleDecision]:
    """Return the trade decision, or ``None`` to abstain."""

    if not trigger.evaluated or trigger.state == "none":
        return None

    effective_payout = (
        float(calibration.payout_floor) if payout is None else float(payout)
    )
    if effective_payout < calibration.payout_floor:
        return None

    if trigger.state == "accept":
        if calibration.mode == "rule" and cycle.position > 0.5:
            return None
        direction = streak.direction
        trade_type = "continuation"
    elif trigger.state == "reject":
        if calibration.mode == "rule" and cycle.position < 0.5:
            return None
        direction = -streak.direction
        trade_type = "mean_reversion"
    else:
        return None

    model_probability = (
        float(probability)
        if probability is not None
        else float(calibration.rule_probability)
    )
    if model_probability < calibration.min_probability:
        return None

    return CycleDecision(
        direction=direction,
        trade_type=trade_type,
        probability=model_probability,
        reason=f"cycle_{cycle.shape}_{trigger.state}",
        streak=streak,
        cycle=cycle,
        trigger=trigger,
    )


__all__ = ["CycleDecision", "decide"]
