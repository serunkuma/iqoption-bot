"""Runner-level demo lane test with a fake broker and a synthetic feed."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
from engines.contracts import TickData
from tests.paper_helpers import write_settings
from tests.test_execution_blitz import (
    FakeBrokerClient,
    make_order,
    make_settlement,
)

BASE_TIME = 1_700_000_000.0 - (1_700_000_000.0 % 60.0)


class FakeFeed:
    def __init__(self, settings, client, *, registry=None) -> None:
        self._ticks = [
            TickData(
                current_price=100.0 + second * 0.001,
                previous_price=100.0 + second * 0.001,
                timestamp_ms=int((BASE_TIME + second) * 1000),
                asset="BTCUSD_otc",
                bid=100.0 + second * 0.001,
                ask=100.0 + second * 0.001,
                sequence=second + 1,
            )
            for second in range(0, 9 * 60)
        ]
        self._index = 0
        self.closed = False

    def open(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    @property
    def stats(self) -> dict[str, int]:
        return {"accepted": self._index}

    async def next_tick(self) -> TickData:
        if self._index >= len(self._ticks):
            raise asyncio.CancelledError
        if self._index and self._index % 60 == 0:
            await asyncio.sleep(0)
        tick = self._ticks[self._index]
        self._index += 1
        return tick


class RunnerDemoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        calibration = self.root / "config" / "cycle.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text(
            json.dumps(
                {"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}
            ),
            encoding="utf-8",
        )
        self.settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            calibration_path=str(calibration),
            reporting={"enabled": True, "markdown": True, "html": True},
        )
        self.client = FakeBrokerClient(
            order=make_order(), settlement=make_settlement()
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_demo_lane_writes_trade_and_report(self) -> None:
        with mock.patch.object(runner, "_build_client", return_value=self.client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeed):
                code = await runner._run_paper_async(
                    self.settings, include_ticks=False
                )
        self.assertEqual(0, code)
        self.assertEqual(1, len(self.client.buy_calls))
        runs = list((self.root / "data" / "runs").iterdir())
        self.assertEqual(1, len(runs))
        run_dir = runs[0]
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual("demo", payload["mode"])
        self.assertEqual("blitz_demo", payload["execution"]["adapter"])
        self.assertEqual(1, payload["counters"]["trades"])
        self.assertEqual(1, payload["counters"]["settlements"])
        self.assertTrue((run_dir / "report.json").is_file())
        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(1, report["summary"]["wins"])
        self.assertAlmostEqual(0.86, report["summary"]["net"])
        trades = (run_dir / "trades.jsonl").read_text(encoding="utf-8")
        self.assertIn('"mode": "demo"', trades)
        self.assertIn('"outcome": "win"', trades)


if __name__ == "__main__":
    unittest.main()
