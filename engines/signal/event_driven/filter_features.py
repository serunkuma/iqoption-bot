"""Causal filter-feature block for the event two-model route.

The directional model reads the canonical 27-value event vector. The regime
filter reads this separately versioned block: price physics, recent tick-path
kinetics and the quarter-hour auction proxy. Both training replay and runtime
must compute the same values from the shared snapshot; there is no second tick
buffer.

Features that cannot be computed are omitted and reported through
``available_features``. They are never replaced with plausible zeros.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Sequence, Tuple

from engines.data.candles import CANDLE_SECONDS, MarketWindow, PriceTick
from engines.data.feature_builder import event_physics
from engines.data.hour_auction import HourAuction

from .location_features import (
    FILTER_LOCATION_FEATURES,
    filter_location_values,
)

FILTER_FEATURE_SCHEMA_VERSION = "2.0.0"

CORE_FILTER_FEATURES: Tuple[str, ...] = (
    # Tick-path kinetics over the recent causal window.
    "velocity_5s",
    "velocity_15s",
    "velocity_30s",
    "acceleration_5s",
    "acceleration_15s",
    "jerk_dispersion_30s",
    # Rotational character and order-flow aggression.
    "chop_ratio_30s",
    "sign_flip_rate_30s",
    "tick_burstiness_5s_30s",
    "realized_vol_ratio_5s_30s",
    # Snapshot physics, normalized by ATR or already bounded.
    "physics_velocity_norm",
    "physics_acceleration_norm",
    "physics_jerk_norm",
    "physics_momentum_norm",
    "physics_micro_noise_norm",
    "physics_tick_count",
    # Directional event context that describes the environment, not the target.
    "event_zone_3",
    "event_roc_7",
    "event_roc_3",
    "event_roc_8",
    "event_roc_3_vs_7",
    "event_roc_8_vs_3",
    "event_range_3_atr",
    "event_accel_8",
    "event_range_pos_8",
    "event_time_outside_value_8",
    "event_elapsed_8",
    "event_atr_7_pct_price",
)

LOCATION_FILTER_FEATURES: Tuple[str, ...] = FILTER_LOCATION_FEATURES

PROXY_FILTER_FEATURES: Tuple[str, ...] = (
    "proxy_control_z",
    "proxy_spell_minutes",
    "proxy_rotations_per_hour",
    "proxy_efficiency",
    "proxy_edge_hold_above",
    "proxy_edge_hold_below",
    "proxy_edge_visits_above",
    "proxy_edge_visits_below",
)

FILTER_FEATURES: Tuple[str, ...] = (
    CORE_FILTER_FEATURES + LOCATION_FILTER_FEATURES + PROXY_FILTER_FEATURES
)

CORE_READINESS = "core"
PROXY_READINESS = "proxy"
READINESS_STATES: Tuple[str, ...] = (CORE_READINESS, PROXY_READINESS)

_TICK_WINDOWS = (5.0, 15.0, 30.0)
_MIN_POINTS = 6
_ATR_FLOOR = 1e-12


@dataclass(frozen=True)
class FilterFeatureResult:
    schema_version: str
    features: Mapping[str, float]
    available_features: FrozenSet[str]
    readiness: str

    def __post_init__(self) -> None:
        if self.schema_version != FILTER_FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported filter feature schema: {self.schema_version}"
            )
        if self.readiness not in READINESS_STATES:
            raise ValueError(f"Unsupported filter readiness: {self.readiness}")
        available = frozenset(self.available_features)
        if available != frozenset(self.features):
            raise ValueError(
                "Declared filter availability must match the value block exactly"
            )
        unknown = available - set(FILTER_FEATURES)
        if unknown:
            raise ValueError(f"Unknown filter features: {sorted(unknown)}")
        for name, value in self.features.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Filter feature {name!r} must be numeric")
            if not math.isfinite(float(value)):
                raise ValueError(f"Filter feature {name!r} must be finite")
        if self.readiness == CORE_READINESS and any(
            name in self.features for name in PROXY_FILTER_FEATURES
        ):
            raise ValueError("Core readiness cannot include proxy features")
        object.__setattr__(
            self, "features", MappingProxyType(dict(self.features))
        )
        object.__setattr__(self, "available_features", available)

    def to_dict(self) -> Dict[str, object]:
        return {
            "filter_feature_schema_version": self.schema_version,
            "readiness": self.readiness,
            "filter_features": {
                name: float(value) for name, value in self.features.items()
            },
            "filter_available_features": sorted(self.available_features),
        }


class FilterFeatureBuilder:
    """Build the filter block from one shared market snapshot."""

    def build(
        self,
        snapshot,
        event_features: Mapping[str, float],
        *,
        event_id: int = 0,
        event_direction: int = 0,
        trigger_level: str = "",
        reading: str = "rotation",
        side: int = 0,
    ) -> FilterFeatureResult:
        source: MarketWindow = snapshot.source
        context = snapshot.candle_context
        physics = event_physics(source, context)
        atr7 = float(context.levels.get("atr_7", 0.0) or 0.0)

        features: Dict[str, float] = {}
        points = _causal_points(source, source.event_timestamp)

        if len(points) >= _MIN_POINTS:
            velocities = _window_velocities(points, source.event_timestamp)
            if velocities is not None:
                for window, name in (
                    (5.0, "velocity_5s"),
                    (15.0, "velocity_15s"),
                    (30.0, "velocity_30s"),
                ):
                    value = velocities.get(window)
                    if value is not None:
                        features[name] = value
                if "velocity_5s" in features and "velocity_15s" in features:
                    features["acceleration_5s"] = (
                        features["velocity_5s"] - features["velocity_15s"]
                    )
                if "velocity_15s" in features and "velocity_30s" in features:
                    features["acceleration_15s"] = (
                        features["velocity_15s"] - features["velocity_30s"]
                    )

            jerk = _jerk_dispersion(points, atr7, source.event_timestamp)
            if jerk is not None:
                features["jerk_dispersion_30s"] = jerk
            chop = _chop_ratio(points, atr7, source.event_timestamp)
            if chop is not None:
                features["chop_ratio_30s"] = chop
            flips = _sign_flip_rate(points, source.event_timestamp)
            if flips is not None:
                features["sign_flip_rate_30s"] = flips
            burst = _tick_burstiness(points, source.event_timestamp)
            if burst is not None:
                features["tick_burstiness_5s_30s"] = burst
            vol_ratio = _realized_vol_ratio(points, source.event_timestamp)
            if vol_ratio is not None:
                features["realized_vol_ratio_5s_30s"] = vol_ratio

        atr_floor = max(atr7, _ATR_FLOOR)
        features["physics_velocity_norm"] = float(physics.velocity) / atr_floor
        features["physics_acceleration_norm"] = (
            float(physics.acceleration) / atr_floor
        )
        features["physics_jerk_norm"] = float(physics.jerk) / atr_floor
        features["physics_momentum_norm"] = float(physics.momentum) / atr_floor
        features["physics_micro_noise_norm"] = (
            float(physics.micro_noise) / atr_floor
        )
        features["physics_tick_count"] = float(physics.tick_count or 0)
        features["event_zone_3"] = float(event_features["zone_3"])
        for name in (
            "roc_7",
            "roc_3",
            "roc_8",
            "roc_3_vs_7",
            "roc_8_vs_3",
            "range_3_atr",
            "atr_7_pct_price",
            "elapsed_8",
            "time_outside_value_8",
        ):
            if name in event_features:
                features[f"event_{name}"] = float(event_features[name])
        for name in ("accel_8", "range_pos_8"):
            if name in event_features:
                features[f"event_{name}"] = float(event_features[name])

        features.update(
            filter_location_values(
                event_features=event_features,
                levels=context.levels,
                price=float(source.current_price),
                event_id=int(event_id),
                event_direction=int(event_direction),
                trigger_level=str(trigger_level),
                reading=str(reading),
                side=int(side),
                timestamp=float(source.event_timestamp),
            )
        )

        quarter: HourAuction = getattr(snapshot, "quarter_auction", None)
        if quarter is not None and quarter.control_ready:
            features["proxy_control_z"] = float(quarter.control_z)
            features["proxy_spell_minutes"] = float(quarter.spell_minutes)
            features["proxy_rotations_per_hour"] = float(
                quarter.rotations_per_hour
            )
            features["proxy_efficiency"] = float(quarter.efficiency)
            features["proxy_edge_visits_above"] = float(quarter.edge_visits_above)
            features["proxy_edge_visits_below"] = float(quarter.edge_visits_below)
            if quarter.edge_hold_above is not None:
                features["proxy_edge_hold_above"] = float(quarter.edge_hold_above)
            if quarter.edge_hold_below is not None:
                features["proxy_edge_hold_below"] = float(quarter.edge_hold_below)

        readiness = (
            PROXY_READINESS
            if any(name in features for name in PROXY_FILTER_FEATURES)
            else CORE_READINESS
        )
        return FilterFeatureResult(
            schema_version=FILTER_FEATURE_SCHEMA_VERSION,
            features=features,
            available_features=frozenset(features),
            readiness=readiness,
        )


def _causal_points(source: MarketWindow, end: float) -> Tuple[PriceTick, ...]:
    """Collect ticks at or before the event, newest window last."""
    points = []
    for candle in source.completed_candles:
        for tick in candle.ticks:
            if tick.timestamp <= end:
                points.append(tick)
    points.extend(
        tick for tick in source.forming_ticks if tick.timestamp <= end
    )
    points.sort(key=lambda tick: (tick.timestamp, tick.sequence))
    return tuple(points)


def _within(points: Sequence[PriceTick], start: float, end: float) -> Sequence[PriceTick]:
    return [tick for tick in points if start <= tick.timestamp <= end]


def _window_velocities(
    points: Sequence[PriceTick], end: float
) -> Optional[Dict[float, float]]:
    result: Dict[float, float] = {}
    for window in _TICK_WINDOWS:
        window_points = _within(points, end - window, end)
        slope = _relative_slope_per_minute(window_points)
        if slope is not None:
            result[window] = slope
    return result or None


def _relative_slope_per_minute(points: Sequence[PriceTick]) -> Optional[float]:
    if len(points) < 3:
        return None
    first = points[0]
    span_minutes = (points[-1].timestamp - first.timestamp) / CANDLE_SECONDS
    if span_minutes <= 0:
        return None
    mean_price = sum(tick.price for tick in points) / len(points)
    if mean_price <= 0:
        return None
    def _centered(value: float) -> float:
        return (value - mean_price) / mean_price

    count = len(points)
    mean_time = sum(
        (tick.timestamp - first.timestamp) / CANDLE_SECONDS for tick in points
    ) / count
    mean_value = sum(_centered(tick.price) for tick in points) / count
    numerator = 0.0
    denominator = 0.0
    for tick in points:
        time_value = (tick.timestamp - first.timestamp) / CANDLE_SECONDS
        value = _centered(tick.price)
        numerator += (time_value - mean_time) * (value - mean_value)
        denominator += (time_value - mean_time) ** 2
    if denominator <= 0:
        return None
    return numerator / denominator


def _relative_returns(points: Sequence[PriceTick]) -> Sequence[Tuple[float, float]]:
    returns = []
    for previous, current in zip(points, points[1:]):
        delta_t = (current.timestamp - previous.timestamp) / CANDLE_SECONDS
        if delta_t <= 0 or previous.price <= 0:
            continue
        returns.append(((current.price - previous.price) / previous.price, delta_t))
    return returns


def _jerk_dispersion(
    points: Sequence[PriceTick], atr7: float, end: float
) -> Optional[float]:
    window = _within(points, end - 30.0, end)
    returns = _relative_returns(window)
    if len(returns) < 4:
        return None
    velocities = [value / delta_t for value, delta_t in returns]
    changes = [
        (velocities[index] - velocities[index - 1])
        for index in range(1, len(velocities))
    ]
    mean_change = sum(changes) / len(changes)
    dispersion = math.sqrt(
        sum((value - mean_change) ** 2 for value in changes) / len(changes)
    )
    scale = max(float(atr7), _ATR_FLOOR)
    return _clip(dispersion / scale, 0.0, 50.0)


def _chop_ratio(
    points: Sequence[PriceTick], atr7: float, end: float
) -> Optional[float]:
    window = _within(points, end - 30.0, end)
    if len(window) < 3:
        return None
    path = sum(
        abs(current.price - previous.price)
        for previous, current in zip(window, window[1:])
    )
    net = abs(window[-1].price - window[0].price)
    floor = max(0.25 * max(float(atr7), _ATR_FLOOR), _ATR_FLOOR)
    return _clip(path / max(net, floor), 1.0, 50.0)


def _sign_flip_rate(
    points: Sequence[PriceTick], end: float
) -> Optional[float]:
    window = _within(points, end - 30.0, end)
    returns = _relative_returns(window)
    signs = [1 if value > 0 else -1 if value < 0 else 0 for value, _ in returns]
    signs = [value for value in signs if value]
    if len(signs) < 2:
        return None
    flips = sum(
        1 for previous, current in zip(signs, signs[1:]) if previous != current
    )
    return flips / (len(signs) - 1)


def _tick_burstiness(
    points: Sequence[PriceTick], end: float
) -> Optional[float]:
    last_30 = _within(points, end - 30.0, end)
    if len(last_30) < 2:
        return None
    span = max(last_30[-1].timestamp - last_30[0].timestamp, 1.0)
    baseline_rate = len(last_30) / span
    if baseline_rate <= 0:
        return None
    recent = _within(points, end - 5.0, end)
    recent_rate = len(recent) / 5.0
    return _clip(recent_rate / baseline_rate, 0.0, 50.0)


def _realized_vol_ratio(
    points: Sequence[PriceTick], end: float
) -> Optional[float]:
    short = _relative_returns(_within(points, end - 5.0, end))
    long = _relative_returns(_within(points, end - 30.0, end))
    if len(short) < 2 or len(long) < 3:
        return None
    short_vol = _std([value for value, _ in short])
    long_vol = _std([value for value, _ in long])
    if long_vol <= 0:
        return None
    return _clip(short_vol / long_vol, 0.0, 20.0)


def _std(values: Iterable[float]) -> float:
    items = list(values)
    if not items:
        return 0.0
    mean = sum(items) / len(items)
    return math.sqrt(sum((value - mean) ** 2 for value in items) / len(items))


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


__all__ = [
    "CORE_FILTER_FEATURES",
    "CORE_READINESS",
    "FILTER_FEATURES",
    "FILTER_FEATURE_SCHEMA_VERSION",
    "FilterFeatureBuilder",
    "FilterFeatureResult",
    "LOCATION_FILTER_FEATURES",
    "PROXY_FILTER_FEATURES",
    "PROXY_READINESS",
    "READINESS_STATES",
]
