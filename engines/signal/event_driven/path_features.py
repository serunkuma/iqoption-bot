"""Causal pre-trigger 5-tick path features shared by both event models.

Everything here is computed from ticks strictly before the trigger tick.  The
path is represented in two orientations:

* approach: positive movement toward the trigger level (event direction)
* favorable: positive movement in the candidate's profit direction (side)

For rotation the two orientations point opposite ways; for continuation they
point the same way.  Feature values are normalized by ATR(3), ATR(7) and the
3-candle range; raw prices/timestamps are kept only for the candidate ledger.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.data.candles import CandleSnapshot, PriceTick

PATH_MODEL_FEATURE_SCHEMA_VERSION = "7.0.0"

#: Continuous 5-tick path features.
PATH_FEATURES: Tuple[str, ...] = (
    "path_approach_1_atr3",
    "path_approach_2_atr3",
    "path_approach_3_atr3",
    "path_approach_3_atr7",
    "path_approach_3_range3",
    "path_favorable_1_atr3",
    "path_favorable_2_atr3",
    "path_favorable_3_atr3",
    "path_favorable_3_atr7",
    "path_favorable_3_range3",
    "path_velocity_3_atr3_s",
    "path_velocity_3_atr7_s",
    "path_acceleration_3_atr3",
    "path_acceleration_3_atr7",
    "path_jerk_3_atr3",
    "path_jerk_3_atr7",
    "path_favorable_velocity_3_atr3_s",
    "path_favorable_acceleration_3_atr3",
    "path_favorable_jerk_3_atr3",
    "path_spike_4_atr3",
    "path_spike_4_atr7",
    "path_efficiency_favorable",
    "path_efficiency_approach",
    "path_monotonic_favorable",
    "path_monotonic_approach",
    "path_reversal_count",
    "path_max_favorable_excursion_atr3",
    "path_max_adverse_excursion_atr3",
    "path_last_tick_impulse_atr3",
    "path_last_tick_share",
    "path_grade_sum_favorable",
    "path_grade_sum_approach",
    "path_accelerating_ticks",
    "path_decelerating_ticks",
    "path_ticks_used",
    "path_elapsed_seconds",
)

EVENT_IDS: Tuple[int, ...] = (1, 2, 3, 4, 5)
TRIGGER_LEVELS: Tuple[str, ...] = (
    "vah_3",
    "val_3",
    "poc_3",
    "high_3",
    "low_3",
    "high_7",
    "low_7",
)

IDENTITY_FEATURES: Tuple[str, ...] = (
    *(f"event_id_{event_id}" for event_id in EVENT_IDS),
    "reading_rotation",
    "reading_continuation",
    "side_call",
    "side_put",
    *(f"trigger_{name}" for name in TRIGGER_LEVELS),
)

#: Full shared model feature vector: path + zone_3 + identity.
MODEL_FEATURE_NAMES: Tuple[str, ...] = (
    PATH_FEATURES
    + ("zone_3",)
    + IDENTITY_FEATURES
)

_PATH_FEATURE_SET = frozenset(PATH_FEATURES)
_MODEL_FEATURE_SET = frozenset(MODEL_FEATURE_NAMES)
_GRADE_SCALE_ATR3 = 0.20
_ATR_FLOOR = 1e-12


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _tick_time(tick: Any) -> float:
    if isinstance(tick, Mapping):
        return _finite(tick.get("timestamp", tick.get("t", 0.0)))
    return _finite(getattr(tick, "timestamp", 0.0))


def _tick_price(tick: Any) -> float:
    if isinstance(tick, Mapping):
        return _finite(tick.get("price", 0.0))
    return _finite(getattr(tick, "price", 0.0))


def atr3_from_candles(candles: Sequence[CandleSnapshot]) -> Optional[float]:
    """Mean true range of the last three completed one-minute candles."""

    items = list(candles)
    if len(items) < 3:
        return None
    window = items[-3:]
    previous = items[-4].close if len(items) >= 4 else window[0].open
    ranges: List[float] = []
    for candle in window:
        true_range = max(
            float(candle.high) - float(candle.low),
            abs(float(candle.high) - float(previous)),
            abs(float(candle.low) - float(previous)),
        )
        ranges.append(true_range)
        previous = float(candle.close)
    value = sum(ranges) / len(ranges)
    return value if math.isfinite(value) and value > 0 else None


def pre_trigger_path(
    source: Any,
    event_timestamp: float,
    *,
    max_ticks: int = 5,
) -> Tuple[PriceTick, ...]:
    """Last ``max_ticks`` ticks strictly before the trigger timestamp."""

    points: List[PriceTick] = []
    for candle in getattr(source, "completed_candles", ()) or ():
        for tick in getattr(candle, "ticks", ()) or ():
            if _tick_time(tick) < event_timestamp:
                points.append(tick)
    for tick in getattr(source, "forming_ticks", ()) or ():
        if _tick_time(tick) < event_timestamp:
            points.append(tick)
    points.sort(key=lambda tick: (float(tick.timestamp), int(getattr(tick, "sequence", 0) or 0)))
    return tuple(points[-max_ticks:]) if points else ()


def path_context_from_source(
    source: Any,
    event_timestamp: float,
    *,
    levels: Optional[Mapping[str, float]] = None,
) -> Dict[str, Any]:
    """Extract the last five pre-trigger ticks and their ATR context."""

    levels = dict(levels or {})
    ticks = pre_trigger_path(source, event_timestamp, max_ticks=5)
    atr7 = _finite(levels.get("atr_7"), 0.0)
    if atr7 <= 0:
        try:
            from engines.data.shared_features import SharedCandleFeatureBuilder

            context = SharedCandleFeatureBuilder().build(
                tuple(getattr(source, "completed_candles", ()) or ())[-8:],
                float(getattr(source, "min_tick_size", 1e-12) or 1e-12),
            )
            atr7 = float(context.atr_7)
        except Exception:
            atr7 = 0.0
    atr3 = atr3_from_candles(tuple(getattr(source, "completed_candles", ()) or ())) or max(atr7, _ATR_FLOOR)
    high3 = _finite(levels.get("high_3"), 0.0)
    low3 = _finite(levels.get("low_3"), 0.0)
    range3 = max(high3 - low3, 0.0)
    if range3 <= 0:
        range3 = max(atr3, _ATR_FLOOR)
    return {
        "path_ticks": [
            {
                "timestamp": float(tick.timestamp),
                "price": float(tick.price),
                "sequence": int(getattr(tick, "sequence", 0) or 0),
            }
            for tick in ticks
        ],
        "path_context": {
            "atr3": float(q(atr3)),
            "atr7": float(q(atr7)),
            "range3": float(q(range3)),
        },
    }


def q(value: float) -> float:
    """Round persisted context values without changing feature sign."""

    return round(float(value), 10)


def _signed_path_values(
    prices: Sequence[float], sign: float
) -> List[float]:
    return [
        sign * (prices[i] - prices[i - 1])
        for i in range(1, len(prices))
    ]


def _weighted_grade(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    weights = [float(i + 1) for i in range(len(values))]
    grades = [_clip(value / _GRADE_SCALE_ATR3, -2.0, 2.0) for value in values[:5]]
    weights = weights[: len(grades)]
    total = sum(weights)
    return sum(weight * grade for weight, grade in zip(weights, grades)) / total if total else 0.0


def _path_stats(values: Sequence[float], elapsed_total: float, atr_floor: float) -> Dict[str, float]:
    """Stats for a signed, ATR-normalized path in one orientation."""

    if not values:
        return {
            "app1": 0.0, "app2": 0.0, "app3": 0.0,
            "velocity": 0.0, "accel": 0.0, "jerk": 0.0,
            "efficiency": 0.0, "monotonic": 0.0,
            "max_fav": 0.0, "max_adv": 0.0,
            "last_impulse": 0.0, "last_share": 0.0,
            "grade": 0.0, "accelerating": 0.0, "decelerating": 0.0,
        }
    # `values` are normalized ATR3 per-tick returns in orientation sign.
    app1 = sum(values[-1:])
    app2 = sum(values[-2:])
    app3 = sum(values[-3:])
    net = sum(values)
    absolute = sum(abs(value) for value in values)
    efficiency = abs(net) / absolute if absolute > 0 else 0.0
    monotonic = (
        sum(1 for value in values if value > 0) / len(values)
        if values else 0.0
    )
    cumulative = 0.0
    max_fav = 0.0
    max_adv = 0.0
    for value in values:
        cumulative += value
        max_fav = max(max_fav, cumulative)
        max_adv = min(max_adv, cumulative)
    # per-step velocities in normalized units per second
    velocities: List[float] = []
    # Reconstruct elapsed times from total span is not enough for jerk;
    # callers pass values only, so use the elapsed span split evenly.
    per_step_dt = (
        elapsed_total / max(len(values), 1)
        if elapsed_total > 0
        else 1.0
    )
    velocities = [value / per_step_dt for value in values]
    accel = 0.0
    jerk = 0.0
    if len(velocities) >= 2:
        accel = (velocities[-1] - velocities[-2]) / max(per_step_dt, 1e-9)
    if len(velocities) >= 3:
        accel_prev = (velocities[-2] - velocities[-3]) / max(per_step_dt, 1e-9)
        jerk = (accel - accel_prev) / max(per_step_dt, 1e-9)
    accelerating = 0.0
    decelerating = 0.0
    for i in range(1, len(velocities)):
        if velocities[i] > velocities[i - 1]:
            accelerating += 1.0
        elif velocities[i] < velocities[i - 1]:
            decelerating += 1.0
    last = values[-1]
    last_share = abs(last) / absolute if absolute > 0 else 0.0
    return {
        "app1": app1,
        "app2": app2,
        "app3": app3,
        "velocity": (app3 / elapsed_total) if elapsed_total > 0 else 0.0,
        "accel": accel,
        "jerk": jerk,
        "efficiency": efficiency,
        "monotonic": monotonic,
        "max_fav": max_fav,
        "max_adv": max_adv,
        "last_impulse": last,
        "last_share": last_share,
        "grade": _weighted_grade(values),
        "accelerating": accelerating,
        "decelerating": decelerating,
    }


def build_model_features(
    path_ticks: Sequence[Any],
    *,
    side: int,
    event_direction: int,
    event_id: int,
    reading: str,
    trigger_level: str,
    zone_3: float,
    atr3: float,
    atr7: float,
    range3: float,
) -> Dict[str, float]:
    """Compute the shared directional/filter feature vector for one candidate."""

    ticks = [
        tick for tick in (path_ticks or ())
        if _tick_price(tick) > 0 and _tick_time(tick) > 0
    ]
    ticks.sort(key=_tick_time)
    ticks = ticks[-5:]
    prices = [_tick_price(tick) for tick in ticks]
    times = [_tick_time(tick) for tick in ticks]
    side_code = 1 if int(side) > 0 else -1
    direction_code = 1 if int(event_direction) > 0 else -1
    atr3 = max(abs(_finite(atr3, 0.0)), _ATR_FLOOR)
    atr7 = max(abs(_finite(atr7, 0.0)), _ATR_FLOOR)
    range3 = max(abs(_finite(range3, 0.0)), _ATR_FLOOR)
    if len(prices) < 2:
        raw_deltas: List[float] = []
    else:
        raw_deltas = [
            prices[i] - prices[i - 1]
            for i in range(1, len(prices))
        ]
    elapsed = (times[-1] - times[0]) if len(times) >= 2 else 0.0
    if elapsed < 0:
        elapsed = 0.0
    favorable = [side_code * delta / atr3 for delta in raw_deltas]
    approach = [direction_code * delta / atr3 for delta in raw_deltas]
    fav_stats = _path_stats(favorable, elapsed, atr3)
    app_stats = _path_stats(approach, elapsed, atr3)
    # ATR7/range3 variants
    favorable_a7 = [side_code * delta / atr7 for delta in raw_deltas]
    approach_a7 = [direction_code * delta / atr7 for delta in raw_deltas]
    favorable_r3 = [side_code * delta / range3 for delta in raw_deltas]
    approach_r3 = [direction_code * delta / range3 for delta in raw_deltas]
    spike_atr3 = (
        (max(prices[-4:]) - min(prices[-4:])) / atr3
        if len(prices) >= 2 else 0.0
    )
    spike_atr7 = (
        (max(prices[-4:]) - min(prices[-4:])) / atr7
        if len(prices) >= 2 else 0.0
    )
    reversal_count = 0.0
    for i in range(2, len(raw_deltas)):
        if raw_deltas[i] * raw_deltas[i - 1] < 0:
            reversal_count += 1.0
    values: Dict[str, float] = {
        "path_approach_1_atr3": app_stats["app1"],
        "path_approach_2_atr3": app_stats["app2"],
        "path_approach_3_atr3": app_stats["app3"],
        "path_approach_3_atr7": sum(approach_a7[-3:]),
        "path_approach_3_range3": sum(approach_r3[-3:]),
        "path_favorable_1_atr3": fav_stats["app1"],
        "path_favorable_2_atr3": fav_stats["app2"],
        "path_favorable_3_atr3": fav_stats["app3"],
        "path_favorable_3_atr7": sum(favorable_a7[-3:]),
        "path_favorable_3_range3": sum(favorable_r3[-3:]),
        "path_velocity_3_atr3_s": app_stats["velocity"],
        "path_velocity_3_atr7_s": (
            sum(approach_a7[-3:]) / elapsed if elapsed > 0 else 0.0
        ),
        "path_acceleration_3_atr3": app_stats["accel"],
        "path_acceleration_3_atr7": app_stats["accel"] / atr7 * atr3,
        "path_jerk_3_atr3": app_stats["jerk"],
        "path_jerk_3_atr7": app_stats["jerk"] / atr7 * atr3,
        "path_favorable_velocity_3_atr3_s": fav_stats["velocity"],
        "path_favorable_acceleration_3_atr3": fav_stats["accel"],
        "path_favorable_jerk_3_atr3": fav_stats["jerk"],
        "path_spike_4_atr3": spike_atr3,
        "path_spike_4_atr7": spike_atr7,
        "path_efficiency_favorable": fav_stats["efficiency"],
        "path_efficiency_approach": app_stats["efficiency"],
        "path_monotonic_favorable": fav_stats["monotonic"],
        "path_monotonic_approach": app_stats["monotonic"],
        "path_reversal_count": reversal_count,
        "path_max_favorable_excursion_atr3": fav_stats["max_fav"],
        "path_max_adverse_excursion_atr3": fav_stats["max_adv"],
        "path_last_tick_impulse_atr3": fav_stats["last_impulse"],
        "path_last_tick_share": fav_stats["last_share"],
        "path_grade_sum_favorable": fav_stats["grade"],
        "path_grade_sum_approach": app_stats["grade"],
        "path_accelerating_ticks": fav_stats["accelerating"],
        "path_decelerating_ticks": fav_stats["decelerating"],
        "path_ticks_used": float(len(ticks)),
        "path_elapsed_seconds": elapsed,
    }
    # zone and identity one-hot values
    values["zone_3"] = _finite(zone_3, 0.0)
    for name in IDENTITY_FEATURES:
        values[name] = 0.0
    event_name = f"event_id_{int(event_id)}"
    if event_name in values:
        values[event_name] = 1.0
    if str(reading) == "continuation":
        values["reading_continuation"] = 1.0
    else:
        values["reading_rotation"] = 1.0
    if side_code > 0:
        values["side_call"] = 1.0
    else:
        values["side_put"] = 1.0
    trigger_name = f"trigger_{str(trigger_level)}"
    if trigger_name in values:
        values[trigger_name] = 1.0
    # Guarantee every declared model feature is finite.
    return {name: float(_finite(values.get(name, 0.0))) for name in MODEL_FEATURE_NAMES}


__all__ = [
    "EVENT_IDS",
    "IDENTITY_FEATURES",
    "MODEL_FEATURE_NAMES",
    "PATH_FEATURES",
    "PATH_MODEL_FEATURE_SCHEMA_VERSION",
    "TRIGGER_LEVELS",
    "atr3_from_candles",
    "build_model_features",
    "path_context_from_source",
    "pre_trigger_path",
]
