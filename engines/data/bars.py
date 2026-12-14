"""Clock-aligned bars and their pseudo-tick expansion.

One observation unit shared by the offline dataset builder and the live lane. A
bar is expanded to its four OHLC prices at fixed fractions of the bar width, so
a model trained on ``ohlc4-5s-v1`` sees the same points in replay and in a live
session. The expansion is structure, not observation; callers label it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Optional, Tuple

from engines.contracts import TickData

BAR_OHLC4_OFFSETS: Tuple[float, ...] = (0.0, 0.25, 0.5, 0.75)


def bar_grid_name(size: int) -> str:
    return f"close-{int(size)}s-v1"


def bar_size_from_grid(grid: str) -> Optional[int]:
    """Extract the bar width from ``close-{n}s-v1`` or ``ohlc4-{n}s-v1``."""

    text = str(grid or "")
    for prefix in ("close-", "ohlc4-"):
        if text.startswith(prefix) and text.endswith("s-v1"):
            try:
                return int(text[len(prefix) : -len("s-v1")])
            except ValueError:
                return None
    return None


@dataclass(frozen=True)
class Bar:
    start: float
    open: float
    high: float
    low: float
    close: float

    @property
    def end(self) -> float:
        return self.start


class BarAggregator:
    """Aggregate timestamped prices into clock-aligned bars.

    ``push`` returns the previous bar when a price arrives in a later interval.
    The forming bar is never emitted; a gap simply starts a new bar.
    """

    def __init__(self, size: int = 5) -> None:
        if size <= 0:
            raise ValueError("bar size must be positive")
        self.size = int(size)
        self._start: Optional[float] = None
        self._open = 0.0
        self._high = 0.0
        self._low = 0.0
        self._close = 0.0
        self.completed = 0

    def push(self, timestamp: float, price: float) -> Optional[Bar]:
        if price <= 0:
            return None
        start = (int(timestamp) // self.size) * self.size
        finished: Optional[Bar] = None
        if self._start is None:
            self._start = float(start)
            self._open = self._high = self._low = self._close = float(price)
            return None
        if start != int(self._start):
            finished = Bar(
                start=self._start,
                open=self._open,
                high=self._high,
                low=self._low,
                close=self._close,
            )
            self.completed += 1
            self._start = float(start)
            self._open = self._high = self._low = self._close = float(price)
            return finished
        self._high = max(self._high, float(price))
        self._low = min(self._low, float(price))
        self._close = float(price)
        return None

    def forming(self) -> Optional[Bar]:
        if self._start is None:
            return None
        return Bar(
            start=self._start,
            open=self._open,
            high=self._high,
            low=self._low,
            close=self._close,
        )


def bar_prices(bar: Bar) -> Tuple[float, float, float, float]:
    return (bar.open, bar.high, bar.low, bar.close)


def bar_close_ticks(
    bar: Bar,
    *,
    size: int = 5,
    asset: str = "",
    sequence_start: int = 1,
) -> Iterator[TickData]:
    """One observation per completed bar at its close.

    The live lane and the offline dataset both use this single point per bar,
    so a decision is made exactly once every ``size`` seconds.
    """

    if size <= 0:
        raise ValueError("bar size must be positive")
    price = float(bar.close)
    yield TickData(
        current_price=price,
        previous_price=float(bar.open),
        timestamp_ms=int(round((bar.start + size) * 1000.0)),
        asset=asset,
        bid=price,
        ask=price,
        sequence=int(sequence_start),
    )


def bar_ticks(
    bar: Bar,
    *,
    size: int = 5,
    asset: str = "",
    sequence_start: int = 1,
) -> Iterator[TickData]:
    """Four normalized ticks at 0, 25, 50 and 75 percent of the bar."""

    if size <= 0:
        raise ValueError("bar size must be positive")
    sequence = int(sequence_start)
    previous = float(bar.open)
    for fraction, price in zip(BAR_OHLC4_OFFSETS, bar_prices(bar)):
        timestamp_ms = int(round((bar.start + fraction * size) * 1000.0))
        tick = TickData(
            current_price=float(price),
            previous_price=previous,
            timestamp_ms=timestamp_ms,
            asset=asset,
            bid=float(price),
            ask=float(price),
            sequence=sequence,
        )
        previous = float(price)
        yield tick
        sequence += 1


__all__ = [
    "BAR_OHLC4_OFFSETS",
    "Bar",
    "BarAggregator",
    "bar_close_ticks",
    "bar_grid_name",
    "bar_prices",
    "bar_size_from_grid",
    "bar_ticks",
]
