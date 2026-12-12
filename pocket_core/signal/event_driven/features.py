"""Event value assembly from the C5-C7 auction, the forming candle and the hour.

The data layer owns candles, the 3-candle and 7-candle profiles, the shared
close features, and the one-hour gauge. This module assembles the versioned
27-value vector and the levels the detector and decision engine need.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Dict, FrozenSet, Mapping, Optional, Sequence, Tuple

from pocket_core.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
)
from pocket_core.data.hour_auction import EMPTY_HOUR_AUCTION, HourAuction
from pocket_core.data.shared_features import (
    SharedCandleContext,
    SharedCandleFeatureBuilder,
    slope,
)

from .feature_schema import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    EventSnapshot,
    validate_market_feature_values,
)

# Compatibility alias for callers that imported this name from the package.
FeatureInput = MarketWindow

VALUE_AREA_FRACTION = 0.70


@dataclass(frozen=True)
class FeatureResult:
    schema_version: str
    event_timestamp: float
    event_price: float
    features: Mapping[str, float]
    levels: Mapping[str, float]
    bin_size: float
    available_features: FrozenSet[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        for name in self.available_features:
            if name not in self.features:
                raise ValueError(
                    f"Value {name!r} is marked available but missing from the vector"
                )
        for name in self.features:
            if name not in self.available_features:
                raise ValueError(
                    f"Value {name!r} is present but not marked available"
                )

    @property
    def is_complete(self) -> bool:
        """True when every canonical value is present."""
        return set(FEATURE_NAMES) <= set(self.features)


class EventFeatureBuilder:
    """Build the canonical 27-value vector for the auction event engine."""

    def __init__(
        self,
        context_builder: Optional[SharedCandleFeatureBuilder] = None,
    ) -> None:
        self._context_builder = context_builder or SharedCandleFeatureBuilder()

    def build(
        self,
        source: MarketWindow,
        context: Optional[SharedCandleContext] = None,
        hour: Optional[HourAuction] = None,
    ) -> FeatureResult:
        context = context or self._context_builder.build(
            source.completed_candles,
            source.min_tick_size,
        )
        hour = hour or EMPTY_HOUR_AUCTION
        atr7 = float(context.atr_7)
        if atr7 <= 0:
            raise InsufficientFeatureData("ATR_7 must be positive")

        levels = dict(context.levels)
        if not context.swing_profile_ready or not {
            "poc_3",
            "vah_3",
            "val_3",
        } <= set(levels):
            raise InsufficientFeatureData("C5-C7 value profile is not ready")

        price = float(source.current_price)
        open_price = float(source.forming_open_price)
        elapsed = max(source.event_timestamp - source.forming_open_timestamp, 0.0)
        elapsed_floor = max(elapsed, 2.0)

        high_3 = float(levels["high_3"])
        low_3 = float(levels["low_3"])
        high_7 = float(levels["high_7"])
        low_7 = float(levels["low_7"])
        poc_3 = float(levels["poc_3"])
        vah_3 = float(levels["vah_3"])
        val_3 = float(levels["val_3"])

        forming_prices = [open_price, *(tick.price for tick in source.forming_ticks)]
        forming_high = max(forming_prices)
        forming_low = min(forming_prices)
        forming_range = forming_high - forming_low
        outside_ticks = sum(
            1
            for tick in source.forming_ticks
            if tick.price < val_3 or tick.price > vah_3
        )

        macro_closes = [float(candle.close) for candle in source.macro_candles]
        swing_closes = [float(candle.close) for candle in source.swing_candles]
        roc_7 = slope(macro_closes) / atr7
        roc_3 = slope(swing_closes) / atr7
        roc_8 = (price - open_price) / (elapsed_floor / CANDLE_SECONDS * atr7)

        features: Dict[str, float] = {
            "zone_3": float(_zone(price, low_3, val_3, poc_3, vah_3, high_3)),
            "dist_poc_3_atr": (price - poc_3) / atr7,
            "outside_value_3_atr": _outside_value(price, vah_3, val_3) / atr7,
            "dist_high_3_atr": (price - high_3) / atr7,
            "dist_low_3_atr": (price - low_3) / atr7,
            "time_outside_value_8": (
                outside_ticks / len(source.forming_ticks)
                if source.forming_ticks
                else 0.0
            ),
            "roc_7": roc_7,
            "roc_3": roc_3,
            "roc_8": roc_8,
            "roc_3_vs_7": roc_3 - roc_7,
            "roc_8_vs_3": roc_8 - roc_3,
            "range_3_atr": (high_3 - low_3) / atr7,
            "atr_7_pct_price": 100.0 * atr7 / price,
            "elapsed_8": min(1.0, elapsed / CANDLE_SECONDS),
        }
        if forming_range > 0:
            features["range_pos_8"] = (price - forming_low) / forming_range

        acceleration = _acceleration(source, price, atr7)
        if acceleration is not None:
            features["accel_8"] = acceleration

        for name in (
            "va_overlap_3v7",
            "poc_migration_3v7",
            "acceptance_time_ratio",
        ):
            value = context.close_features.get(name)
            if value is not None:
                features[name] = float(value)

        if hour.control_ready:
            features["control_z_1h"] = float(hour.control_z)
            features["spell_minutes"] = float(hour.spell_minutes)
            features["rotations_1h"] = float(hour.rotations_per_hour)
            features["efficiency_1h"] = float(hour.efficiency)
        if hour.edge_hold_above is not None:
            features["edge_hold_above_1h"] = float(hour.edge_hold_above)
        if hour.edge_hold_below is not None:
            features["edge_hold_below_1h"] = float(hour.edge_hold_below)
        features["edge_visits_above_1h"] = float(hour.edge_visits_above)
        features["edge_visits_below_1h"] = float(hour.edge_visits_below)

        validate_market_feature_values(features)

        detector_levels = {
            "atr_7": atr7,
            "high_3": high_3,
            "low_3": low_3,
            "high_7": high_7,
            "low_7": low_7,
            "poc_3": poc_3,
            "vah_3": vah_3,
            "val_3": val_3,
        }
        return FeatureResult(
            schema_version=FEATURE_SCHEMA_VERSION,
            event_timestamp=source.event_timestamp,
            event_price=price,
            features=MappingProxyType(features),
            levels=MappingProxyType(detector_levels),
            bin_size=max(atr7 / 20.0, source.min_tick_size),
            available_features=frozenset(features),
        )

    @staticmethod
    def _minute_of_day(timestamp: float) -> int:
        return int(timestamp // CANDLE_SECONDS) % 1440


def build_event_snapshot(
    *,
    asset: str,
    source: MarketWindow,
    result: FeatureResult,
    event_id: int,
    event_direction: int,
    trigger_level: str,
    event_timestamp: float,
) -> EventSnapshot:
    """Build one immutable event record from a detection result."""
    return EventSnapshot(
        timestamp=event_timestamp,
        asset=asset,
        price=result.event_price,
        event_id=event_id,
        event_direction=event_direction,
        trigger_level=trigger_level,
        feature_schema_version=result.schema_version,
        features=result.features,
        available_features=result.available_features,
        levels=result.levels,
    )


def _zone(
    price: float,
    low_3: float,
    val_3: float,
    poc_3: float,
    vah_3: float,
    high_3: float,
) -> int:
    if price < low_3:
        return 1
    if price < val_3:
        return 2
    if price < poc_3:
        return 3
    if price < vah_3:
        return 4
    if price <= high_3:
        return 5
    return 6


def _outside_value(price: float, vah_3: float, val_3: float) -> float:
    if price > vah_3:
        return price - vah_3
    if price < val_3:
        return price - val_3
    return 0.0


def _acceleration(
    source: MarketWindow,
    price: float,
    atr7: float,
    min_points: int = 2,
) -> Optional[float]:
    """Second-half minus first-half forming velocity, in ATR per minute."""
    elapsed = source.event_timestamp - source.forming_open_timestamp
    if elapsed < 4.0:
        return None
    midpoint = source.forming_open_timestamp + elapsed / 2.0
    points: Sequence[Tuple[float, float]] = [
        (source.forming_open_timestamp, source.forming_open_price),
        *((tick.timestamp, tick.price) for tick in source.forming_ticks),
    ]
    first = [point for point in points if point[0] <= midpoint]
    second = [point for point in points if point[0] >= midpoint]
    if len(first) < min_points or len(second) < min_points:
        return None
    first_minutes = max((first[-1][0] - first[0][0]) / CANDLE_SECONDS, 1.0 / 60.0)
    second_minutes = max(
        (source.event_timestamp - second[0][0]) / CANDLE_SECONDS, 1.0 / 60.0
    )
    first_velocity = (first[-1][1] - first[0][1]) / first_minutes
    second_velocity = (price - second[0][1]) / second_minutes
    return (second_velocity - first_velocity) / atr7


__all__ = [
    "CandleSnapshot",
    "EventFeatureBuilder",
    "FeatureInput",
    "FeatureResult",
    "InsufficientFeatureData",
    "PriceTick",
    "VALUE_AREA_FRACTION",
    "build_event_snapshot",
]
