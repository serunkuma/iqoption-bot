"""Seven-candle cycle features.

The cycle is the shape of the last seven completed candles: how far price
travelled, how efficiently, how much the candles overlap, how often direction
changed, and where the cycle sits in its range.

The streak is the condition. The cycle is the phase.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Mapping, Optional, Sequence

from engines.data.candles import CandleSnapshot

SHAPE_CODES = {
    "monotonic_up": 2.0,
    "monotonic_down": -2.0,
    "v": 1.0,
    "inverted_v": -1.0,
    "range": 0.0,
}


@dataclass(frozen=True)
class CycleConfig:
    window: int = 7

    def __post_init__(self) -> None:
        if self.window != 7:
            raise ValueError("cycle window is fixed at seven candles")

    @classmethod
    def from_mapping(cls, config: Mapping[str, object]) -> "CycleConfig":
        known = set(cls.__dataclass_fields__)
        unknown = set(config) - known
        if unknown:
            raise ValueError(f"Unknown cycle settings: {sorted(unknown)}")
        return cls(**dict(config))


@dataclass(frozen=True)
class SevenCandleCycle:
    position: float
    amplitude_atr: float
    net_atr: float
    efficiency: float
    overlap: float
    rotations: int
    shape: str
    pullback_atr: float
    recent_position: float
    recent_efficiency: float
    prior_efficiency: float
    recent_vs_prior_efficiency: float
    high: float
    low: float
    open: float
    close: float
    start_timestamp: float
    end_timestamp: float

    def __post_init__(self) -> None:
        if self.shape not in SHAPE_CODES:
            raise ValueError(f"Unknown cycle shape: {self.shape}")
        if self.high < self.low:
            raise ValueError("cycle high must not be below cycle low")

    @property
    def shape_code(self) -> float:
        return SHAPE_CODES[self.shape]

    @property
    def is_up(self) -> bool:
        return self.close > self.open


def measure_cycle(
    candles: Sequence[CandleSnapshot],
    atr: float,
    config: CycleConfig = CycleConfig(),
) -> Optional[SevenCandleCycle]:
    """Measure the seven-candle cycle ending at the last completed candle."""

    if len(candles) < config.window or not math.isfinite(atr) or atr <= 0:
        return None
    window = list(candles[-config.window :])
    high = max(float(candle.high) for candle in window)
    low = min(float(candle.low) for candle in window)
    open_price = float(window[0].open)
    close = float(window[-1].close)
    span = high - low
    if span <= 0:
        return None

    path = sum(float(candle.high) - float(candle.low) for candle in window)
    directions = [
        1 if candle.close > candle.open else -1 if candle.close < candle.open else 0
        for candle in window
    ]
    rotations = sum(
        1
        for previous, current in zip(directions, directions[1:])
        if previous and current and previous != current
    )
    recent = window[-3:]
    prior = window[:4]
    recent_high = max(float(candle.high) for candle in recent)
    recent_low = min(float(candle.low) for candle in recent)
    recent_span = recent_high - recent_low
    recent_position = (
        (close - recent_low) / recent_span if recent_span > 0 else 0.5
    )
    recent_efficiency = _efficiency(recent)
    prior_efficiency = _efficiency(prior)
    return SevenCandleCycle(
        position=min(1.0, max(0.0, (close - low) / span)),
        amplitude_atr=span / atr,
        net_atr=(close - open_price) / atr,
        efficiency=abs(close - open_price) / path if path > 0 else 0.0,
        overlap=_mean_overlap(window),
        rotations=rotations,
        shape=_shape(window, directions),
        pullback_atr=_pullback(window, atr),
        recent_position=min(1.0, max(0.0, recent_position)),
        recent_efficiency=recent_efficiency,
        prior_efficiency=prior_efficiency,
        recent_vs_prior_efficiency=recent_efficiency - prior_efficiency,
        high=high,
        low=low,
        open=open_price,
        close=close,
        start_timestamp=float(window[0].start_timestamp),
        end_timestamp=float(window[-1].start_timestamp),
    )


def _shape(
    window: Sequence[CandleSnapshot],
    directions: Sequence[int],
) -> str:
    ups = sum(1 for direction in directions if direction > 0)
    downs = sum(1 for direction in directions if direction < 0)
    if downs == 0 and ups > 0:
        return "monotonic_up"
    if ups == 0 and downs > 0:
        return "monotonic_down"
    midpoint = len(window) // 2
    first_net = float(window[midpoint - 1].close) - float(window[0].open)
    second_net = float(window[-1].close) - float(window[midpoint].open)
    if first_net < 0 and second_net > 0:
        return "v"
    if first_net > 0 and second_net < 0:
        return "inverted_v"
    return "range"


def _pullback(window: Sequence[CandleSnapshot], atr: float) -> float:
    net_up = float(window[-1].close) > float(window[0].open)
    extreme = float(window[0].low) if net_up else float(window[0].high)
    max_pull = 0.0
    for candle in window:
        if net_up:
            extreme = max(extreme, float(candle.high))
            max_pull = max(max_pull, extreme - float(candle.low))
        else:
            extreme = min(extreme, float(candle.low))
            max_pull = max(max_pull, float(candle.high) - extreme)
    return max_pull / atr


def _efficiency(candles: Sequence[CandleSnapshot]) -> float:
    if len(candles) < 2:
        return 0.0
    net = abs(float(candles[-1].close) - float(candles[0].open))
    path = sum(float(candle.high) - float(candle.low) for candle in candles)
    return net / path if path > 0 else 0.0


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


__all__ = [
    "CycleConfig",
    "SHAPE_CODES",
    "SevenCandleCycle",
    "measure_cycle",
]
