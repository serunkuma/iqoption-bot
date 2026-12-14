"""Streak detection for the cycle-driven signal model.

A streak is a run of consecutive same-direction one-minute candles where every
candle has a real body, closes beyond the previous close, and is not a doji.
The run is capped at seven candles. The streak is the condition; the cycle is
the phase; the C8 trigger is the event.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Mapping, Optional, Sequence

from engines.data.candles import CandleSnapshot
from engines.data.shared_features import slope


@dataclass(frozen=True)
class StreakConfig:
    min_length: int = 3
    max_length: int = 7
    body_threshold: float = 0.5
    require_close_beyond: bool = True

    def __post_init__(self) -> None:
        if self.min_length < 2:
            raise ValueError("streak min_length must be at least 2")
        if self.max_length < self.min_length:
            raise ValueError("streak max_length must be >= min_length")
        if not 0.0 <= float(self.body_threshold) <= 1.0:
            raise ValueError("streak body_threshold must be in [0, 1]")

    @classmethod
    def from_mapping(cls, config: Mapping[str, object]) -> "StreakConfig":
        known = set(cls.__dataclass_fields__)
        unknown = set(config) - known
        if unknown:
            raise ValueError(f"Unknown streak settings: {sorted(unknown)}")
        return cls(**dict(config))


@dataclass(frozen=True)
class Streak:
    length: int
    direction: int
    start_index: int
    body_mean: float
    body_last: float
    body_mean_atr: float
    body_last_atr: float
    body_slope: float
    wick_growth: float
    range_slope: float
    close_position: float
    streak_atr: float
    efficiency: float
    overlap_mean: float
    last_high: float
    last_low: float
    start_timestamp: float
    end_timestamp: float

    def __post_init__(self) -> None:
        if self.direction not in (-1, 1):
            raise ValueError("streak direction must be -1 or 1")
        if self.length == 0:
            raise ValueError("streak length must be non-zero")
        if not 0 <= self.start_index <= 6:
            raise ValueError("streak start_index must be in [0, 6]")
        if self.last_high < self.last_low:
            raise ValueError("streak last_high must not be below last_low")

    @property
    def is_up(self) -> bool:
        return self.direction > 0

    @property
    def run_position(self) -> float:
        return self.start_index / 7.0


def detect_streak(
    candles: Sequence[CandleSnapshot],
    atr: float,
    config: StreakConfig = StreakConfig(),
) -> Optional[Streak]:
    """Return the streak ending at the last completed candle."""

    if len(candles) < 2 or not math.isfinite(atr) or atr <= 0:
        return None

    collected: List[CandleSnapshot] = []
    direction = 0
    for index in range(len(candles) - 1, -1, -1):
        candle = candles[index]
        span = float(candle.high) - float(candle.low)
        if span <= 0:
            break
        body = abs(float(candle.close) - float(candle.open))
        body_ratio = body / span
        current = (
            1
            if candle.close > candle.open
            else -1 if candle.close < candle.open else 0
        )
        if current == 0 or body_ratio < config.body_threshold:
            break
        if direction == 0:
            direction = current
        elif current != direction:
            break
        if config.require_close_beyond and index > 0:
            previous = candles[index - 1]
            if current > 0 and candle.close <= previous.close:
                break
            if current < 0 and candle.close >= previous.close:
                break
        collected.append(candle)
        if len(collected) >= config.max_length:
            break

    if len(collected) < config.min_length:
        return None

    streak = list(reversed(collected))
    start_index = max(0, len(candles) - len(streak))
    return _build_streak(streak, direction, atr, start_index)


def _build_streak(
    streak: Sequence[CandleSnapshot],
    direction: int,
    atr: float,
    start_index: int,
) -> Streak:
    spans = [float(candle.high) - float(candle.low) for candle in streak]
    bodies = [
        abs(float(candle.close) - float(candle.open)) / span if span > 0 else 0.0
        for candle, span in zip(streak, spans)
    ]
    if direction > 0:
        wicks = [
            float(candle.high) - max(float(candle.open), float(candle.close))
            for candle in streak
        ]
    else:
        wicks = [
            min(float(candle.open), float(candle.close)) - float(candle.low)
            for candle in streak
        ]
    first = streak[0]
    last = streak[-1]
    net_move = float(last.close) - float(first.open)
    total_range = sum(spans)
    overlap = _mean_overlap(streak)
    last_span = float(last.high) - float(last.low)
    close_position = (
        (float(last.close) - float(last.low)) / last_span if last_span > 0 else 0.5
    )
    wick_growth = (
        (sum(wicks[-2:]) / min(2, len(wicks)) - sum(wicks[:2]) / min(2, len(wicks)))
        / atr
        if len(wicks) >= 2
        else 0.0
    )
    return Streak(
        length=len(streak) * direction,
        direction=direction,
        start_index=start_index,
        body_mean=sum(bodies) / len(bodies),
        body_last=bodies[-1],
        body_mean_atr=(
            sum(abs(float(candle.close) - float(candle.open)) for candle in streak)
            / len(streak)
            / atr
        ),
        body_last_atr=abs(float(last.close) - float(last.open)) / atr,
        body_slope=slope(bodies) if len(bodies) >= 2 else 0.0,
        wick_growth=wick_growth,
        range_slope=(slope(spans) / atr) if len(spans) >= 2 else 0.0,
        close_position=max(0.0, min(1.0, close_position)),
        streak_atr=net_move / atr,
        efficiency=abs(net_move) / total_range if total_range > 0 else 0.0,
        overlap_mean=overlap,
        last_high=float(last.high),
        last_low=float(last.low),
        start_timestamp=float(first.start_timestamp),
        end_timestamp=float(last.start_timestamp),
    )


def _mean_overlap(candles: Sequence[CandleSnapshot]) -> float:
    if len(candles) < 2:
        return 0.0
    values: List[float] = []
    for previous, current in zip(candles, candles[1:]):
        previous_span = float(previous.high) - float(previous.low)
        current_span = float(current.high) - float(current.low)
        denominator = min(previous_span, current_span)
        if denominator <= 0:
            continue
        intersection = max(
            0.0,
            min(float(previous.high), float(current.high))
            - max(float(previous.low), float(current.low)),
        )
        values.append(intersection / denominator)
    return sum(values) / len(values) if values else 0.0


__all__ = ["Streak", "StreakConfig", "detect_streak"]
