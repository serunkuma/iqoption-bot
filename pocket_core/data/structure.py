"""One-hour structure from the canonical one-minute candles.

Four completed 15-minute intervals plus the forming interval. An interval is
completed only when all fifteen of its one-minute candles are observed. At each
15-minute close the window rolls, the reference moves to the newly completed
interval, and break state resets to ``none``. A break reconstructed from seeded
OHLC is labelled ``candle_derived``; a break seen on a live tick is
``live_tick``.
"""

from __future__ import annotations

import math
from typing import Any, Optional, Sequence

from pocket_core.data.candles import CANDLE_SECONDS, normalize_candle
from pocket_core.data.snapshot import (
    OneHourInterval,
    OneHourStructureSnapshot,
)

INTERVAL_SECONDS = 900.0
MAX_INTERVALS = 4
MINUTES_PER_INTERVAL = 15


class OneHourStructureBuilder:
    """Aggregate canonical 1m candles into a rolling one-hour structure view."""

    def __init__(self, interval_seconds: float = INTERVAL_SECONDS) -> None:
        if interval_seconds <= 0:
            raise ValueError("Structure interval must be positive")
        self._interval_seconds = float(interval_seconds)
        self._completed: list[OneHourInterval] = []
        self._forming: Optional[OneHourInterval] = None
        self._forming_key: Optional[float] = None
        self._forming_minutes: set[float] = set()
        self._forming_live = False
        self._break_state = "none"
        self._break_direction = 0
        self._source = "partial"
        self._gap_detected = False
        self._missing_minutes = 0

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    def reset(self) -> None:
        self._completed = []
        self._forming = None
        self._forming_key = None
        self._forming_minutes = set()
        self._forming_live = False
        self._break_state = "none"
        self._break_direction = 0
        self._source = "partial"
        self._gap_detected = False
        self._missing_minutes = 0

    def seed_candles(self, candles: Sequence[Any]) -> None:
        """Build completed intervals from seeded one-minute OHLC candles."""
        self.reset()
        for candle in candles:
            self._ingest_completed(candle, live=False)
        if self._forming is not None and self._is_covered():
            self._complete_forming()
        if self._completed:
            self._source = "seeded_ohlc"
            self._reconstruct_candle_break()
        else:
            self._source = "partial"

    def on_candle_close(self, candle: Any) -> None:
        """Fold a newly completed one-minute candle into the structure."""
        self._ingest_completed(candle, live=True)

    def on_tick(self, price: float, timestamp: float) -> None:
        """Update the forming interval and detect live breaks of the reference."""
        if price <= 0 or timestamp <= 0:
            return
        key = _interval_start(timestamp, self._interval_seconds)
        if self._forming_key is None:
            self._start_forming(key, price)
        elif key > self._forming_key:
            self._complete_forming()
            self._start_forming(key, price)
        elif key == self._forming_key and self._forming is not None:
            forming = self._forming
            self._forming = OneHourInterval(
                start_timestamp=forming.start_timestamp,
                end_timestamp=forming.end_timestamp,
                open=forming.open,
                high=max(forming.high, price),
                low=min(forming.low, price),
                close=price,
            )
        else:
            return

        reference = self._reference_interval()
        if reference is not None:
            if price > reference.high:
                self._break_state = "live_tick"
                self._break_direction = 1
            elif price < reference.low:
                self._break_state = "live_tick"
                self._break_direction = -1

    def snapshot(self) -> OneHourStructureSnapshot:
        intervals = tuple(self._completed[-MAX_INTERVALS:])
        forming = self._forming
        prices_high = [interval.high for interval in intervals]
        prices_low = [interval.low for interval in intervals]
        if forming is not None:
            prices_high.append(forming.high)
            prices_low.append(forming.low)
        high_1h = max(prices_high) if prices_high else 0.0
        low_1h = min(prices_low) if prices_low else 0.0
        reference = self._reference_interval()
        return OneHourStructureSnapshot(
            intervals=intervals,
            forming=forming,
            high_1h=high_1h,
            low_1h=low_1h,
            reference_high=reference.high if reference else high_1h,
            reference_low=reference.low if reference else low_1h,
            break_state=self._break_state,
            break_direction=self._break_direction,
            ready=len(self._completed) >= MAX_INTERVALS,
            source=self._source,
            gap_detected=self._gap_detected,
            missing_minutes=self._missing_minutes,
        )

    def _reference_interval(self) -> Optional[OneHourInterval]:
        return self._completed[-1] if self._completed else None

    def _start_forming(self, key: float, price: float, live: bool = False) -> None:
        self._forming_key = key
        self._forming_live = live
        self._forming = OneHourInterval(
            start_timestamp=key,
            end_timestamp=key + self._interval_seconds,
            open=price,
            high=price,
            low=price,
            close=price,
        )
        self._forming_minutes = set()

    def _is_covered(self) -> bool:
        if self._forming is None:
            return False
        return len(self._forming_minutes) >= MINUTES_PER_INTERVAL

    def _complete_forming(self) -> None:
        if self._forming is not None and self._is_covered():
            self._completed.append(self._forming)
            if len(self._completed) > MAX_INTERVALS:
                self._completed = self._completed[-MAX_INTERVALS:]
            if self._forming_live:
                self._source = "live"
            # A new interval becomes the reference; break state is scoped to it.
            self._break_state = "none"
            self._break_direction = 0
        elif self._forming is not None and self._forming_live:
            missing = max(0, MINUTES_PER_INTERVAL - len(self._forming_minutes))
            if missing:
                self._gap_detected = True
                self._missing_minutes += missing
        self._forming = None
        self._forming_key = None
        self._forming_minutes = set()
        self._forming_live = False

    def _ingest_completed(self, candle: Any, live: bool = False) -> None:
        payload = normalize_candle(candle)
        start = float(payload.get("timestamp", 0.0) or 0.0)
        open_price = float(payload.get("open", 0.0) or 0.0)
        high = float(payload.get("high", 0.0) or 0.0)
        low = float(payload.get("low", 0.0) or 0.0)
        close = float(payload.get("close", 0.0) or 0.0)
        if open_price <= 0 or high <= 0 or low <= 0 or close <= 0:
            return
        minute_start = math.floor(start / CANDLE_SECONDS) * CANDLE_SECONDS
        key = _interval_start(minute_start, self._interval_seconds)

        if self._forming_key is None:
            self._start_forming(key, open_price, live=live)
            self._forming_minutes.add(minute_start)
            self._update_forming(open_price, high, low, close)
            return
        if key > self._forming_key:
            self._complete_forming()
            self._start_forming(key, open_price, live=live)
            self._forming_minutes.add(minute_start)
            self._update_forming(open_price, high, low, close)
            return
        if key == self._forming_key:
            self._forming_minutes.add(minute_start)
            if live:
                self._forming_live = True
            self._update_forming(open_price, high, low, close)
            if self._is_covered() and self._forming is not None:
                # Complete immediately when the fifteenth candle arrives; the
                # next tick starts a new forming interval.
                self._complete_forming()

    def _update_forming(
        self,
        open_price: float,
        high: float,
        low: float,
        close: float,
    ) -> None:
        forming = self._forming
        if forming is None:
            return
        self._forming = OneHourInterval(
            start_timestamp=forming.start_timestamp,
            end_timestamp=forming.end_timestamp,
            open=forming.open,
            high=max(forming.high, high),
            low=min(forming.low, low),
            close=close,
        )

    def _reconstruct_candle_break(self) -> None:
        """Mark the most recent startup break inside the seeded OHLC window."""
        if len(self._completed) < 2:
            return
        state = "none"
        direction = 0
        for previous, current in zip(self._completed, self._completed[1:]):
            if current.high > previous.high:
                state = "candle_derived"
                direction = 1
            elif current.low < previous.low:
                state = "candle_derived"
                direction = -1
        if state != "none":
            self._break_state = state
            self._break_direction = direction


def _interval_start(timestamp: float, interval_seconds: float) -> float:
    return float(int(timestamp // interval_seconds) * interval_seconds)
