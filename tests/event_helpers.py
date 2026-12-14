"""Synthetic market helpers for the event-engine unit tests."""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    MarketWindow,
    PriceTick,
)
from engines.data.hour_auction import HourAuctionBuilder
from engines.data.shared_features import SharedCandleFeatureBuilder

BASE_PRICE = 1.10000
MIN_TICK_SIZE = 0.00001


def make_candles(
    count: int,
    *,
    start_timestamp: float = 1_700_000_000.0 - (1_700_000_000.0 % CANDLE_SECONDS),
    base: float = BASE_PRICE,
    step: float = 0.00002,
    wobble: float = 0.00001,
    ticks_per_candle: int = 20,
    direction: Optional[Sequence[int]] = None,
) -> Tuple[CandleSnapshot, ...]:
    """Build continuous one-minute candles with tick distributions."""
    candles: List[CandleSnapshot] = []
    price = base
    for index in range(count):
        sign = 1
        if direction is not None:
            sign = direction[index % len(direction)]
        open_price = price
        close_price = open_price + sign * step
        ticks = []
        for tick_index in range(ticks_per_candle):
            fraction = (tick_index + 1) / ticks_per_candle
            tick_price = (
                open_price
                + (close_price - open_price) * fraction
                + wobble * math.sin(tick_index * 1.7)
            )
            ticks.append(
                PriceTick(
                    start_timestamp + index * CANDLE_SECONDS
                    + tick_index * (CANDLE_SECONDS / ticks_per_candle),
                    tick_price,
                )
            )
        prices = [open_price, close_price, *(tick.price for tick in ticks)]
        candles.append(
            CandleSnapshot(
                start_timestamp=start_timestamp + index * CANDLE_SECONDS,
                open=open_price,
                high=max(prices),
                low=min(prices),
                close=close_price,
                tick_count=len(ticks),
                ticks=tuple(ticks),
            )
        )
        price = close_price
    return tuple(candles)


def make_window(
    candles: Sequence[CandleSnapshot],
    *,
    forming_prices: Sequence[float],
    forming_ticks_per_second: float = 1.0,
) -> MarketWindow:
    """Build a market window whose completed window is the last eight candles."""
    completed = tuple(candles)[-8:]
    last = completed[-1]
    forming_open_timestamp = last.start_timestamp + CANDLE_SECONDS
    forming_ticks = tuple(
        PriceTick(forming_open_timestamp + index / forming_ticks_per_second, price)
        for index, price in enumerate(forming_prices)
    )
    return MarketWindow(
        completed_candles=completed,
        forming_open_timestamp=forming_open_timestamp,
        forming_open_price=forming_prices[0],
        event_timestamp=forming_ticks[-1].timestamp,
        forming_ticks=forming_ticks,
        min_tick_size=MIN_TICK_SIZE,
    )


def build_context(candles: Sequence[CandleSnapshot]):
    return SharedCandleFeatureBuilder().build(tuple(candles)[-8:], MIN_TICK_SIZE)


def build_hour(candles: Sequence[CandleSnapshot], atr_7: float):
    return HourAuctionBuilder().build(tuple(candles), atr_7, MIN_TICK_SIZE)


def decision_features(**overrides: float) -> dict:
    """Complete value vector with neutral defaults for decision tests."""
    values = {
        "zone_3": 5.0,
        "dist_poc_3_atr": 0.30,
        "outside_value_3_atr": 0.20,
        "dist_high_3_atr": -0.05,
        "dist_low_3_atr": 0.45,
        "time_outside_value_8": 0.40,
        "range_pos_8": 0.70,
        "roc_7": 0.05,
        "roc_3": 0.10,
        "roc_8": 0.02,
        "roc_3_vs_7": 0.05,
        "roc_8_vs_3": -0.08,
        "accel_8": -0.02,
        "range_3_atr": 0.60,
        "va_overlap_3v7": 0.80,
        "poc_migration_3v7": 0.10,
        "acceptance_time_ratio": 0.30,
        "control_z_1h": 0.20,
        "spell_minutes": 1.0,
        "rotations_1h": 20.0,
        "efficiency_1h": 0.25,
        "edge_hold_above_1h": 0.70,
        "edge_hold_below_1h": 0.60,
        "edge_visits_above_1h": 10.0,
        "edge_visits_below_1h": 8.0,
        "atr_7_pct_price": 0.004,
        "elapsed_8": 0.50,
    }
    values.update(overrides)
    return values


def decision_levels(**overrides: float) -> dict:
    values = {
        "atr_7": 0.0001,
        "poc_3": 1.09980,
        "vah_3": 1.10000,
        "val_3": 1.09960,
        "high_3": 1.10020,
        "low_3": 1.09940,
        "high_7": 1.10040,
        "low_7": 1.09920,
    }
    values.update(overrides)
    return values


def make_event(
    *,
    event_id: int = 1,
    event_direction: int = 1,
    price: float = 1.10020,
    features: Optional[dict] = None,
    levels: Optional[dict] = None,
    timestamp: float = 1_700_000_060.0,
):
    from engines.signal.event_driven.feature_schema import (
        FEATURE_SCHEMA_VERSION,
        EventSnapshot,
    )

    values = features or decision_features()
    level_values = levels or decision_levels()
    return EventSnapshot(
        timestamp=timestamp,
        asset="EURUSD_otc",
        price=price,
        event_id=event_id,
        event_direction=event_direction,
        trigger_level="vah_3",
        feature_schema_version=FEATURE_SCHEMA_VERSION,
        features=values,
        available_features=frozenset(values),
        levels=level_values,
    )
