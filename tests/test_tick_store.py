"""Canonical live tick store tests."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from engines.contracts import TickData
from engines.signal.event_driven.replay import read_capture_csv
from engines.storage.ticks import TickStore, describe_ticks, recent_live_candles


def tick(seconds: float, price: float, sequence: int) -> TickData:
    return TickData(
        current_price=price,
        previous_price=price,
        timestamp_ms=int(seconds * 1000),
        asset="BCHUSD_otc",
        bid=price - 0.01,
        ask=price + 0.01,
        sequence=sequence,
    )


class TickStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ticks"
        self.store = TickStore(self.root, "BCHUSD_otc")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_writes_one_file_with_live_provenance(self) -> None:
        self.assertTrue(self.store.record(tick(1_700_000_000.0, 186.1, 1)))
        self.assertTrue(self.store.record(tick(1_700_000_001.0, 186.2, 2)))
        self.store.close()
        directory = self.root / "BCHUSD_otc"
        files = list(directory.glob("*.csv"))
        self.assertEqual(1, len(files))
        with files[0].open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(2, len(rows))
        self.assertEqual("live", rows[0]["provenance"])
        self.assertEqual("186.1", rows[0]["price"])

    def test_flush_makes_rows_readable_before_close(self) -> None:
        self.assertTrue(self.store.record(tick(1_700_000_000.0, 186.1, 41)))
        self.store.flush()
        path = next((self.root / "BCHUSD_otc").glob("*.csv"))
        with path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(1, len(rows))
        self.assertEqual("41", rows[0]["sequence"])
        self.assertEqual("live", rows[0]["provenance"])

    def test_exact_duplicate_is_skipped(self) -> None:
        item = tick(1_700_000_000.0, 186.1, 1)
        self.assertTrue(self.store.record(item))
        self.assertFalse(self.store.record(item))
        self.assertEqual(1, self.store.written)
        self.assertEqual(1, self.store.skipped)

    def test_status_reports_rows(self) -> None:
        self.store.record(tick(1_700_000_000.0, 186.1, 1))
        self.store.close()
        lines = describe_ticks(self.root)
        self.assertTrue(any("BCHUSD_otc" in line for line in lines))
        self.assertTrue(any("rows=" in line for line in lines))

    def test_recent_live_candles_builds_contiguous_resume_window(self) -> None:
        base = 1_800_000_000.0 - (1_800_000_000.0 % 60.0)
        now = base + 9 * 60.0 + 10.0
        # Previous 8 completed minutes: base+60 .. base+480.
        sequence = 0
        for minute in range(1, 9):
            start = base + minute * 60.0
            for offset, delta in enumerate((0.0, 0.2, 0.4, 0.1, 0.3)):
                sequence += 1
                self.store.record(
                    tick(start + offset + 1.0, 100.0 + minute + delta, sequence)
                )
        self.store.close()
        candles = recent_live_candles(self.root, "BCHUSD_otc", now=now, count=8)
        self.assertEqual(8, len(candles))
        self.assertEqual(
            [base + minute * 60.0 for minute in range(1, 9)],
            [candle.start_timestamp for candle in candles],
        )
        self.assertTrue(all(candle.source == "live" for candle in candles))
        self.assertTrue(all(candle.tick_count == 5 for candle in candles))
        self.assertTrue(all(len(candle.ticks) == 5 for candle in candles))
        # Advancing time by one minute creates a gap: do not warm-start.
        self.assertEqual(
            [],
            recent_live_candles(self.root, "BCHUSD_otc", now=now + 60.0, count=8),
        )

    def test_recent_live_candles_missing_minute_returns_empty(self) -> None:
        base = 1_800_000_000.0 - (1_800_000_000.0 % 60.0)
        for minute in (1, 2, 3, 5, 6, 7, 8, 9):
            self.store.record(tick(base + minute * 60.0 + 1.0, 100.0 + minute, minute))
        self.store.close()
        self.assertEqual(
            [], recent_live_candles(self.root, "BCHUSD_otc", now=base + 10 * 60.0)
        )



    def test_live_seed_primes_market_readiness_on_first_tick(self) -> None:
        from engines.data.engine import DataEngine

        base = 1_800_000_000.0 - (1_800_000_000.0 % 60.0)
        now = base + 9 * 60.0 + 10.0
        candles = []
        for minute in range(1, 9):
            start = base + minute * 60.0
            sequence = 0
            for offset, delta in enumerate((0.0, 0.2, 0.4, 0.1, 0.3)):
                sequence += 1
                self.store.record(
                    tick(start + offset + 1.0, 100.0 + minute + delta, sequence)
                )
        self.store.close()
        candles = recent_live_candles(self.root, "BCHUSD_otc", now=now, count=8)
        engine = DataEngine("BCHUSD_otc", event_min_tick_size=0.01)
        self.assertTrue(engine.seed_live_history(candles, now=now))
        snapshot = engine.on_tick(100.3, now)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertTrue(snapshot.readiness.snapshot_ready)
        self.assertTrue(snapshot.readiness.tick_profiles_ready)
        self.assertTrue(snapshot.readiness.market_ready)

    def test_event_replay_reads_the_tick_store(self) -> None:
        self.store.record(tick(1_700_000_000.0, 186.1, 1))
        self.store.record(tick(1_700_000_001.0, 186.2, 2))
        self.store.close()
        path = next((self.root / "BCHUSD_otc").glob("*.csv"))
        prices = list(read_capture_csv(path))
        self.assertEqual(2, len(prices))
        self.assertAlmostEqual(186.1, prices[0].price, places=6)


if __name__ == "__main__":
    unittest.main()
