"""Multi-asset lanes: settings, command routing, exposure, and the fan-out.

The bridge is one stream feeding many subscriptions; commands go back to exactly
one tab. These tests pin both halves, because broadcasting a command would inject
the same order frame into every open chart.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
from engines.contracts import TickData
from engines.execution.guard import ExecutionGuardConfig
from engines.execution.portfolio import Portfolio
from engines.execution.guard import ExecutionGuard
from iqoption_api.transport import CAPTURE_SOURCE, ExtensionBridge
from settings import SettingsError, load_settings
from tests.paper_helpers import write_settings


def tick_envelope(active_id: int, price: float = 100.0) -> str:
    return json.dumps(
        {
            "source": CAPTURE_SOURCE,
            "direction": "in",
            "payload": json.dumps(
                {
                    "name": "candle-generated",
                    "msg": {"active_id": active_id, "close": price},
                }
            ),
        }
    )


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


def multi_lane_payload(root: Path, *, count: int = 3) -> dict:
    symbols = ["US2000_N", "XAUUSD_op", "USSPX500_N", "USOUSD_op", "DXY"][:count]
    tick_sizes = {
        "US2000_N": (0.01, 1.0),
        "XAUUSD_op": (0.005, 0.1),
        "USSPX500_N": (0.005, 0.1),
        "USOUSD_op": (0.0005, 0.01),
        "DXY": (0.00001, 0.001),
    }
    return {
        "schema_version": 5,
        "lanes": [
            {
                "symbol": symbol,
                "active_id": 1000 + index,
                "min_tick_size": tick_sizes[symbol][0],
                "pip_size": tick_sizes[symbol][1],
            }
            for index, symbol in enumerate(symbols)
        ],
        "signal_sets": {
            "test": {
                "engine": "cycle_driven",
                "mode": "rule",
                "calibration_path": "config/test_event.json",
            }
        },
        "accounts": {
            "test": {
                "kind": "demo",
                "balance_id": 108121381,
                "bridge_port": 8766,
                "signal_set": "test",
                "stake": 1.0,
                "stake_mode": "fixed",
                "max_open_trades": count,
                "max_open_trades_per_asset": 1,
                "journal_path": "data/trade/orders.jsonl",
                "day_ledger_root": "data/trade/demo-ledger",
            }
        },
        "bridge": {"host": "127.0.0.1"},
        "execution": {
            "payout": 0.86,
            "min_payout": 86,
            "settlement_grace_seconds": 5.0,
            "cooldown_seconds": 0.0,
            "settlement_timeout_seconds": 180.0,
            "shutdown_settle_seconds": 180.0,
            "kill_switch_path": str(root / "data" / "trade" / "KILL"),
            "payout_refresh_seconds": 0.0,
        },
        "storage": {
            "data_root": "data",
            "run_root": "data/runs",
            "ledger_root": "data/event_ledger",
            "model_root": "data/signal_models",
            "manifest_root": "data/models",
        },
        "telemetry": {"heartbeat_seconds": 5.0},
        "reporting": {"enabled": False, "markdown": False, "html": False},
    }


class LaneSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load(self, payload: dict, name: str = "settings.json"):
        path = self.root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return load_settings(path, repo_root=self.root)

    def test_lanes_list_and_account_resolution(self) -> None:
        settings = self._load(multi_lane_payload(self.root))
        self.assertEqual(5, settings.schema_version)
        self.assertEqual(("US2000_N", "XAUUSD_op", "USSPX500_N"), settings.symbols)
        self.assertEqual(3, settings.lane_count)
        self.assertEqual("US2000_N", settings.asset.symbol)
        self.assertEqual(3, settings.execution.max_open_trades)
        self.assertEqual(1, settings.execution.max_open_trades_per_asset)
        self.assertEqual("test", settings.account_name)

    def test_with_lane_view_carries_asset_identity_and_tick_sizes(self) -> None:
        payload = multi_lane_payload(self.root)
        settings = self._load(payload)
        view = settings.with_lane("XAUUSD_op")
        self.assertEqual("XAUUSD_op", view.asset.symbol)
        self.assertEqual(0.005, view.asset.min_tick_size)
        self.assertEqual(0.1, view.asset.pip_size)
        self.assertEqual("US2000_N", settings.asset.symbol)
        self.assertEqual(0.01, settings.asset.min_tick_size)

    def test_old_single_account_schema_is_rejected(self) -> None:
        payload = {
            "schema_version": 4,
            "mode": "paper",
            "assets": [{"symbol": "BTCUSD_otc", "active_id": 1}],
        }
        with self.assertRaises(SettingsError):
            self._load(payload)

    def test_rejects_duplicate_symbol_and_id(self) -> None:
        payload = multi_lane_payload(self.root)
        payload["lanes"][1]["symbol"] = "US2000_N"
        settings = self._load(payload)
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()

        payload = multi_lane_payload(self.root)
        payload["lanes"][1]["active_id"] = payload["lanes"][0]["active_id"]
        settings = self._load(payload)
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()

    def test_rejects_unknown_top_level_keys(self) -> None:
        payload = multi_lane_payload(self.root)
        payload["assets"] = [{"symbol": "US2000_N"}]
        with self.assertRaises(SettingsError):
            self._load(payload)
        payload = multi_lane_payload(self.root)
        payload["mode"] = "paper"
        with self.assertRaises(SettingsError):
            self._load(payload)

    def test_max_open_trades_cannot_exceed_lanes(self) -> None:
        payload = multi_lane_payload(self.root)
        payload["accounts"]["test"]["max_open_trades"] = 4
        with self.assertRaises(SettingsError):
            self._load(payload)

    def test_calibration_files_must_exist_at_validation(self) -> None:
        payload = multi_lane_payload(self.root)
        payload["signal_sets"]["test"]["calibration_path"] = "config/missing.json"
        settings = self._load(payload)
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()

    def test_unknown_account_is_named_with_known_accounts(self) -> None:
        payload = multi_lane_payload(self.root)
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(SettingsError) as caught:
            load_settings(path, account="nope", repo_root=self.root)
        self.assertIn("test", str(caught.exception))


class BridgeRoutingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bridge = ExtensionBridge()
        self.gold = FakeSocket()
        self.index = FakeSocket()
        for index, socket in enumerate((self.gold, self.index), start=1):
            self.bridge.clients.add(socket)
            self.bridge.client_ids[socket] = index
        self.bridge._client_seq = 2

    async def test_frames_are_attributed_to_the_tab_that_sent_them(self) -> None:
        self.bridge._handle(tick_envelope(1912), client_id=1)
        self.bridge._handle(tick_envelope(1473), client_id=2)
        self.assertEqual(1, self.bridge.client_for(1912))
        self.assertEqual(2, self.bridge.client_for(1473))
        self.assertIsNone(self.bridge.client_for(9999))

    async def test_order_goes_to_the_assets_owner_only(self) -> None:
        self.bridge._handle(tick_envelope(1912), client_id=1)
        sent = await self.bridge.send_frame({"name": "open-option"}, active_id=1912)
        self.assertEqual(1, sent)
        self.assertEqual(1, len(self.gold.sent))
        self.assertEqual([], self.index.sent)
        self.assertIn("open-option", self.gold.sent[0])

    async def test_unattributed_command_goes_to_exactly_one_client(self) -> None:
        sent = await self.bridge.send_frame({"name": "get-balances"})
        self.assertEqual(1, sent)
        self.assertEqual(1, len(self.gold.sent))
        self.assertEqual([], self.index.sent)

    async def test_broadcast_is_explicit(self) -> None:
        sent = await self.bridge.send_all({"action": "pan"})
        self.assertEqual(2, sent)
        self.assertEqual(1, len(self.gold.sent))
        self.assertEqual(1, len(self.index.sent))

    async def test_owner_is_forgotten_when_the_tab_closes(self) -> None:
        self.bridge._handle(tick_envelope(1912), client_id=1)
        self.bridge.clients.discard(self.gold)
        self.bridge.client_ids.pop(self.gold, None)
        self.assertIsNone(self.bridge.client_for(1912))
        sent = await self.bridge.send_frame({"name": "open-option"}, active_id=1912)
        self.assertEqual(1, sent)
        self.assertEqual(1, len(self.index.sent))

    async def test_overlapping_tabs_fall_back_to_the_remaining_streamer(self) -> None:
        self.bridge._handle(tick_envelope(1912), client_id=1)
        self.bridge._handle(tick_envelope(1912), client_id=2)
        self.assertEqual({1, 2}, set(self.bridge.active_clients[1912]))

        # The last writer closes; the other tab still has the asset open.
        self.bridge.clients.discard(self.index)
        self.bridge.client_ids.pop(self.index, None)
        self.assertEqual(1, self.bridge.client_for(1912))
        sent = await self.bridge.send_frame({"name": "open-option"}, active_id=1912)
        self.assertEqual(1, sent)
        self.assertEqual(1, len(self.gold.sent))
        self.assertEqual([], self.index.sent)


class PortfolioTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_one_position_per_asset_but_the_account_takes_more(self) -> None:
        payload = multi_lane_payload(self.root, count=2)
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        settings = load_settings(path, repo_root=self.root)
        portfolio = Portfolio(settings)
        self.assertTrue(portfolio.can_open("US2000_N").allowed)
        portfolio.claim("US2000_N", object())
        self.assertFalse(portfolio.can_open("US2000_N").allowed)
        self.assertEqual("open_trade", portfolio.can_open("US2000_N").reason)
        # A different asset still has its own slot.
        self.assertTrue(portfolio.can_open("XAUUSD_op").allowed)
        portfolio.claim("XAUUSD_op", object())
        self.assertEqual(2, portfolio.count())

    def test_account_cap_refuses_a_third_asset(self) -> None:
        payload = multi_lane_payload(self.root, count=3)
        payload["accounts"]["test"]["max_open_trades"] = 1
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        settings = load_settings(path, repo_root=self.root)
        portfolio = Portfolio(settings)
        portfolio.claim("US2000_N", object())
        decision = portfolio.can_open("XAUUSD_op")
        self.assertFalse(decision.allowed)
        self.assertEqual("account_open_trade", decision.reason)

    def test_one_guard_halts_every_lane(self) -> None:
        payload = multi_lane_payload(self.root, count=2)
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        settings = load_settings(path, repo_root=self.root)
        portfolio = Portfolio(settings)
        portfolio.guard.halt("kill_switch")
        for symbol in settings.symbols:
            decision = portfolio.guard.check(
                now=1.0,
                stake=1.0,
                payout_percent=90,
                has_open_trade=portfolio.has_open(symbol),
                balance=100.0,
                demo=True,
            )
            self.assertFalse(decision.allowed)
            self.assertIn("halted", decision.reason)

    def test_release_frees_the_slot(self) -> None:
        payload = multi_lane_payload(self.root, count=2)
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        settings = load_settings(path, repo_root=self.root)
        portfolio = Portfolio(settings)
        portfolio.claim("US2000_N", object())
        portfolio.release("US2000_N")
        portfolio.release("US2000_N")
        self.assertEqual(0, portfolio.count())
        self.assertTrue(portfolio.can_open("US2000_N").allowed)


BASE_TIME = 1_700_000_000.0 - (1_700_000_000.0 % 60.0)


class LaneFeed:
    """One synthetic feed per lane, ending by raising CancelledError."""

    def __init__(self, settings, client, *, registry=None) -> None:
        self.symbol = settings.asset.symbol
        self._ticks = [
            TickData(
                current_price=100.0 + second * 0.001,
                previous_price=100.0 + second * 0.001,
                timestamp_ms=int((BASE_TIME + second) * 1000),
                asset=self.symbol,
                bid=100.0 + second * 0.001,
                ask=100.0 + second * 0.001,
                sequence=second + 1,
            )
            for second in range(0, 6 * 60)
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
        if self._index and self._index % 30 == 0:
            await asyncio.sleep(0)
        tick = self._ticks[self._index]
        self._index += 1
        return tick


class BrokenLaneFeed(LaneFeed):
    """A lane whose feed raises a real error on the first tick."""

    async def next_tick(self) -> TickData:
        raise RuntimeError("feed exploded")


class FakeClient:
    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def sync_time(self) -> int:
        return 0


class MultiLaneRunnerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text(
            json.dumps({"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}),
            encoding="utf-8",
        )
        payload = multi_lane_payload(self.root, count=2)
        payload["reporting"] = {"enabled": True, "markdown": True, "html": True}
        path = self.root / "settings.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.path = path
        self.settings = load_settings(path, paper=True, repo_root=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_two_lanes_tick_and_report_side_by_side(self) -> None:
        with mock.patch.object(runner, "_build_client", return_value=FakeClient()):
            with mock.patch.object(runner, "BridgeFeed", LaneFeed):
                code = await runner._run_paper_async(
                    self.settings, include_ticks=False
                )
        self.assertEqual(0, code)
        runs = list((self.root / "data" / "runs").iterdir())
        self.assertEqual(1, len(runs))
        run_dir = runs[0]
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(["US2000_N", "XAUUSD_op"], [l["symbol"] for l in payload["lanes"]])
        self.assertEqual(2, payload["portfolio"]["max_open_trades"])
        # Both lanes saw every tick of their own feed; totals are merged.
        self.assertEqual(720, payload["counters"]["ticks"])
        for lane in payload["lanes"]:
            self.assertFalse(lane["failed"])
            self.assertEqual(360, lane["counters"]["ticks"])
            self.assertEqual(360, lane["tick_store"]["written"])
        report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(["US2000_N", "XAUUSD_op"], report["metadata"]["lanes"])
        ticks = self.root / "data" / "ticks"
        self.assertTrue((ticks / "US2000_N").is_dir())
        self.assertTrue((ticks / "XAUUSD_op").is_dir())

    async def test_a_broken_lane_does_not_stop_the_other(self) -> None:
        def feed_for(settings, client, *, registry=None):
            if settings.asset.symbol == "US2000_N":
                return BrokenLaneFeed(settings, client, registry=registry)
            return LaneFeed(settings, client, registry=registry)

        with mock.patch.object(runner, "_build_client", return_value=FakeClient()):
            with mock.patch.object(runner, "BridgeFeed", feed_for):
                code = await runner._run_paper_async(
                    self.settings, include_ticks=False
                )
        self.assertEqual(1, code)
        runs = list((self.root / "data" / "runs").iterdir())
        payload = json.loads((runs[0] / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(["US2000_N"], payload["failed_lanes"])
        states = {lane["symbol"]: lane["failed"] for lane in payload["lanes"]}
        self.assertTrue(states["US2000_N"])
        self.assertFalse(states["XAUUSD_op"])
        self.assertEqual(360, payload["lanes"][1]["counters"]["ticks"])


class TwoLaneExposureTest(unittest.IsolatedAsyncioTestCase):
    """Two engines, one portfolio: one open trade each, never two on one asset."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _build(self):
        from engines.contracts import RuntimeState
        from engines.execution.paper import PaperExecutionEngine
        from tests.paper_helpers import make_signal

        path = self.root / "settings.json"
        path.write_text(
            json.dumps(multi_lane_payload(self.root, count=2)), encoding="utf-8"
        )
        settings = load_settings(path, paper=True, repo_root=self.root)
        portfolio = Portfolio(settings)
        engines = {}
        for symbol in settings.symbols:
            view = settings.with_lane(symbol)
            engines[symbol] = PaperExecutionEngine(
                view,
                RuntimeState(asset=symbol, is_running=True),
                run_id="two-lane",
                portfolio=portfolio,
            )
        return settings, portfolio, engines, make_signal

    async def test_both_lanes_hold_one_trade_each(self) -> None:
        settings, portfolio, engines, make_signal = self._build()

        first = await engines["US2000_N"].on_signal(
            make_signal(asset="US2000_N"), 1_000.0, 100.0
        )
        second = await engines["XAUUSD_op"].on_signal(
            make_signal(asset="XAUUSD_op"), 1_000.0, 3_800.0
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(2, portfolio.count())
        self.assertTrue(portfolio.has_open("US2000_N"))
        self.assertTrue(portfolio.has_open("XAUUSD_op"))
        # Distinct ids: the report de-duplicates trades by trade_id, so two
        # lanes numbering themselves would silently drop a trade.
        self.assertNotEqual(first.trade_id, second.trade_id)
        self.assertIn("US2000_N", first.trade_id)
        self.assertIn("XAUUSD_op", second.trade_id)

    async def test_a_lane_cannot_stack_on_itself(self) -> None:
        _settings, portfolio, engines, make_signal = self._build()

        await engines["US2000_N"].on_signal(
            make_signal(asset="US2000_N"), 1_000.0, 100.0
        )
        again = await engines["US2000_N"].on_signal(
            make_signal(asset="US2000_N"), 1_001.0, 101.0
        )
        self.assertIsNone(again)
        self.assertEqual(1, portfolio.count())

    async def test_settling_one_lane_frees_only_that_slot(self) -> None:
        _settings, portfolio, engines, make_signal = self._build()

        await engines["US2000_N"].on_signal(
            make_signal(asset="US2000_N"), 1_000.0, 100.0
        )
        await engines["XAUUSD_op"].on_signal(
            make_signal(asset="XAUUSD_op"), 1_000.0, 3_800.0
        )
        # Expiry is 60s, so a tick past it settles that lane only.
        settlement = await engines["US2000_N"].on_tick(1_061.0, 101.0)
        self.assertIsNotNone(settlement)
        self.assertEqual(1, portfolio.count())
        self.assertFalse(portfolio.has_open("US2000_N"))
        self.assertTrue(portfolio.has_open("XAUUSD_op"))


class ReportAcrossLanesTest(unittest.TestCase):
    """The report must count every lane's trades, not one per trade_id."""

    def test_two_lanes_two_trades_are_both_counted(self) -> None:
        import json as _json

        from engines.reporting.run_report import build_report

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            (run_dir / "run.json").write_text(
                _json.dumps(
                    {
                        "run_id": "r1",
                        "mode": "paper",
                        "asset": {"symbol": "US2000_N"},
                        "lanes": [
                            {"symbol": "US2000_N"},
                            {"symbol": "XAUUSD_op"},
                        ],
                        "started_at": "2026-12-14T00:00:00+00:00",
                        "finished_at": "2026-12-14T00:10:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            rows = [
                {
                    "trade_id": "r1-US2000_N-paper-0001",
                    "asset": "US2000_N",
                    "mode": "paper",
                    "status": "settled",
                    "outcome": "win",
                    "profit": 0.86,
                    "stake": 1.0,
                    "payout": 0.86,
                    "entry_time": 1_000.0,
                    "settlement_time": 1_060.0,
                },
                {
                    "trade_id": "r1-XAUUSD_op-paper-0001",
                    "asset": "XAUUSD_op",
                    "mode": "paper",
                    "status": "settled",
                    "outcome": "loss",
                    "profit": -1.0,
                    "stake": 1.0,
                    "payout": 0.86,
                    "entry_time": 1_100.0,
                    "settlement_time": 1_160.0,
                },
            ]
            (run_dir / "trades.jsonl").write_text(
                "".join(_json.dumps(row) + "\n" for row in rows),
                encoding="utf-8",
            )
            report = build_report(run_dir)
            self.assertEqual(2, report.trades_total)
            self.assertEqual({"US2000_N", "XAUUSD_op"}, set(report.by_asset))
            self.assertEqual(1, report.wins)
            self.assertEqual(1, report.losses)
            self.assertAlmostEqual(-0.14, report.net)

    def test_colliding_ids_would_lose_a_trade(self) -> None:
        """Guards the reason the lane symbol is in the id."""

        from engines.reporting.run_report import _latest_trades

        rows = [
            {"trade_id": "r1-paper-0001", "asset": "US2000_N", "profit": 0.86},
            {"trade_id": "r1-paper-0001", "asset": "XAUUSD_op", "profit": -1.0},
        ]
        self.assertEqual(1, len(_latest_trades(rows)))


class LaneWatchdogTest(unittest.IsolatedAsyncioTestCase):
    """One closed chart must not end a five-asset session."""

    def _settings(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            telemetry=SimpleNamespace(heartbeat_seconds=0.01),
            mode="paper",
            asset=SimpleNamespace(symbol="US2000_N", active_id=1473),
            symbols=["US2000_N", "XAUUSD_op"],
        )

    async def test_a_silent_lane_does_not_stop_the_others(self) -> None:
        from tests.test_shutdown import FakeStatus, fake_lane

        lanes = [
            fake_lane("US2000_N", 0.0),
            fake_lane("XAUUSD_op", runner.FEED_STOP_SECONDS + 10),
        ]
        stop = runner.StopController()
        status = FakeStatus()
        task = asyncio.create_task(
            runner._heartbeat_loop(
                self._settings(), lanes, status, run_id="r", stop=stop
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(stop.event.is_set(), "a quiet lane stopped the session")
        self.assertTrue(lanes[1].stalled)
        self.assertFalse(lanes[0].stalled)
        stalled = [
            fields
            for kind, fields in status.events
            if kind == "feed_stalled"
        ]
        self.assertEqual(1, len(stalled))
        self.assertEqual("XAUUSD_op", stalled[0]["asset"])

    async def test_every_lane_silent_waits_instead_of_stopping(self) -> None:
        from tests.test_shutdown import FakeStatus, fake_lane

        age = runner.FEED_STOP_SECONDS + 10
        lanes = [fake_lane("US2000_N", age), fake_lane("XAUUSD_op", age)]
        stop = runner.StopController()
        status = FakeStatus()
        task = asyncio.create_task(
            runner._heartbeat_loop(
                self._settings(), lanes, status, run_id="r", stop=stop
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(stop.event.is_set(), "silent feeds must not end the run")
        self.assertTrue(all(lane.feed_waiting for lane in lanes))


class LiveLedgerByAssetTest(unittest.TestCase):
    def test_settlements_are_folded_per_asset(self) -> None:
        from engines.execution.live_ledger import LiveDayLedger

        with tempfile.TemporaryDirectory() as tmp:
            ledger = LiveDayLedger(Path(tmp), stake=10.0)
            ledger.record(
                trade_id="a", outcome="win", profit=8.6, stake=10.0, asset="US2000_N"
            )
            payload = ledger.record(
                trade_id="b", outcome="loss", profit=-10.0, stake=10.0, asset="DXY"
            )
            self.assertEqual(2, payload["trades"])
            self.assertAlmostEqual(-1.4, payload["net_pnl"])
            self.assertEqual(1, payload["by_asset"]["US2000_N"]["wins"])
            self.assertEqual(1, payload["by_asset"]["DXY"]["losses"])
            self.assertAlmostEqual(-10.0, payload["by_asset"]["DXY"]["net_pnl"])


class GuardConfigTest(unittest.TestCase):
    def test_guard_refuses_a_second_position_on_the_same_asset(self) -> None:
        guard = ExecutionGuard(ExecutionGuardConfig(max_open_trades=5))
        decision = guard.check(
            now=10.0,
            stake=1.0,
            payout_percent=86,
            has_open_trade=True,
            balance=100.0,
            demo=True,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual("open_trade", decision.reason)


if __name__ == "__main__":
    unittest.main()
