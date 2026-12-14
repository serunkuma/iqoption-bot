"""Bars-only dataset for the cycle engine.

No intra-minute ticks are required. The decision is taken at the close of the
eighth completed candle, the entry is the next candle's open, and the label is
that candle's close (``entry + 60``). Decisions are one minute apart, so label
windows never overlap.

The rule gate is applied with the same ``decide`` function the runtime uses, so
a report cannot drift from the live lane.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    MarketWindow,
    PriceTick,
)
from engines.data.shared_features import SharedCandleFeatureBuilder

from .bar_trigger import measure_bar_trigger
from .calibration import CycleDrivenCalibration
from .cycle import CycleConfig, measure_cycle
from .dataset import CycleSample
from .decision import decide
from .features import CycleFeatureBuilder
from .streak import StreakConfig, detect_streak


@dataclass(frozen=True)
class BarDataset:
    samples: Tuple[CycleSample, ...]
    candidates: int
    minutes: int


def build_bar_samples(
    candles: Sequence[CandleSnapshot],
    *,
    session: str,
    calibration: CycleDrivenCalibration,
    tick_size: float,
    expiry_seconds: int = 60,
    payout: Optional[float] = None,
    streak_config: Optional[StreakConfig] = None,
    cycle_config: Optional[CycleConfig] = None,
    context_builder: Optional[SharedCandleFeatureBuilder] = None,
    feature_builder: Optional[CycleFeatureBuilder] = None,
) -> BarDataset:
    """Build admitted bar-close samples from contiguous one-minute candles."""

    if expiry_seconds != 60:
        raise ValueError("bar mode supports the 60-second expiry only")
    streak_config = streak_config or calibration.streak
    cycle_config = cycle_config or calibration.cycle
    context_builder = context_builder or SharedCandleFeatureBuilder()
    feature_builder = feature_builder or CycleFeatureBuilder()

    samples: List[CycleSample] = []
    candidates = 0
    for index in range(8, len(candles) - 1):
        completed = tuple(candles[index - 8 : index])
        entry_candle = candles[index]
        settlement_candle = candles[index + 1]
        if entry_candle.start_timestamp - completed[-1].start_timestamp != CANDLE_SECONDS:
            continue
        if (
            settlement_candle.start_timestamp - entry_candle.start_timestamp
            != CANDLE_SECONDS
        ):
            continue
        try:
            context = context_builder.build(completed, tick_size)
        except ValueError:
            continue
        atr = float(context.atr_7)
        streak = detect_streak(completed, atr, streak_config)
        if streak is None:
            continue
        cycle = measure_cycle(completed, atr, cycle_config)
        if cycle is None:
            continue
        candidates += 1
        open_timestamp = float(entry_candle.start_timestamp)
        open_price = float(entry_candle.open)
        trigger = measure_bar_trigger(
            streak,
            cycle,
            open_timestamp=open_timestamp,
            open_price=open_price,
        )
        window = MarketWindow(
            completed_candles=completed,
            forming_open_timestamp=open_timestamp,
            forming_open_price=open_price,
            event_timestamp=open_timestamp,
            forming_ticks=(PriceTick(timestamp=open_timestamp, price=open_price),),
            min_tick_size=float(tick_size),
        )
        features = feature_builder.build(window, context, streak, cycle, trigger)
        decision = decide(
            streak,
            cycle,
            trigger,
            features,
            calibration,
            payout=(
                float(payout)
                if payout is not None
                else float(calibration.payout_floor)
            ),
        )
        if decision is None:
            continue
        settlement = float(settlement_candle.close)
        ret = settlement / open_price - 1.0
        samples.append(
            CycleSample(
                session=session,
                timestamp=open_timestamp,
                decision_time=open_timestamp,
                entry_time=open_timestamp,
                entry_price=open_price,
                streak_length=int(streak.length),
                streak_direction=int(streak.direction),
                cycle_position=float(cycle.position),
                cycle_shape=cycle.shape,
                trigger_kind="bar",
                trigger_state=trigger.state,
                direction=int(decision.direction),
                features=dict(features.features),
                ret=ret,
                up=ret > 0,
            )
        )
    return BarDataset(samples=tuple(samples), candidates=candidates, minutes=candidates)


def _bar_trigger(
    streak,
    cycle,
    *,
    open_timestamp: float,
    open_price: float,
):
    from .bar_trigger import measure_bar_trigger

    return measure_bar_trigger(
        streak,
        cycle,
        open_timestamp=open_timestamp,
        open_price=open_price,
    )


__all__ = ["BarDataset", "build_bar_samples"]
