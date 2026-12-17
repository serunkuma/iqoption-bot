"""Bounded canonical candle history built from ticks.

The history owns C0-C7 and the forming candle. It reports the candle that just
closed so the engine can update structure, publish, and project state exactly
once per minute.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Deque, Dict, Optional, Sequence

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    MarketWindow,
    PriceTick,
)
from engines.data.hour_auction import HOUR_WINDOW_MINUTES


@dataclass(frozen=True)
class HistoryUpdate:
    window: Optional[MarketWindow]
    closed_candle: Optional[CandleSnapshot] = None


class CandleHistory:
    """Build C0-C7 and the current forming candle from the tick stream."""

    def __init__(self, asset: str, min_tick_size: float) -> None:
        if not asset:
            raise ValueError("Candle history asset is required")
        if not math.isfinite(min_tick_size) or min_tick_size <= 0:
            raise ValueError("Minimum tick size must be finite and positive")
        self.asset = asset
        self.min_tick_size = min_tick_size
        self._completed: Deque[CandleSnapshot] = deque(
            maxlen=HOUR_WINDOW_MINUTES
        )
        self._forming_start: Optional[float] = None
        self._forming_ticks: list[PriceTick] = []
        self._last_timestamp: Optional[float] = None
        self._seed_end_timestamp: Optional[float] = None
        self._gap_detected = False
        self._gap_active = False
        self._missing_minutes = 0
        self._last_gap_at: Optional[float] = None
        self._seeded = False

    @property
    def last_seed_end_timestamp(self) -> Optional[float]:
        return self._seed_end_timestamp

    @property
    def gap_detected(self) -> bool:
        return self._gap_detected

    @property
    def gap_active(self) -> bool:
        return self._gap_active

    @property
    def missing_minutes(self) -> int:
        return self._missing_minutes

    @property
    def last_gap_at(self) -> Optional[float]:
        return self._last_gap_at

    @property
    def seeded(self) -> bool:
        return self._seeded

    @property
    def completed(self) -> Sequence[CandleSnapshot]:
        return tuple(self._completed)

    @property
    def hour_candles(self) -> Sequence[CandleSnapshot]:
        """Trailing hour of completed candles for the auction gauge."""
        return tuple(self._completed)

    @property
    def forming_ticks(self) -> Sequence[PriceTick]:
        return tuple(self._forming_ticks)

    def progress(self) -> Dict[str, Any]:
        """Human-readable warm-up counters for the operator status."""

        completed = list(self._completed)
        macro = completed[-7:]
        covered = sum(
            1 for candle in macro if candle.tick_count > 0 and candle.ticks
        )
        return {
            "completed_candles": len(completed),
            "required_candles": 8,
            "covered_candles": covered,
            "required_covered_candles": 7,
            "forming_start": self._forming_start,
            "forming_ticks": len(self._forming_ticks),
            "gap_active": bool(self._gap_active),
            "last_completed_start": (
                float(completed[-1].start_timestamp) if completed else None
            ),
        }

    def update(self, price: float, timestamp: float) -> HistoryUpdate:
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Candle history price must be finite and positive")
        if not math.isfinite(timestamp):
            raise ValueError("Candle history timestamp must be finite")
        if self._last_timestamp is not None and timestamp < self._last_timestamp:
            raise ValueError("Candle history timestamps must not move backwards")

        self._last_timestamp = timestamp
        minute_start = math.floor(timestamp / CANDLE_SECONDS) * CANDLE_SECONDS
        tick = PriceTick(timestamp, price)
        closed: Optional[CandleSnapshot] = None

        if self._forming_start is None:
            if self._completed:
                expected = self._completed[-1].start_timestamp + CANDLE_SECONDS
                if minute_start == self._completed[-1].start_timestamp:
                    # Broker history included the currently forming candle.
                    self._completed.pop()
                elif minute_start != expected:
                    self._register_gap(minute_start, expected)
                    self._completed.clear()
            self._start_forming(minute_start, tick)
            return HistoryUpdate(self._build_window(timestamp), None)

        if minute_start != self._forming_start:
            if minute_start < self._forming_start:
                raise ValueError("Candle history minute moved backwards")
            difference = minute_start - self._forming_start
            if difference != CANDLE_SECONDS:
                self._register_gap(
                    minute_start,
                    self._forming_start + CANDLE_SECONDS,
                )
                # A gap invalidates the prior window. Drop the pre-gap forming
                # candle instead of appending it to an empty history, which
                # would leave non-contiguous timestamps in the deque.
                self._completed.clear()
                self._start_forming(minute_start, tick)
                return HistoryUpdate(self._build_window(timestamp), None)
            closed = self._complete_forming_candle()
            self._start_forming(minute_start, tick)
        else:
            self._forming_ticks.append(tick)

        return HistoryUpdate(self._build_window(timestamp), closed)

    def seed_candles(self, candles: Sequence[CandleSnapshot]) -> None:
        """Seed completed OHLC history without inventing tick distributions."""
        if not candles:
            return
        if any(
            candles[index + 1].start_timestamp <= candles[index].start_timestamp
            for index in range(len(candles) - 1)
        ):
            raise ValueError("Seed candles must be ordered by timestamp")
        continuous_start = len(candles) - 1
        while continuous_start > 0 and math.isclose(
            candles[continuous_start].start_timestamp
            - candles[continuous_start - 1].start_timestamp,
            CANDLE_SECONDS,
            abs_tol=1e-6,
        ):
            continuous_start -= 1
        selected = [
            replace(candle, source="broker_seed", tick_count=0, ticks=())
            for candle in candles[
                max(continuous_start, len(candles) - HOUR_WINDOW_MINUTES) :
            ]
        ]
        self._completed = deque(selected, maxlen=HOUR_WINDOW_MINUTES)
        self._forming_start = None
        self._forming_ticks = []
        self._last_timestamp = candles[-1].start_timestamp + CANDLE_SECONDS - 1.0
        self._seed_end_timestamp = candles[-1].start_timestamp + CANDLE_SECONDS
        self._gap_detected = continuous_start > 0
        self._gap_active = continuous_start > 0
        self._missing_minutes = 0 if not self._gap_active else 1
        self._last_gap_at = (
            candles[continuous_start].start_timestamp
            if self._gap_active
            else None
        )
        self._seeded = True

    def seed_live_candles(self, candles: Sequence[CandleSnapshot]) -> None:
        """Seed completed candles that already carry real tick distributions.

        Used only for an explicit recent-live resume (same asset, contiguous
        recent live minutes).  Unlike ``seed_candles`` this preserves ticks and
        tick_count so the tick-profile readiness tier can be ready immediately.
        """
        if not candles:
            return
        ordered = sorted(
            (replace(candle, source="live") for candle in candles),
            key=lambda candle: candle.start_timestamp,
        )
        if any(
            ordered[index + 1].start_timestamp <= ordered[index].start_timestamp
            for index in range(len(ordered) - 1)
        ):
            raise ValueError("Live seed candles must be ordered by timestamp")
        continuous_start = len(ordered) - 1
        while continuous_start > 0 and math.isclose(
            ordered[continuous_start].start_timestamp
            - ordered[continuous_start - 1].start_timestamp,
            CANDLE_SECONDS,
            abs_tol=1e-6,
        ):
            continuous_start -= 1
        selected = ordered[
            max(continuous_start, len(ordered) - HOUR_WINDOW_MINUTES) :
        ]
        self._completed = deque(selected, maxlen=HOUR_WINDOW_MINUTES)
        self._forming_start = None
        self._forming_ticks = []
        self._last_timestamp = selected[-1].start_timestamp + CANDLE_SECONDS - 1.0
        self._seed_end_timestamp = selected[-1].start_timestamp + CANDLE_SECONDS
        self._gap_detected = continuous_start > 0
        self._gap_active = continuous_start > 0
        self._missing_minutes = 0 if not self._gap_active else 1
        self._last_gap_at = (
            ordered[continuous_start].start_timestamp
            if self._gap_active
            else None
        )
        self._seeded = True

    def reset(self) -> None:
        self._completed.clear()
        self._forming_start = None
        self._forming_ticks.clear()
        self._last_timestamp = None
        self._seed_end_timestamp = None
        self._gap_detected = False
        self._gap_active = False
        self._missing_minutes = 0
        self._last_gap_at = None
        self._seeded = False

    def _build_window(self, timestamp: float) -> Optional[MarketWindow]:
        if len(self._completed) < 8 or self._forming_start is None:
            return None
        completed = tuple(self._completed)[-8:]
        return MarketWindow(
            completed_candles=completed,
            forming_open_timestamp=self._forming_start,
            forming_open_price=self._forming_ticks[0].price,
            event_timestamp=timestamp,
            forming_ticks=tuple(self._forming_ticks),
            min_tick_size=self.min_tick_size,
        )

    def _start_forming(self, minute_start: float, tick: PriceTick) -> None:
        self._forming_start = minute_start
        self._forming_ticks = [tick]

    def _complete_forming_candle(self) -> Optional[CandleSnapshot]:
        if self._forming_start is None or not self._forming_ticks:
            return None
        prices = [tick.price for tick in self._forming_ticks]
        candle = CandleSnapshot(
            start_timestamp=self._forming_start,
            open=prices[0],
            high=max(prices),
            low=min(prices),
            close=prices[-1],
            tick_count=len(prices),
            ticks=tuple(self._forming_ticks),
            source="live",
        )
        self._completed.append(candle)
        if self._gap_active and len(self._completed) >= 8:
            self._gap_active = False
        return candle

    def _register_gap(self, minute_start: float, expected_start: float) -> None:
        missing = max(1, int(round((minute_start - expected_start) / CANDLE_SECONDS)))
        self._gap_detected = True
        self._gap_active = True
        self._missing_minutes += missing
        self._last_gap_at = minute_start

