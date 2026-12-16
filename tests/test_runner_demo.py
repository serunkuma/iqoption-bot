"""Runner-level demo lane test with a fake broker and a synthetic feed."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
from engines.contracts import TickData
from iqoption_api.models import Balance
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

    async def test_signal_only_demo_journals_signal_without_order(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            calibration_path=str(self.settings.signal.calibration_path),
            execution={"signal_only": True},
        )
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeed):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual([], client.buy_calls)
        runs = list((self.root / "data" / "runs").iterdir())
        payload = json.loads((runs[-1] / "run.json").read_text(encoding="utf-8"))
        self.assertEqual("signal_only", payload["execution"]["adapter"])
        self.assertEqual(0, payload["counters"].get("trades", 0))
        self.assertGreaterEqual(payload["counters"].get("signals", 0), 1)

    async def test_demo_lane_uses_pinned_demo_balance_and_journal(self) -> None:
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            calibration_path=str(self.settings.signal.calibration_path),
            execution={
                "demo_balance_id": 108121381,
                "demo_journal_path": "data/trade/gold-demo-orders.jsonl",
            },
        )
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeed):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual((True, 108121381), client.balance_calls[0])
        self.assertEqual(108121381, client.buy_calls[0]["balance_id"])
        runs = sorted((self.root / "data" / "runs").iterdir())
        payload = json.loads((runs[-1] / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(
            payload["execution"]["broker_journal"].endswith(
                "gold-demo-orders.jsonl"
            )
        )

    async def test_live_lane_uses_pinned_balance_and_day_ledger(self) -> None:
        settings = write_settings(
            self.root,
            mode="live",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            calibration_path=str(self.settings.signal.calibration_path),
            execution={
                "stake": 10.0,
                "demo_only": False,
                "live_balance_id": 900000001,
                "min_payout": 86,
            },
        )
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        client.balance_value = Balance(
            id=900000001, amount=66.22, currency="USD", type=2
        )
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeed):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual(1, len(client.buy_calls))
        self.assertEqual(False, client.buy_calls[0]["demo"])
        self.assertEqual(900000001, client.buy_calls[0]["balance_id"])
        runs = list((self.root / "data" / "runs").iterdir())
        payload = json.loads((runs[0] / "run.json").read_text(encoding="utf-8"))
        self.assertEqual("live", payload["mode"])
        self.assertEqual("blitz_live", payload["execution"]["adapter"])
        self.assertEqual(900000001, payload["execution"]["account"]["id"])
        self.assertEqual(10.0, payload["execution"]["stake"])
        ledger_dir = self.root / "data" / "trade" / "live-ledger"
        files = list(ledger_dir.glob("*.json"))
        self.assertEqual(1, len(files))
        ledger = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(1, ledger["trades"])
        self.assertAlmostEqual(0.86, ledger["net_pnl"])


class RunnerCliTest(unittest.TestCase):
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
        write_settings(
            self.root,
            mode="live",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            calibration_path=str(calibration),
            execution={
                "stake": 10.0,
                "demo_only": False,
                "live_balance_id": 900000001,
                "min_payout": 86,
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_live_account_runs_without_a_confirmation_flag(self) -> None:
        seen = {}

        async def fake_run(settings, *, include_ticks, duration=0.0):
            seen["mode"] = settings.mode
            seen["account"] = settings.account_name
            seen["kind"] = settings.account_kind
            return 0

        with mock.patch.object(runner, "ROOT", self.root), mock.patch.object(
            runner, "_run_paper_async", side_effect=fake_run
        ):
            code = runner.main(["test"])
        self.assertEqual(0, code)
        self.assertEqual("live", seen["mode"])
        self.assertEqual("test", seen["account"])
        self.assertEqual("live", seen["kind"])

    def test_bare_runner_lists_accounts_and_returns_two(self) -> None:
        err = io.StringIO()
        with mock.patch.object(runner, "ROOT", self.root), contextlib.redirect_stderr(err):
            code = runner.main([])
        self.assertEqual(2, code)
        self.assertIn("accounts: test", err.getvalue())

    def test_unknown_account_is_rejected_with_known_accounts(self) -> None:
        err = io.StringIO()
        with mock.patch.object(runner, "ROOT", self.root), contextlib.redirect_stderr(err):
            code = runner.main(["nope"])
        self.assertEqual(2, code)
        self.assertIn("unknown account", err.getvalue())
        self.assertIn("test", err.getvalue())

    def test_removed_confirmation_flag_is_not_accepted(self) -> None:
        with mock.patch.object(runner, "ROOT", self.root):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    runner.main(["test", "--i-understand-live"])

    def test_paper_and_signal_only_flags_are_mutually_exclusive(self) -> None:
        with mock.patch.object(runner, "ROOT", self.root):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    runner.main(["test", "--paper", "--signal-only"])

    def test_test_flag_selects_settings_test_json(self) -> None:
        source = self.root / "settings.json"
        target = self.root / "settings.test.json"
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        seen = {}

        async def fake_run(settings, *, include_ticks, duration=0.0):
            seen["source"] = settings.source_path.name
            return 0

        with mock.patch.object(runner, "ROOT", self.root), mock.patch.object(
            runner, "_run_paper_async", side_effect=fake_run
        ):
            code = runner.main(["test", "--test"])
        self.assertEqual(0, code)
        self.assertEqual("settings.test.json", seen["source"])


if __name__ == "__main__":
    unittest.main()
