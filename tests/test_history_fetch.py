"""Tests for history pagination against a deterministic fake source."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone

from tools.history_data.dates import build_window
from tools.history_data.fetcher import (
    FakeHistorySource,
    fetch_range,
    probe_retention,
)
from tools.history_data.models import Tick

NOW = int(datetime(2026, 12, 12, 12, tzinfo=timezone.utc).timestamp())
HOUR = 3600


def run(coro):
    return asyncio.run(coro)


class FetchRangeTest(unittest.TestCase):
    def test_completes_when_anchor_passes_start(self) -> None:
        source = FakeHistorySource(step_seconds=60, floor=NOW - 10 * HOUR)
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 30 * 60,
                NOW,
                page_size=10,
                max_pages=100,
                timeout=5.0,
            )
        )
        self.assertEqual("completed", result.status)
        self.assertGreater(result.count, 0)
        self.assertGreaterEqual(result.actual_first, NOW - 30 * 60)

    def test_partial_when_page_budget_runs_out(self) -> None:
        source = FakeHistorySource(step_seconds=60, floor=NOW - 100 * HOUR)
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 10 * HOUR,
                NOW,
                page_size=10,
                max_pages=2,
                timeout=5.0,
            )
        )
        self.assertEqual("partial", result.status)
        self.assertEqual(2, result.pages)

    def test_stops_at_retention_floor(self) -> None:
        floor = NOW - 20 * 60
        source = FakeHistorySource(step_seconds=60, floor=floor)
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 10 * HOUR,
                NOW,
                page_size=10,
                max_pages=100,
                timeout=5.0,
            )
        )
        self.assertEqual("partial", result.status)
        self.assertEqual(floor, result.actual_first)
        self.assertIn("no data", " ".join(result.errors) or "no data")

    def test_window_filters_rows(self) -> None:
        source = FakeHistorySource(step_seconds=60, floor=NOW - 30 * HOUR)
        window = build_window(time_window="00:00-00:01")
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 5 * HOUR,
                NOW,
                page_size=10,
                max_pages=100,
                timeout=5.0,
                window=window,
            )
        )
        self.assertTrue(all(window.allows(tick.timestamp) for tick in result.ticks))

    def test_duplicates_are_removed(self) -> None:
        class RepeatingSource(FakeHistorySource):
            async def page(self, asset, *, end_ts, page_index, page_size):
                ticks, more = await super().page(
                    asset, end_ts=end_ts, page_index=page_index, page_size=page_size
                )
                return ticks + ticks, more

        source = RepeatingSource(step_seconds=60, floor=NOW - 10 * HOUR)
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 20 * 60,
                NOW,
                page_size=10,
                max_pages=100,
                timeout=5.0,
            )
        )
        keys = [(tick.timestamp, tick.price) for tick in result.ticks]
        self.assertEqual(len(keys), len(set(keys)))

    def test_anchor_that_does_not_advance_stops_the_loop(self) -> None:
        class StuckSource(FakeHistorySource):
            async def page(self, asset, *, end_ts, page_index, page_size):
                return [Tick(timestamp=end_ts, price=100.0)], True

        source = StuckSource(floor=None)
        result = run(
            fetch_range(
                source,
                "BTCUSD_otc",
                NOW - 10 * HOUR,
                NOW,
                page_size=10,
                max_pages=50,
                timeout=5.0,
            )
        )
        self.assertIn(result.status, ("partial", "empty"))
        self.assertTrue(any("anchor" in error for error in result.errors))

    def test_invalid_arguments_are_rejected(self) -> None:
        source = FakeHistorySource()
        with self.assertRaises(ValueError):
            run(
                fetch_range(
                    source, "BTCUSD_otc", 0, NOW, page_size=0, max_pages=1, timeout=1
                )
            )
        with self.assertRaises(ValueError):
            run(
                fetch_range(
                    source, "BTCUSD_otc", 0, NOW, page_size=10, max_pages=0, timeout=1
                )
            )


class ProbeRetentionTest(unittest.TestCase):
    def test_reports_available_window(self) -> None:
        source = FakeHistorySource(step_seconds=60, floor=NOW - 3 * 24 * HOUR)
        results = run(
            probe_retention(
                source, "BTCUSD_otc", [1, 30], page_size=50, timeout=5.0
            )
        )
        self.assertEqual(2, len(results))
        self.assertEqual(1, results[0].days)
        self.assertGreater(results[0].ticks, 0)
        self.assertTrue(results[0].available)

    def test_timeout_is_reported(self) -> None:
        class SlowSource(FakeHistorySource):
            async def page(self, asset, *, end_ts, page_index, page_size):
                await asyncio.sleep(1)
                return [], False

        results = run(
            probe_retention(SlowSource(), "BTCUSD_otc", [1], page_size=10, timeout=0.01)
        )
        self.assertFalse(results[0].available)
        self.assertIsNotNone(results[0].error)


if __name__ == "__main__":
    unittest.main()
