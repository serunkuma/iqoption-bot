"""Tests for candle and derived-tick storage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.history_data.models import Candle, DerivedTick, derive_ticks
from tools.history_data.storage import (
    candles_path,
    coverage,
    describe,
    derived_path,
    read_candles,
    read_derived,
    safe_name,
    write_candles,
    write_derived,
)

BASE = 1_797_100_000


def candle(start: int, size: int = 5, base: float = 100.0) -> Candle:
    return Candle(
        asset="BCHUSD_otc",
        size=size,
        start=start,
        end=start + size,
        open=base,
        high=base + 1,
        low=base - 1,
        close=base + 0.5,
        volume=0.0,
        candle_id=str(start),
    )


class CandleStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_and_read_round_trip(self) -> None:
        path = candles_path(self.root, "BCHUSD_otc", 5)
        write_candles(path, [candle(BASE), candle(BASE + 5)])
        rows = read_candles(path)
        self.assertEqual(2, len(rows))
        self.assertEqual(BASE, rows[0].start)
        self.assertEqual(5, rows[0].size)

    def test_merge_dedupes_by_start_and_size(self) -> None:
        path = candles_path(self.root, "BCHUSD_otc", 5)
        write_candles(path, [candle(BASE)])
        _, total = write_candles(path, [candle(BASE), candle(BASE + 5)])
        self.assertEqual(2, total)
        self.assertEqual(2, len(read_candles(path)))

    def test_second_write_overwrites_same_bar(self) -> None:
        path = candles_path(self.root, "BCHUSD_otc", 5)
        write_candles(path, [candle(BASE, base=100.0)])
        write_candles(path, [candle(BASE, base=200.0)])
        rows = read_candles(path)
        self.assertEqual(1, len(rows))
        self.assertEqual(200.0, rows[0].open)

    def test_no_temporary_file_left_behind(self) -> None:
        path = candles_path(self.root, "BCHUSD_otc", 5)
        write_candles(path, [candle(BASE)])
        self.assertEqual([], list(path.parent.glob("*.tmp")))

    def test_derived_round_trip_and_dedupe(self) -> None:
        path = derived_path(self.root, "BCHUSD_otc")
        ticks = derive_ticks(candle(BASE))
        write_derived(path, ticks)
        _, total = write_derived(path, ticks)
        self.assertEqual(4, total)
        self.assertEqual(4, len(read_derived(path)))

    def test_coverage(self) -> None:
        path = candles_path(self.root, "BCHUSD_otc", 5)
        write_candles(path, [candle(BASE), candle(BASE + 5), candle(BASE + 10)])
        count, first, last = coverage(self.root, "BCHUSD_otc", 5)
        self.assertEqual(3, count)
        self.assertEqual(BASE, first)
        self.assertEqual(BASE + 10, last)

    def test_describe_lists_assets_and_sizes(self) -> None:
        write_candles(candles_path(self.root, "BCHUSD_otc", 5), [candle(BASE)])
        write_derived(derived_path(self.root, "BCHUSD_otc"), derive_ticks(candle(BASE)))
        text = "\n".join(describe(self.root))
        self.assertIn("BCHUSD_otc", text)
        self.assertIn("5s", text)
        self.assertIn("derived", text)

    def test_describe_on_empty_root(self) -> None:
        text = "\n".join(describe(self.root))
        self.assertIn("none", text)


class DeriveTest(unittest.TestCase):
    def test_four_points_in_ohlc_order(self) -> None:
        ticks = derive_ticks(candle(BASE))
        self.assertEqual(4, len(ticks))
        self.assertEqual([100.0, 101.0, 99.0, 100.5], [tick.price for tick in ticks])

    def test_timestamps_are_spread_across_the_bar(self) -> None:
        ticks = derive_ticks(candle(BASE))
        offsets = [tick.timestamp_ms - BASE * 1000 for tick in ticks]
        self.assertEqual([0, 1250, 2500, 3750], offsets)

    def test_expansion_is_recorded(self) -> None:
        tick = derive_ticks(candle(BASE))[0]
        self.assertEqual("ohlc4-v1", tick.expansion)
        self.assertEqual("candle_derived", tick.provenance)

    def test_invalid_candle_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Candle(
                asset="BCHUSD_otc",
                size=5,
                start=BASE,
                end=BASE + 5,
                open=100.0,
                high=99.0,  # below open
                low=98.0,
                close=100.5,
            )

    def test_invalid_tick_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            DerivedTick(timestamp_ms=1, price=0.0)


class SafeNameTest(unittest.TestCase):
    def test_colon_is_replaced(self) -> None:
        self.assertEqual("US2000_N", safe_name("US2000:N"))

    def test_path_separators_are_replaced(self) -> None:
        self.assertEqual("A_B_C", safe_name("A/B\\C"))

    def test_trailing_dot_is_trimmed(self) -> None:
        self.assertEqual("ABC", safe_name("ABC."))

    def test_empty_becomes_asset(self) -> None:
        self.assertEqual("asset", safe_name("   "))

    def test_round_trip_keeps_the_real_name_in_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = candles_path(root, "US2000:N", 5)
            self.assertIn("US2000_N", str(path))
            write_candles(
                path,
                [
                    Candle(
                        asset="US2000:N",
                        size=5,
                        start=BASE,
                        end=BASE + 5,
                        open=100.0,
                        high=101.0,
                        low=99.0,
                        close=100.5,
                    )
                ],
            )
            rows = read_candles(path)
            self.assertEqual("US2000:N", rows[0].asset)
            text = "\n".join(describe(root))
        self.assertIn("US2000:N", text)


if __name__ == "__main__":
    unittest.main()
