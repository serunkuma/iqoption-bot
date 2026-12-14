"""Broker bars as the shared 5-second observation stream.

History has no ticks. The event engine reads a ``PriceTick`` stream; both the
offline dataset and the live lane use one point per completed bar at its close
(``close-5s-v1``). That is structure, not observation: provenance stays
``broker_5s`` and the grid is named so a dataset can never be mistaken for live
ticks.
"""

from __future__ import annotations

from typing import Iterable, Iterator

from engines.data.bars import BAR_OHLC4_OFFSETS, bar_grid_name
from engines.data.candles import CandleSnapshot, PriceTick

GRID_PREFIX = "close-"


def grid_name(size: int) -> str:
    return bar_grid_name(size)


def close_ticks(
    candles: Iterable[CandleSnapshot],
    *,
    size: int = 5,
    sequence_start: int = 1,
) -> Iterator[PriceTick]:
    """Emit one observation per bar at its close."""

    if size <= 0:
        raise ValueError("bar size must be positive")
    sequence = int(sequence_start)
    for candle in candles:
        yield PriceTick(
            timestamp=float(candle.start_timestamp) + size,
            price=float(candle.close),
            sequence=sequence,
        )
        sequence += 1


def bar_ticks(
    candles: Iterable[CandleSnapshot],
    *,
    size: int = 5,
    sequence_start: int = 1,
) -> Iterator[PriceTick]:
    """Emit O,H,L,C per bar at fixed fractions of the bar width."""

    if size <= 0:
        raise ValueError("bar size must be positive")
    sequence = int(sequence_start)
    for candle in candles:
        prices = (candle.open, candle.high, candle.low, candle.close)
        for fraction, price in zip(BAR_OHLC4_OFFSETS, prices):
            yield PriceTick(
                timestamp=float(candle.start_timestamp) + fraction * size,
                price=float(price),
                sequence=sequence,
            )
            sequence += 1


__all__ = ["BAR_OHLC4_OFFSETS", "bar_ticks", "close_ticks", "grid_name"]
