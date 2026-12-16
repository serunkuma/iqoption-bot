"""Event dataset construction from a live tick file."""

from __future__ import annotations

import csv
import json
import math
import tempfile
import unittest
from pathlib import Path

from engines.signal.event_driven.replay import build_event_dataset

START = 1_700_000_000


def write_ticks(path: Path, count: int = 7200) -> None:
    base = 1.1000
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["received_at_ms", "price", "bid", "ask", "sequence", "provenance"]
        )
        for index in range(count):
            price = (
                base
                + 0.0004 * math.sin(index / 180.0)
                + 0.00005 * math.sin(index / 7.0)
                + index * 0.0000002
            )
            writer.writerow(
                [
                    (START + index) * 1000,
                    f"{price:.6f}",
                    f"{price - 0.00001:.6f}",
                    f"{price + 0.00001:.6f}",
                    index + 1,
                    "live",
                ]
            )


class EventDatasetTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_builds_event_samples_from_a_live_tick_file(self) -> None:
        ticks = self.root / "ticks.csv"
        write_ticks(ticks)
        output = self.root / "event.jsonl"
        stats = build_event_dataset(
            [ticks],
            output,
            "EURUSD_otc",
            0.0001,
            0.00001,
            max_tick_delay_seconds=2.0,
            provenance={"source": "live_ticks"},
        )
        self.assertEqual(7200, stats.ticks_read)
        self.assertGreater(stats.events_found, 0)
        self.assertGreater(stats.samples_written, 0)
        rows = [
            json.loads(line)
            for line in output.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(stats.samples_written, len(rows))
        first = rows[0]
        self.assertEqual("6.1.0", first["feature_schema_version"])
        self.assertEqual("EURUSD_otc", first["asset"])
        self.assertIn("delta_pips_by_expiry", first)
        self.assertEqual("live_ticks", first["provenance"]["source"])


if __name__ == "__main__":
    unittest.main()
