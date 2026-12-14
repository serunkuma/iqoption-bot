"""Broker bars as a pseudo-tick observation stream.

History has no ticks. The event engine's features are computed from a
``PriceTick`` stream, so a bar is expanded to its four OHLC prices at 0, 25, 50
and 75 percent of the bar width. That is structure, not observation: the
provenance stays ``broker_5s`` and the expansion is named, so a dataset built
this way can never be mistaken for live ticks.

The offsets live in :mod:`engines.data.bars`, which the live lane also uses.
"""

from __future__ import annotations

from typing import Iterable, Iterator

from engines.data.bars import BAR_OHLC4_OFFSETS, bar_grid_name
from engines.data.candles import CandleSnapshot, PriceTick

GRID_PREFIX = "ohlc4-"


def grid_name(size: int) -> str:
    return bar_grid_name(size)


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


__all__ = ["BAR_OHLC4_OFFSETS", "bar_ticks", "grid_name"]
