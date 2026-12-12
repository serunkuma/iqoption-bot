"""Shared, price-independent candle-close features.

This module owns the primitive value-profile and candle math. It produces a
``SharedCandleContext`` once per completed candle. Price-dependent and
forming-candle features are computed by models from this context.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict, FrozenSet, Mapping, Sequence, Tuple

from pocket_core.data.candles import (
    CANDLE_SECONDS,
    CandleCoverage,
    CandleSnapshot,
    InsufficientFeatureData,
    PriceTick,
)

VALUE_AREA_FRACTION = 0.70


@dataclass(frozen=True)
class ValueProfile:
    poc: float
    vah: float
    val: float
    bins: Mapping[int, int]
    bin_size: float


@dataclass(frozen=True)
class SharedCandleContext:
    """Completed-candle levels and close metrics shared by every model."""

    as_of: float
    atr_7: float
    levels: Mapping[str, float]
    close_features: Mapping[str, float]
    nodes: Mapping[str, Tuple[float, ...]]
    coverage: CandleCoverage
    profile_ready: bool
    available_features: FrozenSet[str]
    swing_profile_ready: bool = False

    @property
    def features(self) -> Mapping[str, float]:
        """Compatibility view used by model code; close features only."""
        return self.close_features

    def to_dict(self) -> Dict[str, object]:
        return {
            "as_of": self.as_of,
            "atr_7": self.atr_7,
            "levels": dict(self.levels),
            "close_features": dict(self.close_features),
            "coverage": self.coverage.to_dict(),
            "profile_ready": self.profile_ready,
            "swing_profile_ready": self.swing_profile_ready,
            "available_features": sorted(self.available_features),
        }


class SharedCandleFeatureBuilder:
    """Build the canonical close-time context from C0-C7."""

    def build(
        self,
        candles: Sequence[CandleSnapshot],
        min_tick_size: float,
    ) -> SharedCandleContext:
        candles = tuple(candles)[-8:]
        if len(candles) < 8:
            raise InsufficientFeatureData("Candle context requires 8 completed candles")
        if not math.isfinite(min_tick_size) or min_tick_size <= 0:
            raise ValueError("Minimum tick size must be finite and positive")

        macro = candles[-7:]
        swing = candles[-3:]
        atr7 = atr(candles)
        if atr7 <= 0:
            raise InsufficientFeatureData("ATR_7 must be positive")

        high7 = max(candle.high for candle in macro)
        low7 = min(candle.low for candle in macro)
        high3 = max(candle.high for candle in swing)
        low3 = min(candle.low for candle in swing)
        if high7 <= low7 or high3 <= low3:
            raise InsufficientFeatureData("Candle ranges must have positive width")

        coverage = CandleCoverage(
            completed_candles=len(candles),
            covered_candles=sum(
                1 for candle in macro if candle.tick_count > 0 and candle.ticks
            ),
        )
        profile_ready = False
        swing_profile_ready = False
        profile7 = None
        profile3 = None
        bin_size = max(atr7 / 20.0, min_tick_size)
        macro_ticks: Tuple[PriceTick, ...] = ()
        swing_ticks: Tuple[PriceTick, ...] = ()
        if all(candle.ticks for candle in swing):
            swing_ticks = tuple(tick for candle in swing for tick in candle.ticks)
            profile3 = build_profile(swing_ticks, bin_size)
            swing_profile_ready = (
                len(profile3.bins) >= 3 and profile3.vah > profile3.val
            )
        if coverage.profile_ready:
            macro_ticks = tuple(tick for candle in macro for tick in candle.ticks)
            if not swing_ticks:
                swing_ticks = tuple(tick for candle in swing for tick in candle.ticks)
            profile7 = build_profile(macro_ticks, bin_size)
            if profile3 is None:
                profile3 = build_profile(swing_ticks, bin_size)
            profile_ready = (
                len(profile7.bins) >= 3
                and len(profile3.bins) >= 3
                and profile7.vah > profile7.val
                and profile3.vah > profile3.val
            )

        levels: Dict[str, float] = {
            "atr_7": atr7,
            "high_7": high7,
            "low_7": low7,
            "high_3": high3,
            "low_3": low3,
        }
        nodes: Dict[str, Tuple[float, ...]] = {}
        macro_closes = [candle.close for candle in macro]
        close_features: Dict[str, float] = {
            "swing_efficiency_3": swing_efficiency(swing),
            "range_compression_3v7": (high3 - low3) / (high7 - low7),
            "slope_shift_3v7": (
                slope([candle.close for candle in swing])
                - slope(macro_closes)
            )
            / atr7,
            "consecutive_dir_count": float(consecutive_direction(macro)),
        }

        rejection_wick = rejection_level(swing)
        if rejection_wick is not None:
            levels["rejection_wick_3"] = rejection_wick

        if swing_profile_ready and profile3 is not None:
            levels.update(
                {
                    "poc_3": profile3.poc,
                    "vah_3": profile3.vah,
                    "val_3": profile3.val,
                }
            )

        if profile_ready and profile7 is not None and profile3 is not None:
            levels.update(
                {
                    "poc_7": profile7.poc,
                    "vah_7": profile7.vah,
                    "val_7": profile7.val,
                }
            )
            nodes["hvn_7"] = node_prices(profile7, high=True)
            nodes["lvn_7"] = node_prices(profile7, high=False)
            nodes["lvn_3"] = node_prices(profile3, high=False)

            outside_ticks = sum(
                tick.price < profile7.val or tick.price > profile7.vah
                for tick in swing_ticks
            )
            overlap = max(
                0.0,
                min(profile3.vah, profile7.vah) - max(profile3.val, profile7.val),
            )
            union = max(profile3.vah, profile7.vah) - min(profile3.val, profile7.val)
            close_features.update(
                {
                    "va_width_atr_7": (profile7.vah - profile7.val) / atr7,
                    "poc_skew_7": (profile7.poc - profile7.val)
                    / (profile7.vah - profile7.val),
                    "poc_migration_3v7": (profile3.poc - profile7.poc) / atr7,
                    "va_overlap_3v7": overlap / union if union > 0 else 0.0,
                    "acceptance_time_ratio": (
                        outside_ticks / len(swing_ticks) if swing_ticks else 0.0
                    ),
                    "boundary_touch_count_7": float(
                        boundary_touch_count(
                            macro, profile7.vah, profile7.val, bin_size
                        )
                    ),
                    "san_regime_state": float(
                        structure_state(macro, profile7, profile3)
                    ),
                }
            )

        return SharedCandleContext(
            as_of=candles[-1].start_timestamp + CANDLE_SECONDS,
            atr_7=atr7,
            levels=MappingProxyType(levels),
            close_features=MappingProxyType(close_features),
            nodes=MappingProxyType(nodes),
            coverage=coverage,
            profile_ready=profile_ready,
            available_features=frozenset(close_features),
            swing_profile_ready=swing_profile_ready,
        )


def atr(candles: Sequence[CandleSnapshot]) -> float:
    ranges = true_ranges(candles)
    return sum(ranges) / len(ranges) if ranges else 0.0


def true_ranges(candles: Sequence[CandleSnapshot]) -> Tuple[float, ...]:
    return tuple(
        max(
            current.high - current.low,
            abs(current.high - previous.close),
            abs(current.low - previous.close),
        )
        for previous, current in zip(candles, candles[1:])
    )


def bollinger_percent_b(closes: Sequence[float], multiplier: float = 2.0) -> float:
    """Position of the latest close inside a simple Bollinger band, in [0, 1].

    Returns 0.5 when the window is too short or the standard deviation is zero.
    """
    values = tuple(float(value) for value in closes)
    if len(values) < 2:
        return 0.5
    mid = sum(values) / len(values)
    variance = sum((value - mid) ** 2 for value in values) / len(values)
    std = math.sqrt(variance)
    if std <= 0.0:
        return 0.5
    upper = mid + multiplier * std
    lower = mid - multiplier * std
    width = upper - lower
    if width <= 0.0:
        return 0.5
    return max(0.0, min(1.0, (values[-1] - lower) / width))


def build_profile(
    ticks: Sequence[PriceTick],
    bin_size: float,
) -> ValueProfile:
    if not math.isfinite(bin_size) or bin_size <= 0:
        raise ValueError("Profile bin size must be finite and positive")
    counts = Counter(math.floor(tick.price / bin_size) for tick in ticks)
    if not counts:
        raise InsufficientFeatureData("At least one tick is required for a value profile")
    first, last = min(counts), max(counts)
    populated = {index: counts.get(index, 0) for index in range(first, last + 1)}
    poc_bin = min(populated, key=lambda index: (-populated[index], index))
    target = len(ticks) * VALUE_AREA_FRACTION
    total = populated[poc_bin]
    low_bin = high_bin = poc_bin
    while total < target and (low_bin > first or high_bin < last):
        below = populated.get(low_bin - 1, 0) if low_bin > first else -1
        above = populated.get(high_bin + 1, 0) if high_bin < last else -1
        if below >= above:
            low_bin -= 1
            total += max(0, below)
        else:
            high_bin += 1
            total += max(0, above)
    return ValueProfile(
        poc=(poc_bin + 0.5) * bin_size,
        vah=(high_bin + 1.0) * bin_size,
        val=low_bin * bin_size,
        bins=MappingProxyType(populated),
        bin_size=bin_size,
    )


def node_prices(profile: ValueProfile, high: bool) -> Tuple[float, ...]:
    indices = sorted(profile.bins)
    poc_index = min(indices, key=lambda index: (-profile.bins[index], index))
    if len(indices) < 3:
        candidates = [index for index in indices if index != poc_index]
    elif high:
        candidates = [
            index
            for index in indices[1:-1]
            if profile.bins[index] >= profile.bins[index - 1]
            and profile.bins[index] >= profile.bins[index + 1]
            and index != poc_index
        ]
    else:
        candidates = [
            index
            for index in indices[1:-1]
            if profile.bins[index] <= profile.bins[index - 1]
            and profile.bins[index] <= profile.bins[index + 1]
            and index != poc_index
        ]
    if not candidates:
        candidates = [index for index in indices if index != poc_index]
    return tuple((index + 0.5) * profile.bin_size for index in candidates)


def nearest_node(profile: ValueProfile, price: float, high: bool) -> float:
    nodes = node_prices(profile, high)
    if not nodes:
        raise InsufficientFeatureData(
            "Insufficient profile structure to calculate HVN/LVN distance"
        )
    return min(nodes, key=lambda level: (abs(price - level), level))


def nearest_from(nodes: Sequence[float], price: float) -> float:
    if not nodes:
        raise InsufficientFeatureData("A profile node is required")
    return min(nodes, key=lambda level: (abs(price - level), level))


def slope(values: Sequence[float]) -> float:
    count = len(values)
    if count < 2:
        return 0.0
    mean_x = (count - 1) / 2.0
    mean_y = sum(values) / count
    numerator = sum(
        (index - mean_x) * (value - mean_y) for index, value in enumerate(values)
    )
    denominator = sum((index - mean_x) ** 2 for index in range(count))
    return numerator / denominator if denominator else 0.0


def consecutive_direction(candles: Sequence[CandleSnapshot]) -> int:
    count = 0
    direction = 0
    for candle in reversed(candles):
        current = 1 if candle.close > candle.open else -1 if candle.close < candle.open else 0
        if current == 0 or (direction and current != direction):
            break
        direction = current
        count += current
    return count


def swing_efficiency(candles: Sequence[CandleSnapshot]) -> float:
    body_sum = sum(abs(candle.close - candle.open) for candle in candles)
    net_move = abs(candles[-1].close - candles[0].open)
    return net_move / body_sum if body_sum > 0 else 0.0


def boundary_touch_count(
    candles: Sequence[CandleSnapshot],
    vah: float,
    val: float,
    tolerance: float,
) -> int:
    count = 0
    for candle in candles:
        if candle.close <= vah and any(
            abs(tick.price - vah) <= tolerance for tick in candle.ticks
        ):
            count += 1
        if candle.close >= val and any(
            abs(tick.price - val) <= tolerance for tick in candle.ticks
        ):
            count += 1
    return count


def structure_state(
    candles: Sequence[CandleSnapshot],
    profile7: ValueProfile,
    profile3: ValueProfile,
) -> int:
    failed_up = any(
        candle.high > profile7.vah and candle.close <= profile7.vah
        for candle in candles[-2:]
    )
    failed_down = any(
        candle.low < profile7.val and candle.close >= profile7.val
        for candle in candles[-2:]
    )
    if failed_up or failed_down:
        return 2
    overlap = max(
        0.0,
        min(profile3.vah, profile7.vah) - max(profile3.val, profile7.val),
    )
    union = max(profile3.vah, profile7.vah) - min(profile3.val, profile7.val)
    overlap_ratio = overlap / union if union > 0 else 1.0
    slope7 = slope([candle.close for candle in candles])
    slope3 = slope([candle.close for candle in candles[-3:]])
    if overlap_ratio < 0.3 and slope3 * slope7 > 0:
        return 1
    return 0


def rejection_level(candles: Sequence[CandleSnapshot]):
    wicks = []
    for candle in candles:
        upper = candle.high - max(candle.open, candle.close)
        lower = min(candle.open, candle.close) - candle.low
        if upper > 0:
            wicks.append((upper, candle.high))
        if lower > 0:
            wicks.append((lower, candle.low))
    if not wicks:
        return None
    _, wick_tip = max(wicks, key=lambda item: (item[0], item[1]))
    return wick_tip
