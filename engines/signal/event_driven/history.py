"""Compatibility wrapper for the canonical candle history.

The data layer owns ``CandleHistory``. This wrapper preserves the previous
``update`` return contract used by offline tests and tooling.
"""

from __future__ import annotations

from typing import Optional

from engines.data.candles import CandleSnapshot, MarketWindow
from engines.data.history import CandleHistory


class EventFeatureHistory(CandleHistory):
    """Deprecated view over ``CandleHistory`` returning the market window."""

    def __init__(self, asset: str, min_tick_size: float) -> None:
        super().__init__(asset, min_tick_size)
        self.last_closed_candle: Optional[CandleSnapshot] = None

    def update(self, price: float, timestamp: float) -> Optional[MarketWindow]:
        result = super().update(price, timestamp)
        self.last_closed_candle = result.closed_candle
        return result.window


__all__ = ["EventFeatureHistory"]
