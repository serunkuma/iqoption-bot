"""Offline dataset builder for the cycle-driven model.

All seven triggers are measured on the C8. Each trigger has its own entry tick;
the settlement is 60 seconds after that entry. This mirrors the measured-entry
contract and avoids the fixed-offset look-ahead.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence

from engines.data.candles import CandleSnapshot, MarketWindow
from engines.data.shared_features import SharedCandleFeatureBuilder

from .c8_trigger import TriggerConfig, measure_all_triggers
from .cycle import CycleConfig, measure_cycle
from .features import CycleFeatureBuilder
from .streak import StreakConfig, detect_streak


@dataclass(frozen=True)
class CycleSample:
    session: str
    timestamp: float
    decision_time: float
    entry_time: float
    entry_price: float
    streak_length: int
    streak_direction: int
    cycle_position: float
    cycle_shape: str
    trigger_kind: str
    trigger_state: str
    direction: int
    features: Dict[str, float]
    ret: float
    up: bool

    @property
    def win(self) -> bool:
        if self.ret == 0.0:
            return False
        return (self.ret > 0) == (self.direction > 0)


def build_samples(
    candles: Sequence[CandleSnapshot],
    *,
    session: str,
    tick_size: float,
    streak_config: StreakConfig = StreakConfig(),
    cycle_config: CycleConfig = CycleConfig(),
    trigger_config: TriggerConfig = TriggerConfig(),
    expiry_seconds: int = 60,
    context_builder: Optional[SharedCandleFeatureBuilder] = None,
    feature_builder: Optional[CycleFeatureBuilder] = None,
) -> List[CycleSample]:
    if len(candles) < 12:
        return []
    context_builder = context_builder or SharedCandleFeatureBuilder()
    feature_builder = feature_builder or CycleFeatureBuilder()
    samples: List[CycleSample] = []

    for index in range(8, len(candles) - 2):
        completed = tuple(candles[index - 8 : index])
        next_candle = candles[index]
        if next_candle.start_timestamp - completed[-1].start_timestamp != 60.0:
            continue
        try:
            context = context_builder.build(completed, tick_size)
        except ValueError:
            continue
        streak = detect_streak(completed, context.atr_7, streak_config)
        if streak is None:
            continue
        cycle = measure_cycle(completed, context.atr_7, cycle_config)
        if cycle is None:
            continue

        measurements = measure_all_triggers(
            streak,
            open_timestamp=float(next_candle.start_timestamp),
            open_price=float(next_candle.open),
            ticks=next_candle.ticks,
            event_timestamp=float(next_candle.start_timestamp) + 60.0,
            atr=context.atr_7,
            config=trigger_config,
        )
        for kind, measurement in measurements.items():
            entry_time = float(measurement.entry_time)
            entry_price = float(measurement.entry_price)
            if entry_price <= 0:
                continue
            forming_ticks = tuple(
                tick
                for tick in next_candle.ticks
                if float(next_candle.start_timestamp)
                <= float(tick.timestamp)
                <= entry_time
            )
            if not forming_ticks:
                continue
            try:
                window = MarketWindow(
                    completed_candles=completed,
                    forming_open_timestamp=float(next_candle.start_timestamp),
                    forming_open_price=float(next_candle.open),
                    event_timestamp=entry_time,
                    forming_ticks=forming_ticks,
                    min_tick_size=float(tick_size),
                )
            except ValueError:
                continue
            settlement = _settlement_price(
                candles, index, entry_time + float(expiry_seconds)
            )
            if settlement is None:
                continue
            ret = settlement / entry_price - 1.0
            features = feature_builder.build(
                window, context, streak, cycle, measurement
            )
            samples.append(
                CycleSample(
                    session=session,
                    timestamp=entry_time,
                    decision_time=float(next_candle.start_timestamp),
                    entry_time=entry_time,
                    entry_price=entry_price,
                    streak_length=int(streak.length),
                    streak_direction=int(streak.direction),
                    cycle_position=float(cycle.position),
                    cycle_shape=cycle.shape,
                    trigger_kind=kind,
                    trigger_state=measurement.state,
                    direction=int(measurement.direction),
                    features=dict(features.features),
                    ret=ret,
                    up=ret > 0,
                )
            )
    return samples


def _settlement_price(
    candles: Sequence[CandleSnapshot],
    index: int,
    target: float,
) -> Optional[float]:
    for candle in candles[index : index + 3]:
        for tick in candle.ticks:
            if float(tick.timestamp) >= float(target):
                return float(tick.price)
    return None


__all__ = ["CycleSample", "build_samples"]
