"""Synthetic tick paths from 5-second bars."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from engines.data.tick_synth import (
    SYNTHETIC_PROVENANCE,
    BarRow,
    SynthProfile,
    estimate_profile,
    synthesize_bar_ticks,
    write_synthetic_ticks,
)
from engines.signal.event_driven.replay import read_capture_csv


class TickSynthTest(unittest.TestCase):
    def test_reproduces_ohlc_and_scales_with_range(self) -> None:
        profile = SynthProfile(
            base_ticks=5.0,
            median_range=0.20,
            median_volume=40.0,
        )
        quiet = BarRow(1000.0, 10.0, 10.02, 9.99, 10.01, 10.0)
        active = BarRow(1005.0, 10.0, 11.0, 9.0, 10.5, 200.0)
        quiet_ticks = synthesize_bar_ticks(quiet, profile=profile)
        active_ticks = synthesize_bar_ticks(active, profile=profile)
        self.assertGreater(len(active_ticks), len(quiet_ticks))
        for bar, ticks in ((quiet, quiet_ticks), (active, active_ticks)):
            prices = [price for _, price in ticks]
            self.assertAlmostEqual(bar.open, prices[0], places=6)
            self.assertAlmostEqual(bar.close, prices[-1], places=6)
            self.assertAlmostEqual(bar.high, max(prices), places=6)
            self.assertAlmostEqual(bar.low, min(prices), places=6)
            timestamps = [ts for ts, _ in ticks]
            self.assertEqual(sorted(timestamps), timestamps)
            self.assertTrue(all(bar.start < ts <= bar.start + 5 for ts in timestamps))

    def test_zero_volume_corpus_still_scales_with_range(self) -> None:
        profile = SynthProfile(
            base_ticks=8.0,
            median_range=0.50,
            median_volume=0.0,
        )
        quiet = BarRow(1000.0, 10.0, 10.02, 9.99, 10.01, 0.0)
        median = BarRow(1005.0, 10.0, 10.25, 9.75, 10.10, 0.0)
        active = BarRow(1010.0, 10.0, 11.0, 9.0, 10.5, 0.0)
        quiet_ticks = synthesize_bar_ticks(quiet, profile=profile)
        median_ticks = synthesize_bar_ticks(median, profile=profile)
        active_ticks = synthesize_bar_ticks(active, profile=profile)
        self.assertGreater(len(median_ticks), len(quiet_ticks))
        self.assertGreater(len(active_ticks), len(median_ticks))
        for bar, ticks in (
            (quiet, quiet_ticks),
            (median, median_ticks),
            (active, active_ticks),
        ):
            prices = [price for _, price in ticks]
            self.assertAlmostEqual(bar.open, prices[0], places=6)
            self.assertAlmostEqual(bar.close, prices[-1], places=6)
            self.assertAlmostEqual(bar.high, max(prices), places=6)
            self.assertAlmostEqual(bar.low, min(prices), places=6)

    def test_flat_bar_still_emits_ticks(self) -> None:
        bar = BarRow(1000.0, 10.0, 10.0, 10.0, 10.0, 0.0)
        ticks = synthesize_bar_ticks(bar, profile=SynthProfile())
        self.assertGreaterEqual(len(ticks), 1)
        self.assertTrue(all(price == 10.0 for _, price in ticks))

    def test_writes_synthetic_provenance_and_reads_as_capture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bars = root / "candles-5s.csv"
            with bars.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    [
                        "start",
                        "end",
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "size",
                        "candle_id",
                        "asset",
                        "provenance",
                    ]
                )
                writer.writerow(
                    [1000, 1005, 10.0, 10.4, 9.8, 10.2, 50.0, 5, 1, "X", "broker_seed"]
                )
            live = root / "live.csv"
            with live.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    ["received_at_ms", "price", "bid", "ask", "sequence", "provenance"]
                )
                for index in range(5):
                    writer.writerow(
                        [1000000 + index * 1000, 10.0 + index * 0.01, 10.0, 10.0, index + 1, "live"]
                    )
            out = root / "synthetic.csv"
            report = write_synthetic_ticks(bars, live, out)
            self.assertEqual(1, report["bars"])
            self.assertTrue(out.is_file())
            with out.open("r", encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertTrue(rows)
            self.assertTrue(
                all(row["provenance"] == SYNTHETIC_PROVENANCE for row in rows)
            )
            ticks = list(read_capture_csv(out))
            self.assertEqual(len(rows), len(ticks))


if __name__ == "__main__":
    unittest.main()
