"""Clock-aligned bars and the ohlc4 observation grid."""

from __future__ import annotations

import unittest

from engines.data.bars import (
    Bar,
    BarAggregator,
    bar_size_from_grid,
    bar_ticks as tick_bar_ticks,
)
from engines.data.candles import CandleSnapshot
from engines.signal.event_driven.bar_stream import bar_ticks as price_bar_ticks
from engines.signal.event_driven.bar_stream import grid_name


def candle(start: float, o: float, h: float, l: float, c: float) -> CandleSnapshot:
    return CandleSnapshot(
        start_timestamp=start,
        open=o,
        high=h,
        low=l,
        close=c,
        tick_count=0,
        ticks=(),
        source="broker_seed",
    )


class BarAggregatorTest(unittest.TestCase):
    def test_emits_ohlc_when_the_interval_turns(self) -> None:
        agg = BarAggregator(size=5)
        self.assertIsNone(agg.push(100.0, 10.0))
        self.assertIsNone(agg.push(101.0, 11.0))
        self.assertIsNone(agg.push(102.5, 9.5))
        self.assertIsNone(agg.push(104.9, 10.5))
        bar = agg.push(105.0, 12.0)
        self.assertIsNotNone(bar)
        assert bar is not None
        self.assertEqual(Bar(start=100.0, open=10.0, high=11.0, low=9.5, close=10.5), bar)

    def test_gap_starts_a_new_bar(self) -> None:
        agg = BarAggregator(size=5)
        agg.push(100.0, 10.0)
        bar = agg.push(120.0, 20.0)
        assert bar is not None
        self.assertEqual(100.0, bar.start)
        self.assertEqual(20.0, agg.forming().open)
        self.assertEqual(1, agg.completed)

    def test_forming_bar_is_never_emitted_on_push(self) -> None:
        agg = BarAggregator(size=5)
        agg.push(100.0, 10.0)
        self.assertIsNone(agg.push(103.0, 10.2))
        self.assertEqual(0, agg.completed)


class BarGridTest(unittest.TestCase):
    def test_grid_names_round_trip(self) -> None:
        self.assertEqual(5, bar_size_from_grid("ohlc4-5s-v1"))
        self.assertEqual(60, bar_size_from_grid("ohlc4-60s-v1"))
        self.assertIsNone(bar_size_from_grid("tick"))
        self.assertIsNone(bar_size_from_grid(""))
        self.assertEqual("ohlc4-5s-v1", grid_name(5))

    def test_ticks_use_ohlc_offsets(self) -> None:
        bar = Bar(start=1000.0, open=10.0, high=11.0, low=9.0, close=10.5)
        ticks = list(tick_bar_ticks(bar, size=5, asset="US2000_N"))
        self.assertEqual(4, len(ticks))
        self.assertEqual([10.0, 11.0, 9.0, 10.5], [t.current_price for t in ticks])
        self.assertEqual([1000000, 1001250, 1002500, 1003750], [t.timestamp_ms for t in ticks])
        self.assertEqual([1, 2, 3, 4], [t.sequence for t in ticks])
        self.assertEqual("US2000_N", ticks[0].asset)

    def test_offline_and_live_grids_agree(self) -> None:
        row = candle(1000.0, 10.0, 11.0, 9.0, 10.5)
        offline = list(price_bar_ticks([row], size=5))
        live = list(
            tick_bar_ticks(
                Bar(start=row.start_timestamp, open=row.open, high=row.high, low=row.low, close=row.close),
                size=5,
            )
        )
        self.assertEqual(
            [(t.timestamp, t.price) for t in offline],
            [(t.timestamp_ms / 1000.0, t.current_price) for t in live],
        )


if __name__ == "__main__":
    unittest.main()
