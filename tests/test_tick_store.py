"""Canonical live tick store tests."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from engines.contracts import TickData
from engines.signal.event_driven.replay import read_capture_csv
from engines.storage.ticks import TickStore, describe_ticks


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
