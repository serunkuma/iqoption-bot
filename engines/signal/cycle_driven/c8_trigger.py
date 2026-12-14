"""Measured C8 triggers for the cycle-driven model.

Seven triggers are evaluated on the forming C8:

- T1 extreme test: the C8 trades beyond the streak extreme.
- T2 failed break: the C8 probes and returns inside.
- T3 body expansion: the C8 body exceeds a multiple of the streak body.
- T4 velocity burst: the C8 normalized velocity exceeds a threshold.
- T5 acceleration flip: the C8 acceleration turns against the streak.
- T6 time to level: the C8 reaches a level distance from the open.
- T7 failed break with velocity: T2 plus a fast return.

Each trigger fires at the first tick where its measurement qualifies. The entry
is that tick; the settlement is 60 seconds later. This is a measured entry, not
a fixed time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence

from engines.data.candles import PriceTick

from .streak import Streak

TRIGGER_KINDS = ("t1", "t2", "t3", "t4", "t5", "t6", "t7")


@dataclass(frozen=True)
class TriggerConfig:
    offset_seconds: float = 15.0
    hold_seconds: float = 5.0
    probe_epsilon_atr: float = 0.05
    body_multiple: float = 1.0
    velocity_min: float = 0.5
    acceleration_min: float = 0.25
    level_atr: float = 0.5
    fast_seconds: float = 15.0
    reject_velocity_min: float = 0.5
    min_ticks: int = 3
    min_elapsed_seconds: float = 5.0

    def __post_init__(self) -> None:
        if self.offset_seconds <= 0:
            raise ValueError("trigger offset_seconds must be positive")
        if self.hold_seconds < 0:
            raise ValueError("trigger hold_seconds must be non-negative")
        if self.probe_epsilon_atr < 0:
            raise ValueError("trigger probe_epsilon_atr must be non-negative")
        if self.body_multiple <= 0:
            raise ValueError("trigger body_multiple must be positive")
        if self.velocity_min < 0:
            raise ValueError("trigger velocity_min must be non-negative")
        if self.acceleration_min < 0:
            raise ValueError("trigger acceleration_min must be non-negative")
        if self.level_atr <= 0:
            raise ValueError("trigger level_atr must be positive")
        if self.fast_seconds <= 0:
            raise ValueError("trigger fast_seconds must be positive")
        if self.reject_velocity_min < 0:
            raise ValueError("trigger reject_velocity_min must be non-negative")
        if self.min_ticks < 2:
            raise ValueError("trigger min_ticks must be at least 2")
        if self.min_elapsed_seconds < 0:
            raise ValueError("trigger min_elapsed_seconds must be non-negative")

    @classmethod
    def from_mapping(cls, config: Mapping[str, object]) -> "TriggerConfig":
        known = set(cls.__dataclass_fields__)
        unknown = set(config) - known
        if unknown:
            raise ValueError(f"Unknown trigger settings: {sorted(unknown)}")
        return cls(**dict(config))


@dataclass(frozen=True)
class C8Trigger:
    evaluated: bool = False
    state: str = "none"
    t1_probe: bool = False
    t2_failed: bool = False
    probe_distance_atr: float = 0.0
    hold_seconds: float = 0.0
    c8_return: float = 0.0
    c8_range_atr: float = 0.0
    entry_price: float = 0.0

    def __post_init__(self) -> None:
        if self.state not in ("accept", "reject", "none"):
            raise ValueError(f"Unknown trigger state: {self.state}")
        if not math.isfinite(self.probe_distance_atr) or self.probe_distance_atr < 0:
            raise ValueError("trigger probe_distance_atr must be finite and non-negative")
        if not math.isfinite(self.hold_seconds) or self.hold_seconds < 0:
            raise ValueError("trigger hold_seconds must be finite and non-negative")


@dataclass(frozen=True)
class TriggerMeasurement:
    evaluated: bool = False
    trigger_kind: str = "none"
    state: str = "none"
    direction: int = 0
    entry_time: float = 0.0
    entry_price: float = 0.0
    body_atr: float = 0.0
    velocity_atr: float = 0.0
    acceleration_atr: float = 0.0
    elapsed_seconds: float = 0.0
    probe_distance_atr: float = 0.0
    t1_probe: bool = False
    t2_failed: bool = False
    t3_body: bool = False
    t4_velocity: bool = False
    t5_accel: bool = False
    t6_time: bool = False
    t7_failed_velocity: bool = False

    def __post_init__(self) -> None:
        if (
            self.trigger_kind not in TRIGGER_KINDS
            and self.trigger_kind not in ("none", "bar")
        ):
            raise ValueError(f"Unknown trigger kind: {self.trigger_kind}")
        if self.state not in ("accept", "reject", "none"):
            raise ValueError(f"Unknown trigger state: {self.state}")
        if self.direction not in (-1, 0, 1):
            raise ValueError("trigger direction must be -1, 0 or 1")


def evaluate_trigger(
    streak: Streak,
    *,
    open_timestamp: float,
    open_price: float,
    ticks: Sequence[PriceTick],
    event_timestamp: float,
    atr: float,
    config: TriggerConfig = TriggerConfig(),
) -> C8Trigger:
    """Legacy T1/T2 evaluation at a fixed offset."""

    if atr <= 0 or open_price <= 0:
        return C8Trigger(evaluated=False, state="none")
    elapsed = float(event_timestamp) - float(open_timestamp)
    if elapsed < config.offset_seconds:
        return C8Trigger(evaluated=False, state="none")
    cutoff = float(open_timestamp) + config.offset_seconds
    window = [
        (float(tick.timestamp), float(tick.price))
        for tick in ticks
        if float(open_timestamp) <= float(tick.timestamp) <= cutoff
    ]
    if not window:
        return C8Trigger(evaluated=False, state="none")

    prices = [price for _, price in window]
    c8_high = max(prices)
    c8_low = min(prices)
    c8_close = prices[-1]
    epsilon = config.probe_epsilon_atr * atr
    if streak.direction > 0:
        extreme = streak.last_high
        probe = c8_high > extreme + epsilon
        failed = probe and c8_close <= extreme
        probe_distance = max(0.0, c8_high - extreme) / atr
    else:
        extreme = streak.last_low
        probe = c8_low < extreme - epsilon
        failed = probe and c8_close >= extreme
        probe_distance = max(0.0, extreme - c8_low) / atr

    if not probe:
        state = "none"
    elif failed:
        state = "reject"
    else:
        state = "accept"
    return C8Trigger(
        evaluated=True,
        state=state,
        t1_probe=bool(probe),
        t2_failed=bool(failed),
        probe_distance_atr=probe_distance,
        hold_seconds=0.0,
        c8_return=(c8_close - open_price) / open_price,
        c8_range_atr=(c8_high - c8_low) / atr,
        entry_price=c8_close,
    )


def measure_all_triggers(
    streak: Streak,
    *,
    open_timestamp: float,
    open_price: float,
    ticks: Sequence[PriceTick],
    event_timestamp: float,
    atr: float,
    config: TriggerConfig = TriggerConfig(),
) -> Dict[str, TriggerMeasurement]:
    """Measure all seven triggers; each fires at its own first qualifying tick."""

    if atr <= 0 or open_price <= 0:
        return {}
    window = [
        (float(tick.timestamp), float(tick.price))
        for tick in ticks
        if float(open_timestamp) <= float(tick.timestamp) <= float(event_timestamp)
    ]
    if len(window) < config.min_ticks:
        return {}

    results: Dict[str, TriggerMeasurement] = {}
    for kind in TRIGGER_KINDS:
        measurement = _scan_trigger(
            kind,
            streak,
            window,
            open_timestamp,
            open_price,
            atr,
            config,
        )
        if measurement is not None:
            results[kind] = measurement
    return results


def pick_trigger(
    measurements: Mapping[str, TriggerMeasurement],
) -> Optional[TriggerMeasurement]:
    """Pick the earliest trigger; ties prefer T2, T5, T7, T3, T4, T1, T6."""

    if not measurements:
        return None
    priority = {"t2": 0, "t5": 1, "t7": 2, "t3": 3, "t4": 4, "t1": 5, "t6": 6}
    return min(
        measurements.values(),
        key=lambda item: (item.entry_time, priority.get(item.trigger_kind, 99)),
    )


def _scan_trigger(
    kind: str,
    streak: Streak,
    window: Sequence[tuple[float, float]],
    open_timestamp: float,
    open_price: float,
    atr: float,
    config: TriggerConfig,
) -> Optional[TriggerMeasurement]:
    for index, (timestamp, price) in enumerate(window):
        elapsed = timestamp - open_timestamp
        if elapsed < config.min_elapsed_seconds:
            continue
        metrics = _tick_metrics(
            streak,
            window,
            index,
            open_timestamp,
            open_price,
            atr,
            config,
        )
        if not metrics["fired"][kind]:
            continue
        state = _state_for(kind, metrics, streak)
        if state is None:
            continue
        direction = streak.direction if state == "accept" else -streak.direction
        return TriggerMeasurement(
            evaluated=True,
            trigger_kind=kind,
            state=state,
            direction=direction,
            entry_time=timestamp,
            entry_price=price,
            body_atr=metrics["body_atr"],
            velocity_atr=metrics["velocity_atr"],
            acceleration_atr=metrics["acceleration_atr"],
            elapsed_seconds=elapsed,
            probe_distance_atr=metrics["probe_distance_atr"],
            t1_probe=metrics["fired"]["t1"],
            t2_failed=metrics["fired"]["t2"],
            t3_body=metrics["fired"]["t3"],
            t4_velocity=metrics["fired"]["t4"],
            t5_accel=metrics["fired"]["t5"],
            t6_time=metrics["fired"]["t6"],
            t7_failed_velocity=metrics["fired"]["t7"],
        )
    return None


def _tick_metrics(
    streak: Streak,
    window: Sequence[tuple[float, float]],
    index: int,
    open_timestamp: float,
    open_price: float,
    atr: float,
    config: TriggerConfig,
) -> Dict[str, object]:
    timestamp, price = window[index]
    elapsed = timestamp - open_timestamp
    move = price - open_price
    body_atr = abs(move) / atr
    velocity = move / (max(elapsed / 60.0, 1e-9) * atr)

    mid_timestamp = (open_timestamp + timestamp) / 2.0
    mid_price = open_price
    for tick_timestamp, tick_price in window[: index + 1]:
        if tick_timestamp <= mid_timestamp:
            mid_price = tick_price
        else:
            break
    first_velocity = (mid_price - open_price) / (
        max((mid_timestamp - open_timestamp) / 60.0, 1e-9) * atr
    )
    second_velocity = (price - mid_price) / (
        max((timestamp - mid_timestamp) / 60.0, 1e-9) * atr
    )
    acceleration = (second_velocity - first_velocity) / max(
        (timestamp - mid_timestamp) / 60.0, 1e-9
    )

    high = max(value for _, value in window[: index + 1])
    low = min(value for _, value in window[: index + 1])
    epsilon = config.probe_epsilon_atr * atr
    if streak.direction > 0:
        probe = high > streak.last_high + epsilon
        failed = probe and price <= streak.last_high
        probe_distance = max(0.0, high - streak.last_high) / atr
    else:
        probe = low < streak.last_low - epsilon
        failed = probe and price >= streak.last_low
        probe_distance = max(0.0, streak.last_low - low) / atr

    move_direction = 1 if move > 0 else -1 if move < 0 else 0
    fired = {
        "t1": bool(probe),
        "t2": bool(probe and failed),
        "t3": bool(body_atr >= config.body_multiple * streak.body_mean_atr),
        "t4": bool(abs(velocity) >= config.velocity_min),
        "t5": bool(
            (streak.direction > 0 and acceleration <= -config.acceleration_min)
            or (streak.direction < 0 and acceleration >= config.acceleration_min)
        ),
        "t6": bool(body_atr >= config.level_atr),
        "t7": bool(
            probe
            and failed
            and abs(velocity) >= config.reject_velocity_min
            and velocity * streak.direction < 0
        ),
    }
    return {
        "fired": fired,
        "move_direction": move_direction,
        "body_atr": body_atr,
        "velocity_atr": velocity,
        "acceleration_atr": acceleration,
        "probe_distance_atr": probe_distance,
        "elapsed": elapsed,
    }


def _state_for(kind: str, metrics: Mapping[str, object], streak: Streak) -> Optional[str]:
    if kind == "t1":
        return "accept"
    if kind in ("t2", "t5", "t7"):
        return "reject"
    move_direction = int(metrics["move_direction"])
    if move_direction == 0:
        return None
    return "accept" if move_direction == streak.direction else "reject"


__all__ = [
    "C8Trigger",
    "TRIGGER_KINDS",
    "TriggerConfig",
    "TriggerMeasurement",
    "evaluate_trigger",
    "measure_all_triggers",
    "pick_trigger",
]
