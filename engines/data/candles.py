"""Canonical candle, tick, and market-window contracts.

The data layer owns these types. Signal models consume them; they must not
define their own candle representations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Tuple

CANDLE_SECONDS = 60.0


class InsufficientFeatureData(ValueError):
    """Expected warm-up or sparse-profile condition that prevents output."""


def normalize_candle(candle: Any) -> Dict[str, Any]:
    """Normalize Candle dataclasses and dict-like inputs to a simple dict."""
    if isinstance(candle, dict):
        return candle
    return {
        "open": getattr(candle, "open", 0.0),
        "high": getattr(candle, "high", 0.0),
        "low": getattr(candle, "low", 0.0),
        "close": getattr(candle, "close", 0.0),
        "volume": getattr(candle, "volume_proxy", getattr(candle, "volume", 0)),
        "timestamp": getattr(
            candle, "timestamp", getattr(candle, "start_timestamp", 0.0)
        ),
    }


@dataclass(frozen=True)
class PriceTick:
    timestamp: float
    price: float
    sequence: int = 0


@dataclass(frozen=True)
class CandleSnapshot:
    start_timestamp: float
    open: float
    high: float
    low: float
    close: float
    tick_count: int
    ticks: Tuple[PriceTick, ...] = ()
    source: str = "live"

    def __post_init__(self) -> None:
        if not math.isfinite(self.start_timestamp):
            raise ValueError("Candle start timestamp must be finite")
        prices = (self.open, self.high, self.low, self.close)
        if any(not math.isfinite(price) or price <= 0 for price in prices):
            raise ValueError("Candle OHLC prices must be finite and positive")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("Candle high is inconsistent with OHLC")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("Candle low is inconsistent with OHLC")
        if self.tick_count < 0:
            raise ValueError("Candle tick count must not be negative")
        if self.source not in ("live", "broker_seed"):
            raise ValueError(f"Unknown candle source: {self.source}")
        if self.ticks and self.tick_count != len(self.ticks):
            raise ValueError("Candle tick count must match its tick distribution")
        if self.ticks and (
            min(tick.price for tick in self.ticks) < self.low
            or max(tick.price for tick in self.ticks) > self.high
        ):
            raise ValueError("Candle tick distribution is inconsistent with OHLC")
        if any(
            not math.isfinite(tick.timestamp)
            or not math.isfinite(tick.price)
            or tick.price <= 0
            for tick in self.ticks
        ):
            raise ValueError("Candle ticks must contain finite positive prices and timestamps")
        if any(
            self.ticks[index].timestamp > self.ticks[index + 1].timestamp
            for index in range(len(self.ticks) - 1)
        ):
            raise ValueError("Candle ticks must be ordered by timestamp")
        if any(
            tick.timestamp < self.start_timestamp
            or tick.timestamp >= self.start_timestamp + CANDLE_SECONDS
            for tick in self.ticks
        ):
            raise ValueError("Candle tick timestamp is outside its 1-minute candle")


@dataclass(frozen=True)
class CandleCoverage:
    """How many of the profile candles carry real tick distributions."""

    completed_candles: int = 0
    covered_candles: int = 0
    required_candles: int = 7

    @property
    def profile_ready(self) -> bool:
        return (
            self.completed_candles >= self.required_candles + 1
            and self.covered_candles >= self.required_candles
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "completed_candles": self.completed_candles,
            "covered_candles": self.covered_candles,
            "required_candles": self.required_candles,
            "profile_ready": self.profile_ready,
        }


@dataclass(frozen=True)
class MarketWindow:
    """C0-C7 completed candles plus the forming C8 ticks observed at event time."""

    completed_candles: Tuple[CandleSnapshot, ...]
    forming_open_timestamp: float
    forming_open_price: float
    event_timestamp: float
    forming_ticks: Tuple[PriceTick, ...]
    min_tick_size: float

    def __post_init__(self) -> None:
        if len(self.completed_candles) < 8:
            raise ValueError("Feature extraction requires 8 completed candles for ATR_7")
        if any(
            not math.isclose(
                self.completed_candles[index + 1].start_timestamp
                - self.completed_candles[index].start_timestamp,
                CANDLE_SECONDS,
                abs_tol=1e-6,
            )
            for index in range(len(self.completed_candles) - 1)
        ):
            raise ValueError("Completed candles must be continuous 1-minute intervals")
        if not math.isfinite(self.forming_open_timestamp) or not math.isfinite(self.event_timestamp):
            raise ValueError("Forming and event timestamps must be finite")
        if self.event_timestamp < self.forming_open_timestamp:
            raise ValueError("Event timestamp precedes forming candle open")
        if self.event_timestamp >= self.forming_open_timestamp + CANDLE_SECONDS:
            raise ValueError("Event timestamp is outside the active 1-minute candle")
        if not math.isfinite(self.forming_open_price) or self.forming_open_price <= 0:
            raise ValueError("Forming candle open price must be finite and positive")
        if not math.isfinite(self.min_tick_size) or self.min_tick_size <= 0:
            raise ValueError("Minimum tick size must be finite and positive")
        if not self.forming_ticks:
            raise ValueError("At least one forming-candle tick is required")
        if any(
            self.forming_ticks[index].timestamp > self.forming_ticks[index + 1].timestamp
            for index in range(len(self.forming_ticks) - 1)
        ):
            raise ValueError("Forming ticks must be ordered by timestamp")
        if any(
            tick.timestamp < self.forming_open_timestamp
            or tick.timestamp > self.event_timestamp
            or tick.timestamp >= self.forming_open_timestamp + CANDLE_SECONDS
            or not math.isfinite(tick.price)
            or tick.price <= 0
            for tick in self.forming_ticks
        ):
            raise ValueError("Forming ticks must be valid and no later than the event")

    @property
    def macro_candles(self) -> Tuple[CandleSnapshot, ...]:
        return self.completed_candles[-7:]

    @property
    def swing_candles(self) -> Tuple[CandleSnapshot, ...]:
        return self.completed_candles[-3:]

    @property
    def current_price(self) -> float:
        return self.forming_ticks[-1].price

    def coverage(self) -> CandleCoverage:
        macro = self.macro_candles
        return CandleCoverage(
            completed_candles=len(self.completed_candles),
            covered_candles=sum(1 for candle in macro if candle.tick_count > 0 and candle.ticks),
        )


# Compatibility alias for the previous event-feature input name.
FeatureInput = MarketWindow
