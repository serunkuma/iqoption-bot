"""Persistent UTC-day ledger for real settlements."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engines.execution.live_ledger import LiveDayLedger, utc_day


class LiveDayLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ledger"
        self.ledger = LiveDayLedger(self.root, stake=10.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_records_wins_losses_and_draws(self) -> None:
        self.ledger.record(
            trade_id="t1", outcome="win", profit=8.6, stake=10.0
        )
        self.ledger.record(
            trade_id="t2", outcome="loss", profit=-10.0, stake=10.0
        )
        self.ledger.record(
            trade_id="t3", outcome="draw", profit=0.0, stake=10.0
        )
        snapshot = self.ledger.snapshot()
        self.assertEqual(3, snapshot["trades"])
        self.assertEqual(1, snapshot["wins"])
        self.assertEqual(1, snapshot["losses"])
        self.assertEqual(1, snapshot["draws"])
        self.assertAlmostEqual(-1.4, snapshot["net_pnl"])
        self.assertEqual("t3", snapshot["last_trade_id"])

    def test_survives_a_new_instance(self) -> None:
        self.ledger.record(trade_id="t1", outcome="win", profit=8.6)
        reopened = LiveDayLedger(self.root, stake=10.0)
        self.assertEqual(1, reopened.snapshot()["trades"])
        self.assertAlmostEqual(8.6, reopened.snapshot()["net_pnl"])

    def test_day_files_are_separate(self) -> None:
        day_one = utc_day(1_700_000_000.0)
        day_two = utc_day(1_700_100_000.0)
        self.assertNotEqual(day_one, day_two)
        self.ledger.record(
            trade_id="t1", outcome="win", profit=8.6, at=1_700_000_000.0
        )
        self.ledger.record(
            trade_id="t2", outcome="loss", profit=-10.0, at=1_700_100_000.0
        )
        self.assertEqual(1, self.ledger.snapshot(day_one)["trades"])
        self.assertEqual(1, self.ledger.snapshot(day_two)["trades"])
        self.assertEqual(
            2, len(list(self.root.glob("*.json")))
        )

    def test_corrupt_file_is_read_as_empty(self) -> None:
        target = self.ledger.path_for()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{not json", encoding="utf-8")
        self.assertEqual(0, self.ledger.snapshot()["trades"])
        self.ledger.record(trade_id="t1", outcome="win", profit=8.6)
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(1, payload["trades"])


if __name__ == "__main__":
    unittest.main()
