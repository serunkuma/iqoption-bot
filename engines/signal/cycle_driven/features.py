"""Final feature vector for the cycle-driven signal model.

Five families:

- Streak: the run that defines the condition.
- Cycle: the seven-candle path and its phase.
- Recency: the last three candles versus the prior four.
- Auction: where price sits relative to value.
- Trigger: which measured trigger fired and how fast it moved.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from engines.data.candles import MarketWindow
from engines.data.shared_features import SharedCandleContext

from .c8_trigger import TriggerMeasurement
from .cycle import SevenCandleCycle
from .streak import Streak

FEATURE_SCHEMA_VERSION = "2.0.0"
TRIGGER_KIND_CODES = {
    "none": 0.0,
    "t1": 1.0,
    "t2": 2.0,
    "t3": 3.0,
    "t4": 4.0,
    "t5": 5.0,
    "t6": 6.0,
    "t7": 7.0,
    "bar": 8.0,
}
FEATURE_NAMES = (
    # Streak
    "streak_len",
    "body_slope",
    "wick_growth",
    # Cycle
    "cycle_position",
    "cycle_amplitude_atr",
    "cycle_overlap",
    # Recency
    "recent_position_3",
    "recent_vs_prior_efficiency",
    # Auction
    "value_position",
    "loc_3",
    # Trigger
    "trigger_state",
    "trigger_kind_code",
    "trigger_velocity_atr",
)


@dataclass(frozen=True)
class CycleFeatureResult:
    schema_version: str
    timestamp: float
    price: float
    features: Mapping[str, float]
    levels: Mapping[str, float]

    def __post_init__(self) -> None:
        if set(self.features) != set(FEATURE_NAMES):
            raise ValueError("Cycle feature vector does not match the schema")


class CycleFeatureBuilder:
    """Build the streak, cycle, recency, auction and trigger vector."""

    def build(
        self,
        source: MarketWindow,
        context: SharedCandleContext,
        streak: Streak,
        cycle: SevenCandleCycle,
        trigger: TriggerMeasurement,
    ) -> CycleFeatureResult:
        price = float(source.current_price)
        atr = float(context.atr_7)
        if atr <= 0:
            raise ValueError("ATR_7 must be positive")
        levels = context.levels
        high_7 = float(levels["high_7"])
        low_7 = float(levels["low_7"])
        vah_7 = float(levels.get("vah_7", high_7))
        val_7 = float(levels.get("val_7", low_7))
        vah_3 = float(levels.get("vah_3", vah_7))
        val_3 = float(levels.get("val_3", val_7))

        value_position = (
            1.0 if price > vah_7 else -1.0 if price < val_7 else 0.0
        )
        loc_3 = _loc_3(price, vah_3, val_3, atr)
        trigger_state = (
            1.0 if trigger.state == "accept" else -1.0 if trigger.state == "reject" else 0.0
        )
        features = {
            "streak_len": float(streak.length),
            "body_slope": float(streak.body_slope),
            "wick_growth": float(streak.wick_growth),
            "cycle_position": float(cycle.position),
            "cycle_amplitude_atr": float(cycle.amplitude_atr),
            "cycle_overlap": float(cycle.overlap),
            "recent_position_3": float(cycle.recent_position),
            "recent_vs_prior_efficiency": float(cycle.recent_vs_prior_efficiency),
            "value_position": value_position,
            "loc_3": loc_3,
            "trigger_state": trigger_state,
            "trigger_kind_code": TRIGGER_KIND_CODES.get(trigger.trigger_kind, 0.0),
            "trigger_velocity_atr": float(trigger.velocity_atr),
        }
        detector_levels = {
            "atr_7": atr,
            "high_7": high_7,
            "low_7": low_7,
            "vah_7": vah_7,
            "val_7": val_7,
            "vah_3": vah_3,
            "val_3": val_3,
            "poc_3": float(levels.get("poc_3", (vah_3 + val_3) / 2.0)),
            "streak_high": streak.last_high,
            "streak_low": streak.last_low,
            "cycle_high": cycle.high,
            "cycle_low": cycle.low,
        }
        return CycleFeatureResult(
            schema_version=FEATURE_SCHEMA_VERSION,
            timestamp=float(source.event_timestamp),
            price=price,
            features=MappingProxyType(features),
            levels=MappingProxyType(detector_levels),
        )


def _loc_3(price: float, vah: float, val: float, atr: float) -> float:
    band = 0.25 * atr
    if price > vah:
        return 2.0
    if price < val:
        return -2.0
    if vah - price <= band:
        return 1.0
    if price - val <= band:
        return -1.0
    return 0.0


__all__ = [
    "CycleFeatureBuilder",
    "CycleFeatureResult",
    "FEATURE_NAMES",
    "FEATURE_SCHEMA_VERSION",
    "TRIGGER_KIND_CODES",
]
