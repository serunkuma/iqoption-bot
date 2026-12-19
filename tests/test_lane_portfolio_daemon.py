"""17-lane portfolio, lane sets, bridge daemon, coordinator, and multi-run tests."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import tempfile
import time
import unittest
from pathlib import Path

import websockets

import runner
from engines.runtime.coordinator import AccountCoordinator
from engines.runtime.daemon_service import (
    BridgeDaemonService,
    DaemonTickCollector,
    daemon_registry_path,
    ensure_daemon,
    list_daemons,
    stop_daemons,
)
from engines.runtime.runner_control import (
    list_active_runners,
    register_active_runner,
    stop_paths,
    unregister_active_runner,
)
from iqoption_api.runner_client import RunnerBridgeClient
from settings import (
    MAX_RUN_LANES,
    SettingsError,
    load_lane_set,
    load_settings,
)
from tests.paper_helpers import write_settings
from tests.test_multi_asset import multi_lane_payload

ROOT = Path(__file__).resolve().parents[1]


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _write_real_settings_copy(
    root: Path,
    *,
    port: int,
    account: str = "tournament2",
    mode: str | None = None,
    martingale: dict | None = None,
) -> Path:
    """Copy the tracked catalog/signal sets with temp storage and port."""

    payload = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
    payload["accounts"][account]["bridge_port"] = int(port)
    payload["bridge"] = {"host": "127.0.0.1"}
    payload["storage"] = {
        "data_root": str(root / "data"),
        "run_root": str(root / "data" / "runs"),
        "ledger_root": str(root / "data" / "event_ledger"),
        "model_root": str(root / "data" / "signal_models"),
        "manifest_root": str(root / "data" / "models"),
        "history_root": str(root / "data" / "history"),
        "datasets_root": str(root / "data" / "datasets"),
        "tick_root": str(root / "data" / "ticks"),
        "payout_root": str(root / "data" / "payouts"),
        "decision_root": str(root / "data" / "decisions"),
    }
    payload["execution"]["kill_switch_path"] = str(root / "data" / "trade" / "KILL")
    if account == "tournament2":
        payload["accounts"][account]["journal_path"] = str(
            root / "data" / "trade" / "tournament2-orders.jsonl"
        )
        payload["accounts"][account]["day_ledger_root"] = str(
            root / "data" / "trade" / "tournament2-ledger"
        )
    if mode is not None:
        payload["accounts"][account]["kind"] = mode
        if mode == "demo":
            payload["accounts"][account]["balance_id"] = 108121381
    if martingale is not None:
        payload["accounts"][account]["martingale"] = martingale
        payload["accounts"][account]["stake_mode"] = "martingale"
    path = root / "settings.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


class LaneSetSelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tracked_catalog_and_lane_sets(self) -> None:
        raw = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(17, len(raw["lanes"]))
        self.assertEqual(
            10, sum(1 for lane in raw["lanes"] if not lane.get("collect_only"))
        )
        self.assertEqual(
            7, sum(1 for lane in raw["lanes"] if lane.get("collect_only"))
        )
        non_otc = load_settings(
            "settings.json",
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
            enforce_lane_selection=True,
        )
        self.assertEqual(10, len(non_otc.lanes))
        self.assertEqual("non_otc", non_otc.lane_set_name)
        self.assertEqual("lane_set", non_otc.lane_selection_source)
        self.assertEqual(
            3, sum(1 for lane in non_otc.lanes if not lane.collect_only)
        )
        # non_otc has 3 tradable lanes (max_open clamped from 3) and 7 collect-only
        self.assertEqual(3, non_otc.execution.max_open_trades)
        self.assertEqual(3, non_otc.configured_max_open_trades)
        self.assertEqual(
            7, sum(1 for lane in non_otc.lanes if lane.collect_only)
        )
        self.assertIsNotNone(non_otc.lane_set_sha256)
        self.assertEqual(64, len(str(non_otc.lane_set_sha256)))
        self.assertEqual(
            "non_otc",
            load_lane_set("config/lane_sets/non_otc.json", ROOT).lane_set_name,
        )
        otc = load_settings(
            "settings.json",
            account="tournament3",
            repo_root=ROOT,
            lane_set=ROOT / "config" / "lane_sets" / "otc.json",
            enforce_lane_selection=True,
        )
        self.assertEqual(7, len(otc.lanes))
        self.assertTrue(all(not lane.collect_only for lane in otc.lanes))
        self.assertEqual("signal_v6_otc", otc.signal_set_name)
        self.assertEqual(7, otc.execution.max_open_trades)
        self.assertEqual(7, otc.configured_max_open_trades)
        self.assertEqual("dynamic", otc.execution.stake_mode)
        self.assertEqual(5.0, otc.execution.stake)
        self.assertEqual(84, otc.execution.min_payout)

    def test_lane_set_exclude_resolution_and_validation(self) -> None:
        base = dict(account="tournament2", repo_root=ROOT)
        baseline = load_settings(
            "settings.json",
            **base,
            lane_set="non_otc",
            enforce_lane_selection=True,
        )
        excluded = load_settings(
            "settings.json",
            **base,
            lane_set="non_otc",
            exclude_lanes=["USOUSD_op"],
            enforce_lane_selection=True,
        )
        self.assertEqual(
            tuple(symbol for symbol in baseline.symbols if symbol != "USOUSD_op"),
            excluded.symbols,
        )
        self.assertEqual(("USOUSD_op",), excluded.excluded_lanes)
        self.assertEqual("non_otc", excluded.lane_set_name)
        self.assertEqual("lane_set", excluded.lane_selection_source)
        self.assertEqual(baseline.lane_set_sha256, excluded.lane_set_sha256)
        # Excluding the third trading lane clamps effective max_open_trades to 2.
        self.assertEqual(2, excluded.execution.max_open_trades)
        self.assertEqual(3, excluded.configured_max_open_trades)

        otc = load_settings(
            "settings.json",
            account="tournament3",
            repo_root=ROOT,
            lane_set="otc",
            exclude_lanes=["ETHUSD_OTC"],
            enforce_lane_selection=True,
        )
        self.assertEqual(6, len(otc.lanes))
        self.assertNotIn("ETHUSD_OTC", otc.symbols)
        self.assertEqual(("ETHUSD_OTC",), otc.excluded_lanes)

        bad_cases = [
            dict(lane_set="non_otc", exclude_lanes=["GHOST"]),
            dict(lane_set="non_otc", exclude_lanes=["DOTUSD_OTC"]),
            dict(lane_set="non_otc", exclude_lanes=["USOUSD_op", "USOUSD_op"]),
            dict(lane_set="non_otc", exclude_lanes=[""]),
            dict(lane_set="non_otc", exclude_lanes=[]),
            dict(
                lane_set="non_otc",
                exclude_lanes=[
                    "EU50_N",
                    "FR40_N",
                    "GER30_N",
                    "UK100_N",
                    "HK33_N",
                    "US2000_N",
                    "XAUUSD_op",
                    "USOUSD_op",
                    "AXY",
                    "BTCUSD_op",
                ],
            ),
            dict(exclude_lanes=["US2000_N"]),
            dict(lane_names=["US2000_N"], exclude_lanes=["US2000_N"]),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(SettingsError):
                    load_settings(
                        "settings.json",
                        **base,
                        enforce_lane_selection=True,
                        **kwargs,
                    )

    def test_lane_selection_validation(self) -> None:
        base = dict(account="tournament2", repo_root=ROOT)
        with self.assertRaises(SettingsError):
            load_settings("settings.json", **base, enforce_lane_selection=True)
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                **base,
                lane_set="non_otc",
                lane_names=["US2000_N"],
                enforce_lane_selection=True,
            )
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                **base,
                lane_names=["US2000_N", "GHOST"],
                enforce_lane_selection=True,
            )
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                **base,
                lane_names=["US2000_N", "US2000_N"],
                enforce_lane_selection=True,
            )
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                **base,
                lane_names=[""],
                enforce_lane_selection=True,
            )
        symbols = [lane.symbol for lane in load_settings(
            "settings.json", **base
        ).lanes[: MAX_RUN_LANES + 1]]
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                **base,
                lane_names=symbols,
                enforce_lane_selection=True,
            )
        selected = load_settings(
            "settings.json",
            **base,
            lane_names=["XAUUSD_op", "USOUSD_op"],
            enforce_lane_selection=True,
        )
        self.assertEqual(("XAUUSD_op", "USOUSD_op"), selected.symbols)
        self.assertEqual(2, selected.execution.max_open_trades)
        self.assertEqual("inline", selected.lane_selection_source)

    def test_account_settings_hash_is_selection_independent(self) -> None:
        base = dict(account="demo", repo_root=ROOT)
        full = load_settings("settings.json", **base)
        otc = load_settings(
            "settings.json",
            **base,
            lane_set="otc",
            enforce_lane_selection=True,
        )
        excluded = load_settings(
            "settings.json",
            **base,
            lane_set="otc",
            exclude_lanes=["ETHUSD_OTC"],
            enforce_lane_selection=True,
        )
        inline = load_settings(
            "settings.json",
            **base,
            lane_names=["US2000_N", "XAUUSD_op"],
            enforce_lane_selection=True,
        )
        expected = full.account_settings_hash()
        for selected in (otc, excluded, inline):
            self.assertEqual(expected, selected.account_settings_hash())
        # The full run hash remains selection/calibration aware.
        self.assertNotEqual(full.settings_hash(), otc.settings_hash())
        self.assertNotEqual(full.settings_hash(), inline.settings_hash())

    def test_lane_set_file_validation(self) -> None:
        folder = self.root / "config" / "lane_sets"
        folder.mkdir(parents=True)
        bad_payloads = [
            {"schema_version": 2, "name": "x", "lanes": ["US2000_N"]},
            {"schema_version": 1, "name": "x", "lanes": []},
            {"schema_version": 1, "name": "x", "lanes": ["US2000_N", "US2000_N"]},
            {
                "schema_version": 1,
                "name": "x",
                "lanes": [
                    "US2000_N",
                    "XAUUSD_op",
                    "USOUSD_op",
                    "AXY",
                    "HK33_N",
                    "EU50_N",
                    "FR40_N",
                    "GER30_N",
                    "UK100_N",
                    "BTCUSD_op",
                    "DOTUSD_OTC",
                ],
            },
            {"schema_version": 1, "name": "x", "lanes": ["US2000_N"], "extra": 1},
        ]
        for index, payload in enumerate(bad_payloads):
            path = folder / f"bad{index}.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(SettingsError):
                load_lane_set(path, self.root)

    def test_runner_cli_lane_selection_errors_and_check(self) -> None:
        self.assertEqual(2, runner.main(["check", "tournament2"]))
        self.assertEqual(
            2,
            runner.main(
                ["check", "tournament2", "--lane-set", "non_otc", "--lanes", "US2000_N"]
            ),
        )
        self.assertEqual(
            2,
            runner.main(
                [
                    "check",
                    "tournament2",
                    "--lane-set",
                    "non_otc",
                    "--lane-set",
                    "otc",
                ]
            ),
        )
        self.assertEqual(
            2,
            runner.main(["check", "tournament2", "--lanes", "US2000_N,,AXY"]),
        )
        self.assertEqual(
            2,
            runner.main(
                ["check", "tournament2", "--lanes", "A,B,C,D,E,F,G,H,I,J,K"]
            ),
        )
        out = __import__("io").StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(out):
            code = runner.main(["check", "tournament3", "--lane-set", "otc"])
        self.assertEqual(0, code)
        text = out.getvalue()
        self.assertIn("lanes=7 collect_only_lanes=0 max_open_trades=7", text)
        self.assertIn("stake=5 stake_mode=dynamic", text)
        self.assertIn("live_pilot=True", text)
        self.assertIn("DOTUSD_OTC", text)
        # Other accounts remain fail-closed on a lane set they have no pinned
        # signal configuration for.
        self.assertEqual(2, runner.main(["check", "tournament2", "--lane-set", "otc"]))

    def test_runner_cli_exclude_validation_and_check(self) -> None:
        self.assertEqual(
            2,
            runner.main(
                ["check", "tournament2", "--exclude", "ETHUSD_OTC"]
            ),
        )
        self.assertEqual(
            2,
            runner.main(
                [
                    "check",
                    "tournament2",
                    "--lanes",
                    "DOTUSD_OTC",
                    "--exclude",
                    "DOTUSD_OTC",
                ]
            ),
        )
        otc_symbols = [
            "DOTUSD_OTC",
            "LTCUSD_OTC",
            "SOLUSD_OTC",
            "ETHUSD_OTC",
            "TRON_OTC",
            "XPTUSD_OTC",
            "COFFEE_OTC",
        ]
        bad_excludes = [
            [""],
            ["ETHUSD_OTC,ETHUSD_OTC"],
            ["GHOST"],
            ["US2000_N"],
            [",".join(otc_symbols)],
        ]
        for exclude_args in bad_excludes:
            with self.subTest(exclude_args=exclude_args):
                argv = ["check", "tournament3", "--lane-set", "otc"]
                for item in exclude_args:
                    argv.extend(["--exclude", item])
                self.assertEqual(2, runner.main(argv))
        out = __import__("io").StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(out):
            code = runner.main(
                [
                    "check",
                    "tournament3",
                    "--lane-set",
                    "otc",
                    "--exclude",
                    "ETHUSD_OTC",
                    "--exclude",
                    "XPTUSD_OTC,SOLUSD_OTC",
                ]
            )
        self.assertEqual(0, code)
        text = out.getvalue()
        self.assertIn("lanes=4 collect_only_lanes=0 max_open_trades=4", text)
        self.assertIn(
            "excluded lanes: ETHUSD_OTC, XPTUSD_OTC, SOLUSD_OTC", text
        )
        self.assertNotIn("lane ETHUSD_OTC:", text)

    def test_collector_only_runner_path_with_fake_client(self) -> None:
        path = _write_real_settings_copy(
            self.root, port=free_port(), account="tournament2"
        )
        excluded = ["US2000_N", "XAUUSD_op", "USOUSD_op"]
        settings = load_settings(
            path,
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
            exclude_lanes=excluded,
            enforce_lane_selection=True,
        )

        class FakeClient:
            async def connect(self):
                return None

            async def close(self):
                return None

            async def sync_time(self):
                return 0

            async def publish_system_status(self, payload):
                return 1

        class Feed:
            def __init__(self, settings, client, *, registry=None):
                self.symbol = settings.asset.symbol
                self.closed = False
                self._one = True

            def open(self):
                return None

            def close(self):
                self.closed = True

            @property
            def stats(self):
                return {"accepted": 1}

            async def next_tick(self):
                if self._one:
                    self._one = False
                    from engines.contracts import TickData

                    return TickData(
                        current_price=100.0,
                        previous_price=100.0,
                        timestamp_ms=int(time.time() * 1000),
                        asset=self.symbol,
                    )
                raise asyncio.CancelledError

        from unittest import mock

        with mock.patch.object(runner, "_build_client", return_value=FakeClient()):
            with mock.patch.object(runner, "BridgeFeed", Feed):
                code = asyncio.run(
                    runner._run_paper_async(settings, include_ticks=False)
                )
        self.assertEqual(0, code)
        run_dirs = list((self.root / "data" / "runs").iterdir())
        payload = json.loads((run_dirs[-1] / "run.json").read_text(encoding="utf-8"))
        self.assertTrue(payload["collector_only"])
        self.assertEqual([], payload["lanes"])
        expected_collectors = [
            "EU50_N",
            "FR40_N",
            "GER30_N",
            "UK100_N",
            "HK33_N",
            "AXY",
            "BTCUSD_op",
        ]
        self.assertEqual(
            expected_collectors,
            [item["symbol"] for item in payload["collectors"]],
        )
        self.assertEqual(expected_collectors, payload["lanes_selected"])
        self.assertEqual("non_otc", payload["lane_set_name"])
        self.assertEqual(excluded, payload["excluded_lanes"])
        self.assertEqual(0, payload["execution"]["max_open_trades"])


class MultiRunRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multiple_runs_same_port_and_account_stop_all(self) -> None:
        register_active_runner(
            self.settings,
            run_id="run-a",
            account="test",
            port=8768,
            pid=11,
            status="running",
            lane_set="non_otc",
            lane_set_path="config/lane_sets/non_otc.json",
            lane_set_sha256="abc",
            lane_selection_source="lane_set",
            excluded_lanes=["AXY"],
            lanes=["US2000_N", "XAUUSD_op"],
            trading_lanes=["US2000_N", "XAUUSD_op"],
            collect_only_lanes=[],
            configured_max_open_trades=3,
        )
        register_active_runner(
            self.settings,
            run_id="run-b",
            account="test",
            port=8768,
            pid=22,
            status="running",
            lane_set="otc",
            lane_selection_source="lane_set",
            lanes=["DOTUSD_OTC"],
            trading_lanes=[],
            collect_only_lanes=["DOTUSD_OTC"],
            configured_max_open_trades=3,
        )
        rows = list_active_runners(self.settings)
        self.assertEqual(["run-a", "run-b"], sorted(row["run_id"] for row in rows))
        self.assertEqual({"non_otc", "otc"}, {row["lane_set"] for row in rows})
        self.assertEqual(
            {"run-a": ["AXY"], "run-b": []},
            {
                row["run_id"]: row["excluded_lanes"]
                for row in rows
            },
        )
        unregister_active_runner(self.settings, port=8768, run_id="run-a")
        rows = list_active_runners(self.settings)
        self.assertEqual(["run-b"], [row["run_id"] for row in rows])

        from tools.runner import cli as runner_cli
        import contextlib
        import io
        from unittest import mock

        out = io.StringIO()
        with mock.patch.object(runner_cli, "ROOT", self.root), contextlib.redirect_stdout(out):
            code = runner_cli.main(["status"])
        self.assertEqual(0, code)
        self.assertIn("run-b", out.getvalue())
        self.assertIn("otc", out.getvalue())
        # Register a second runner to verify stop reports every run.
        register_active_runner(
            self.settings,
            run_id="run-a",
            account="test",
            port=8768,
            pid=11,
            status="running",
            lane_set="non_otc",
        )
        out = io.StringIO()
        with mock.patch.object(runner_cli, "ROOT", self.root), contextlib.redirect_stdout(out):
            code = runner_cli.main(["stop", "test"])
        self.assertEqual(0, code)
        self.assertIn("2 runner(s)", out.getvalue())
        _global, account_marker = stop_paths(self.settings, "test")
        self.assertTrue(account_marker.is_file())


class AccountCoordinatorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self, *, port: int | None = None):
        port = port or free_port()
        path = _write_real_settings_copy(
            self.root, port=port, account="tournament2"
        )
        return load_settings(path, account="tournament2", repo_root=ROOT)

    async def test_shared_exposure_locks_and_duplicate_settlement(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        first = await coordinator.admit_order(
            run_id="r1", symbol="US2000_N", stake=3, direction="CALL", mode="live"
        )
        second = await coordinator.admit_order(
            run_id="r2", symbol="XAUUSD_op", stake=3, direction="PUT", mode="live"
        )
        third = await coordinator.admit_order(
            run_id="r2", symbol="USOUSD_op", stake=3, direction="CALL", mode="live"
        )
        self.assertTrue(first["allowed"])
        self.assertTrue(second["allowed"])
        self.assertTrue(third["allowed"])
        # Same asset cannot stack even across runner processes.
        same = await coordinator.admit_order(
            run_id="r1", symbol="US2000_N", stake=3, direction="CALL", mode="live"
        )
        self.assertFalse(same["allowed"])
        self.assertEqual("open_trade", same["reason"])
        # Account cap 3 is shared across both runners.
        fourth = await coordinator.admit_order(
            run_id="r3", symbol="AXY", stake=3, direction="CALL", mode="live"
        )
        self.assertFalse(fourth["allowed"])
        self.assertEqual("account_open_trade", fourth["reason"])
        # Cancel frees the slot.
        await coordinator.cancel_order(third["token"])
        fourth = await coordinator.admit_order(
            run_id="r3", symbol="AXY", stake=3, direction="CALL", mode="live"
        )
        self.assertTrue(fourth["allowed"])
        await coordinator.confirm_order(
            first["token"],
            {
                "symbol": "US2000_N",
                "trade_id": "trade-1",
                "option_id": 1001,
                "direction": "CALL",
                "stake": 3.0,
            },
        )
        settled = await coordinator.settle_order(
            first["token"],
            {
                "symbol": "US2000_N",
                "trade_id": "trade-1",
                "option_id": 1001,
                "outcome": "win",
                "profit": 2.58,
                "stake": 3.0,
                "at": time.time(),
            },
        )
        self.assertTrue(settled["ok"])
        self.assertEqual(0, settled["open_trades"])
        duplicate = await coordinator.settle_order(
            first["token"],
            {"symbol": "US2000_N", "outcome": "win", "profit": 2.58},
        )
        self.assertTrue(duplicate.get("duplicate"))
        snapshot = await coordinator.snapshot()
        # second and fourth remain pending; first was settled, third cancelled
        self.assertEqual(2, snapshot["open_trades"] + snapshot["pending_orders"])

    async def test_account_martingale_state_resets_on_startup_and_tracks_loss(self) -> None:
        settings = self._settings()
        state_path = self.root / "data" / "trade" / "martingale-state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "states": {
                        "live:tournament2:ACCOUNT": {
                            "level": 3,
                            "consecutive_losses": 2,
                            "max_level": 4,
                            "busts": 0,
                            "last_outcome": "loss",
                            "recovered_streaks": 0,
                            "halted": False,
                            "halt_reason": None,
                            "halt_scope": "lane",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        # Seed an existing live day ledger: coordinator must fold, not reset.
        ledger_dir = self.root / "data" / "trade" / "tournament2-ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        from engines.execution.live_ledger import utc_day

        day = utc_day()
        ledger_path = ledger_dir / f"{day}.json"
        ledger_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "day": day,
                    "trades": 5,
                    "wins": 3,
                    "losses": 2,
                    "draws": 0,
                    "net_pnl": 1.0,
                    "stake": 3.0,
                    "by_asset": {},
                }
            ),
            encoding="utf-8",
        )
        coordinator = AccountCoordinator(settings)
        # Persisted level 3 from a previous run must not carry over.
        state = await coordinator.risk_state("US2000_N")
        self.assertEqual(1, state["current_level"])
        self.assertEqual(3.0, state["current_amount"])
        self.assertEqual(0, state["consecutive_losses"])
        persisted_after_start = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertNotIn("live:tournament2:ACCOUNT", persisted_after_start.get("states", {}))
        # A loss on the first ladder trade advances to level 2 (7.0).
        admit = await coordinator.admit_order(
            run_id="r1", symbol="XAUUSD_op", stake=3, direction="CALL", mode="live"
        )
        self.assertTrue(admit["allowed"])
        self.assertEqual(3.0, admit["stake"])
        self.assertEqual(1, admit["level"])
        token = admit["token"]
        await coordinator.confirm_order(
            token, {"symbol": "XAUUSD_op", "trade_id": "t2", "option_id": 2, "stake": 3}
        )
        loss = await coordinator.settle_order(
            token,
            {
                "symbol": "XAUUSD_op",
                "trade_id": "t2",
                "option_id": 2,
                "outcome": "loss",
                "profit": -3.0,
                "stake": 3.0,
                "at": time.time(),
            },
        )
        self.assertEqual("level_up", loss["policy_outcome"])
        self.assertEqual(2, loss["state"]["current_level"])
        self.assertEqual(7.0, loss["state"]["current_amount"])
        other = await coordinator.risk_state("USOUSD_op")
        self.assertEqual(2, other["current_level"])
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        self.assertEqual(6, ledger["trades"])
        self.assertEqual(3, ledger["losses"])
        persisted = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(2, persisted["states"]["live:tournament2:ACCOUNT"]["level"])

    async def test_start_run_clears_stale_halt_and_session_counters(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        await coordinator.halt(
            "settlement_timeout",
            scope="account",
            source="runner_guard",
            run_id="old-run",
        )
        coordinator.guard.settled_trades = 23
        coordinator.guard.net_pnl = -1.02
        await coordinator.halt("lane_timeout", scope="lane", symbol="XAUUSD_op", run_id="old-run")
        snapshot = await coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        self.assertEqual("settlement_timeout", snapshot["halt_reason"])
        self.assertEqual("account", snapshot["halt_scope"])
        self.assertEqual("runner_guard", snapshot["halt_source"])
        self.assertEqual("old-run", snapshot["halted_by_run_id"])
        self.assertIn("XAUUSD_op", snapshot["lane_halts"])

        result = await coordinator.start_run(run_id="new-run")
        self.assertTrue(result["ok"])
        self.assertTrue(result["cleared"])
        self.assertFalse(result["halted"])
        self.assertEqual("settlement_timeout", result["previous_halt_reason"])
        self.assertEqual("old-run", result["previous_halted_by_run_id"])
        snapshot = await coordinator.snapshot()
        self.assertFalse(snapshot["halted"])
        self.assertIsNone(snapshot["halt_reason"])
        self.assertIsNone(snapshot["halt_scope"])
        self.assertIsNone(snapshot["halt_source"])
        self.assertIsNone(snapshot["halted_by_run_id"])
        self.assertEqual("new-run", snapshot["active_run_id"])
        self.assertEqual({}, snapshot["lane_halts"])
        self.assertEqual(0, snapshot["halts"]["settled_trades"])
        self.assertEqual(0.0, snapshot["halts"]["net_pnl"])
        admitted = await coordinator.admit_order(
            run_id="new-run",
            symbol="US2000_N",
            stake=3,
            direction="CALL",
            mode="live",
        )
        self.assertTrue(admitted["allowed"])

    async def test_start_run_refuses_to_clear_with_pending_order(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        admitted = await coordinator.admit_order(
            run_id="old-run",
            symbol="US2000_N",
            stake=3,
            direction="CALL",
            mode="live",
        )
        self.assertTrue(admitted["allowed"])
        await coordinator.halt(
            "settlement_timeout",
            source="runner_guard",
            run_id="old-run",
        )
        result = await coordinator.start_run(run_id="new-run")
        self.assertFalse(result["cleared"])
        self.assertEqual("coordinator_has_open_orders", result["refused"])
        self.assertTrue(result["halted"])
        snapshot = await coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        self.assertEqual(1, snapshot["pending_orders"])

    async def test_start_run_refuses_to_clear_with_other_runner(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        started = await coordinator.start_run(run_id="old-run")
        self.assertTrue(started["ok"])
        await coordinator.halt(
            "settlement_timeout",
            source="runner_guard",
            run_id="old-run",
        )
        result = await coordinator.start_run(
            run_id="new-run", other_active_runs=["old-run"]
        )
        self.assertFalse(result["cleared"])
        self.assertEqual("other_active_runners", result["refused"])
        self.assertTrue(result["halted"])
        self.assertEqual(["old-run"], result["other_active_runs"])
        snapshot = await coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        self.assertEqual("old-run", snapshot["active_run_id"])

    async def test_start_run_same_run_keeps_current_halt(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        await coordinator.start_run(run_id="r1")
        await coordinator.halt(
            "settlement_timeout",
            source="runner_guard",
            run_id="r1",
        )
        result = await coordinator.start_run(run_id="r1")
        self.assertFalse(result["cleared"])
        self.assertEqual("run_already_active", result["refused"])
        self.assertTrue(result["halted"])
        snapshot = await coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        self.assertEqual("r1", snapshot["halted_by_run_id"])

    async def test_start_run_rechecks_kill_switch_after_clearing(self) -> None:
        settings = self._settings()
        kill_path = Path(settings.execution.kill_switch_path)
        kill_path.parent.mkdir(parents=True, exist_ok=True)
        kill_path.write_text("halt\n", encoding="utf-8")
        coordinator = AccountCoordinator(settings)
        await coordinator.halt(
            "settlement_timeout",
            source="runner_guard",
            run_id="old-run",
        )
        result = await coordinator.start_run(run_id="new-run")
        self.assertTrue(result["cleared"])
        self.assertTrue(result["halted"])
        self.assertEqual("kill_switch", result["halt_reason"])
        self.assertEqual("new-run", result["halted_by_run_id"])
        snapshot = await coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        self.assertEqual("kill_switch", snapshot["halt_reason"])
        self.assertEqual("kill_switch", snapshot["halt_source"])
        self.assertEqual("new-run", snapshot["halted_by_run_id"])
        denied = await coordinator.admit_order(
            run_id="new-run",
            symbol="US2000_N",
            stake=3,
            direction="CALL",
            mode="live",
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual("kill_switch", denied["reason"])

    async def test_kill_switch_halts_and_blocks_all_lanes(self) -> None:
        settings = self._settings()
        kill_path = self.root / "data" / "trade" / "KILL"
        kill_path.parent.mkdir(parents=True, exist_ok=True)
        kill_path.write_text("halt\n", encoding="utf-8")
        coordinator = AccountCoordinator(settings)
        denied = await coordinator.admit_order(
            run_id="r1", symbol="US2000_N", stake=3, direction="CALL", mode="live"
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual("kill_switch", denied["reason"])
        denied2 = await coordinator.admit_order(
            run_id="r2", symbol="XAUUSD_op", stake=3, direction="CALL", mode="live"
        )
        self.assertFalse(denied2["allowed"])
        self.assertIn("kill_switch", str(denied2["reason"]))
        snap = await coordinator.snapshot()
        self.assertTrue(snap["halted"])
        journal = await coordinator.journal("intent", {"request_id": 1})
        self.assertTrue(journal["ok"])
        path = Path(journal["path"])
        self.assertTrue(path.is_file())

    async def test_journal_written_by_coordinator(self) -> None:
        settings = self._settings()
        coordinator = AccountCoordinator(settings)
        result = await coordinator.journal("intent", {"request_id": 42, "active_id": 1473})
        self.assertTrue(result["ok"])
        path = Path(result["path"])
        self.assertTrue(path.is_file())
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(42, lines[-1]["request_id"])

    async def test_reconfigure_switches_martingale_to_dynamic_when_flat(self) -> None:
        port = free_port()
        path = _write_real_settings_copy(
            self.root, port=port, account="tournament2"
        )
        coordinator = AccountCoordinator(
            load_settings(path, account="tournament2", repo_root=ROOT)
        )
        first = await coordinator.admit_order(
            run_id="r1",
            symbol="US2000_N",
            stake=3.0,
            direction="CALL",
            mode="martingale",
        )
        self.assertTrue(first["allowed"])
        self.assertEqual("ladder", first["kind"])
        self.assertEqual(3.0, first["stake"])
        # Reconfigure must fail closed while an order is pending/open.
        blocked_settings = load_settings(path, account="tournament2", repo_root=ROOT)
        blocked = await coordinator.reconfigure(blocked_settings)
        self.assertFalse(blocked["ok"])
        self.assertEqual("coordinator_has_open_orders", blocked["error"])
        await coordinator.confirm_order(
            first["token"],
            symbol="US2000_N",
            trade_id="t1",
            option_id=9001,
            direction="CALL",
            stake=3.0,
        )
        loss = await coordinator.settle_order(
            first["token"],
            symbol="US2000_N",
            trade_id="t1",
            option_id=9001,
            outcome="loss",
            profit=-3.0,
            stake=3.0,
            at=time.time(),
        )
        self.assertEqual("level_up", loss["policy_outcome"])
        self.assertEqual(2, loss["state"]["current_level"])
        # Edit the copied settings: martingale off, dynamic sizing on.
        payload = json.loads(path.read_text(encoding="utf-8"))
        account = payload["accounts"]["tournament2"]
        account["stake_mode"] = "dynamic"
        account["dynamic_stake"] = {
            "enabled": True,
            "max_multiplier": 2.0,
            "max_stake": 6.0,
            "max_stake_pct_balance": 0.0,
            "stake_step": 0.01,
        }
        account["martingale"]["enabled"] = False
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        new_settings = load_settings(path, account="tournament2", repo_root=ROOT)
        reconfigured = await coordinator.reconfigure(new_settings)
        self.assertTrue(reconfigured["ok"])
        self.assertTrue(reconfigured["reconfigured"])
        self.assertFalse(reconfigured["martingale_enabled"])
        self.assertEqual("dynamic", reconfigured["stake_mode"])
        admit = await coordinator.admit_order(
            run_id="r2",
            symbol="XAUUSD_op",
            stake=4.5,
            direction="PUT",
            mode="dynamic",
        )
        self.assertTrue(admit["allowed"])
        self.assertEqual("standard", admit["kind"])
        self.assertFalse(admit["ladder_eligible"])
        self.assertEqual(4.5, admit["stake"])
        self.assertEqual(1, admit["level"])
        risk = await coordinator.risk_state("XAUUSD_op")
        self.assertEqual("dynamic", risk["stake_mode"])
        self.assertEqual(3.0, risk["base_stake"])


class DaemonIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.port = free_port()
        path = _write_real_settings_copy(
            self.root, port=self.port, account="tournament2"
        )
        self.settings = load_settings(path, account="tournament2", repo_root=ROOT)
        self.service = BridgeDaemonService(self.settings, port=self.port)
        self.stop = asyncio.Event()
        self.service_task = asyncio.create_task(
            self.service.run(stop_event=self.stop)
        )
        for _ in range(100):
            if self.service.daemon.clients or True:
                if (self.root / "data" / "trade" / "daemons" / f"{self.port}.json").is_file():
                    break
            await asyncio.sleep(0.05)

    async def asyncTearDown(self) -> None:
        self.stop.set()
        try:
            await asyncio.wait_for(self.service_task, timeout=5)
        except Exception:
            self.service_task.cancel()
            try:
                await self.service_task
            except Exception:
                pass
        self._tmp.cleanup()

    async def _extension(self) -> Any:
        return await websockets.connect(f"ws://127.0.0.1:{self.port}")

    @staticmethod
    def _tick_frame(active_id: int, price: float, at_ns: int) -> str:
        return json.dumps(
            {
                "source": "IQ_CAPTURE",
                "direction": "in",
                "t": "x",
                "payload": json.dumps(
                    {
                        "name": "candle-generated",
                        "msg": {
                            "active_id": int(active_id),
                            "close": float(price),
                            "at": int(at_ns),
                        },
                    }
                ),
            }
        )

    async def test_collection_all_catalog_assets_dedupe_and_subscription_filter(
        self,
    ) -> None:
        ext = await self._extension()
        # Frame for US2000_N (1473) and DOTUSD_OTC (2149): daemon collects all
        # configured catalog assets even with no runner subscribed to them.
        now_ns = int(time.time() * 1e9)
        await ext.send(self._tick_frame(1473, 101.0, now_ns))
        await ext.send(self._tick_frame(1473, 101.0, now_ns))  # duplicate at
        await ext.send(self._tick_frame(2149, 0.123, now_ns + 1_000_000))
        await asyncio.sleep(0.3)
        status = self.service.collector.status()
        rows = {row["symbol"]: row for row in status["collectors"]}
        self.assertEqual(17, len(rows))
        self.assertEqual(1, rows["US2000_N"]["written"])
        self.assertEqual(1, rows["US2000_N"]["duplicate"])
        self.assertEqual(1, rows["DOTUSD_OTC"]["written"])
        day = time.strftime("%Y-%m-%d", time.gmtime())
        for symbol in ("US2000_N", "DOTUSD_OTC"):
            csv = self.root / "data" / "ticks" / symbol / f"{day}.csv"
            self.assertTrue(csv.is_file(), csv)
            text = csv.read_text(encoding="utf-8")
            self.assertIn("received_at_ms,price,bid,ask,sequence,provenance", text)
            self.assertIn(",live", text)
            self.assertEqual(1, len(text.strip().splitlines()) - 1)
        # Runner subscription is active_id only: US2000_N ticks arrive, DOTUSD_OTC
        # ticks are filtered out.
        client = RunnerBridgeClient(
            port=self.port,
            run_id="run-non-otc",
            subscriptions={1473},
            all_frames=False,
        )
        await client.connect(timeout=5)
        await ext.send(self._tick_frame(1473, 102.0, time.time_ns()))
        await ext.send(self._tick_frame(2149, 0.2, time.time_ns() + 10))
        await asyncio.sleep(0.3)
        active_ids = [
            int(frame["msg"]["active_id"])
            for _direction, frame in client.parsed_frames()
            if isinstance(frame, dict) and isinstance(frame.get("msg"), dict)
            and "active_id" in frame["msg"]
        ]
        self.assertIn(1473, active_ids)
        self.assertNotIn(2149, active_ids)
        await client.close()
        await ext.close()

    async def test_command_routing_to_single_owning_tab(self) -> None:
        us = await self._extension()
        otc = await self._extension()
        now_ns = time.time_ns()
        await us.send(self._tick_frame(1473, 101.0, now_ns))
        await otc.send(self._tick_frame(2149, 0.123, now_ns))
        await asyncio.sleep(0.2)
        client = RunnerBridgeClient(
            port=self.port, run_id="route", subscriptions={1473}, all_frames=False
        )
        await client.connect(timeout=5)
        sent = await client.send_frame({"name": "get-balances"}, active_id=1473)
        self.assertEqual(1, sent)

        async def collect_for(websocket, timeout):
            found = []
            deadline = time.time() + timeout
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    found.append(
                        await asyncio.wait_for(websocket.recv(), timeout=remaining)
                    )
                except asyncio.TimeoutError:
                    break
            return found

        us_messages = await collect_for(us, 0.6)
        self.assertTrue(any("get-balances" in item for item in us_messages))
        # otc tab must not receive the command for the US 2000 chart; daemon
        # status heartbeats are fine.
        otc_messages = await collect_for(otc, 0.3)
        self.assertFalse(any("get-balances" in item for item in otc_messages))
        await client.close()
        await us.close()
        await otc.close()

    async def test_daemon_only_heartbeat_with_no_runner_keeps_collection(self) -> None:
        ext = await self._extension()
        payload = None
        for _ in range(20):
            try:
                raw = await asyncio.wait_for(ext.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                break
            data = json.loads(raw)
            if data.get("source") == "IQ_SYSTEM_STATUS":
                status = data.get("status") or {}
                if status.get("daemon_only"):
                    payload = status
                    break
        self.assertIsNotNone(payload)
        self.assertEqual(0, payload["runner_count"])
        self.assertIsNotNone(payload["daemon_collection"])
        self.assertIn("written", payload["daemon_collection"])
        await ext.close()

    async def test_coordinator_over_runner_protocol_and_status_aggregation(
        self,
    ) -> None:
        ext = await self._extension()
        client_a = RunnerBridgeClient(
            port=self.port, run_id="run-a", subscriptions={1473}, all_frames=False
        )
        client_b = RunnerBridgeClient(
            port=self.port, run_id="run-b", subscriptions={2149}, all_frames=False
        )
        await client_a.connect(timeout=5)
        await client_b.connect(timeout=5)
        self.assertTrue(client_a.coordinator_available)
        self.assertTrue(client_b.coordinator_available)
        admit = await client_a.coordinator.admit_order(
            run_id="run-a",
            symbol="US2000_N",
            stake=3.0,
            direction="CALL",
            mode="live",
        )
        self.assertTrue(admit["allowed"])
        token = admit["token"]
        confirm = await client_a.coordinator.confirm_order(
            token,
            symbol="US2000_N",
            trade_id="t1",
            option_id=777,
            direction="CALL",
            stake=3.0,
        )
        self.assertTrue(confirm["ok"])
        # Second runner sees the asset slot occupied.
        denied = await client_b.coordinator.admit_order(
            run_id="run-b",
            symbol="US2000_N",
            stake=3.0,
            direction="PUT",
            mode="live",
        )
        self.assertFalse(denied["allowed"])
        self.assertEqual("open_trade", denied["reason"])
        settle = await client_a.coordinator.settle_order(
            token,
            symbol="US2000_N",
            trade_id="t1",
            option_id=777,
            outcome="loss",
            profit=-3.0,
            stake=3.0,
            at=time.time(),
        )
        self.assertTrue(settle["ok"])
        risk_b = await client_b.coordinator.risk_state("US2000_N")
        self.assertEqual(2, risk_b["current_level"])
        # Publish two runner statuses and verify combined multi-run document.
        await client_a.publish_status(
            {
                "run_id": "run-a",
                "status": "running",
                "lanes_selected": ["US2000_N", "DOTUSD_OTC"],
                "lanes": [{"symbol": "US2000_N"}],
                "collectors": [{"symbol": "DOTUSD_OTC"}],
                "lane_set_name": "non_otc",
                "excluded_lanes": ["AXY"],
                "halted": False,
            }
        )
        await client_b.publish_status(
            {
                "run_id": "run-b",
                "status": "running",
                "lanes_selected": ["DOTUSD_OTC"],
                "lanes": [],
                "collectors": [{"symbol": "DOTUSD_OTC"}],
                "lane_set_name": "otc",
                "halted": False,
            }
        )
        message = None
        for _ in range(10):
            try:
                raw = await asyncio.wait_for(ext.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                break
            data = json.loads(raw)
            if data.get("source") == "IQ_SYSTEM_STATUS":
                message = data.get("status")
                if message and message.get("runner_count") == 2:
                    break
        self.assertIsNotNone(message)
        self.assertEqual(2, message["runner_count"])
        self.assertEqual({"non_otc", "otc"}, set(message["lane_sets"]))
        self.assertEqual(2, len(message["runner_runs"]))
        self.assertEqual(
            {"run-a": ["AXY"], "run-b": []},
            {
                row["run_id"]: row["excluded_lanes"]
                for row in message["runner_runs"]
            },
        )
        self.assertIsNotNone(message.get("daemon_collection"))
        self.assertIn("coordinator", message["daemon"])
        # Account stop over extension control broadcasts to all runners and
        # writes the account stop marker.
        await ext.send(json.dumps({"source": "IQ_CONTROL", "action": "stop"}))
        await asyncio.sleep(0.2)
        self.assertEqual("stop", client_a.take_control())
        self.assertEqual("stop", client_b.take_control())
        _global, account_marker = stop_paths(self.settings, "tournament2")
        self.assertTrue(account_marker.is_file())
        await client_a.close()
        await client_b.close()
        await ext.close()

    async def test_runner_configure_reloads_changed_settings_in_running_daemon(
        self,
    ) -> None:
        ext = await self._extension()
        client = RunnerBridgeClient(
            port=self.port, run_id="run-cfg", subscriptions={1473}, all_frames=False
        )
        await client.connect(timeout=5)
        self.assertTrue(client.coordinator_available)
        self.assertTrue(self.service.coordinator.martingale_enabled)
        path = Path(self.settings.source_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        account = payload["accounts"]["tournament2"]
        account["stake_mode"] = "dynamic"
        account["dynamic_stake"] = {
            "enabled": True,
            "max_multiplier": 2.0,
            "max_stake": 6.0,
            "max_stake_pct_balance": 0.0,
            "stake_step": 0.01,
        }
        account["martingale"]["enabled"] = False
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        new_settings = load_settings(
            path,
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
            enforce_lane_selection=True,
        )
        configured = await client.coordinator.configure(
            settings_path=str(path),
            settings_hash=new_settings.settings_hash(),
            account_settings_hash=new_settings.account_settings_hash(),
        )
        self.assertIsNotNone(configured)
        self.assertTrue(configured["ok"])
        self.assertTrue(configured["reconfigured"])
        self.assertEqual(
            new_settings.account_settings_hash(),
            configured["account_settings_hash"],
        )
        self.assertFalse(self.service.coordinator.martingale_enabled)
        self.assertEqual(
            "dynamic", self.service.coordinator.settings.execution.stake_mode
        )
        admit = await client.coordinator.admit_order(
            run_id="run-cfg",
            symbol="US2000_N",
            stake=4.0,
            direction="CALL",
            mode="dynamic",
        )
        self.assertTrue(admit["allowed"])
        self.assertEqual("standard", admit["kind"])
        self.assertFalse(admit["ladder_eligible"])
        self.assertEqual(4.0, admit["stake"])
        self.assertEqual(1, admit["level"])
        await client.close()
        await ext.close()

    async def test_daemon_start_run_clears_stale_coordinator_halt(self) -> None:
        ext = await self._extension()
        await self.service.coordinator.halt(
            "settlement_timeout",
            scope="account",
            source="runner_guard",
            run_id="old-run",
        )
        client = RunnerBridgeClient(
            port=self.port,
            run_id="new-run",
            subscriptions={1473},
            all_frames=False,
        )
        await client.connect(timeout=5)
        self.assertIsNotNone(client.coordinator)
        started = await client.coordinator.start_run(run_id="new-run")
        self.assertIsNotNone(started)
        assert started is not None
        self.assertTrue(started["ok"])
        self.assertTrue(started["cleared"])
        self.assertFalse(started["halted"])
        snapshot = await self.service.coordinator.snapshot()
        self.assertFalse(snapshot["halted"])
        self.assertEqual("new-run", snapshot["active_run_id"])
        admitted = await client.coordinator.admit_order(
            run_id="new-run",
            symbol="US2000_N",
            stake=3,
            direction="CALL",
            mode="live",
        )
        self.assertIsNotNone(admitted)
        assert admitted is not None
        self.assertTrue(admitted["allowed"])
        await client.close()
        await ext.close()

    async def test_daemon_start_run_refuses_when_other_runner_active(self) -> None:
        ext = await self._extension()
        client_a = RunnerBridgeClient(
            port=self.port,
            run_id="run-a",
            subscriptions={1473},
            all_frames=False,
        )
        client_b = RunnerBridgeClient(
            port=self.port,
            run_id="run-b",
            subscriptions={1474},
            all_frames=False,
        )
        await client_a.connect(timeout=5)
        await client_b.connect(timeout=5)
        await self.service.coordinator.halt(
            "settlement_timeout",
            scope="account",
            source="runner_guard",
            run_id="run-a",
        )
        started = await client_b.coordinator.start_run(run_id="run-b")
        self.assertIsNotNone(started)
        assert started is not None
        self.assertTrue(started["ok"])
        self.assertFalse(started["cleared"])
        self.assertEqual("other_active_runners", started["refused"])
        self.assertEqual(["run-a"], started["other_active_runs"])
        snapshot = await self.service.coordinator.snapshot()
        self.assertTrue(snapshot["halted"])
        await client_a.close()
        await client_b.close()
        await ext.close()

    async def test_runner_configure_allows_lane_selected_settings(self) -> None:
        ext = await self._extension()
        client = RunnerBridgeClient(
            port=self.port, run_id="run-lane-select", subscriptions={1473}, all_frames=False
        )
        await client.connect(timeout=5)
        selected = load_settings(
            self.settings.source_path,
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
            enforce_lane_selection=True,
        )
        self.assertNotEqual(selected.settings_hash(), self.service._settings_hash)
        self.assertEqual(
            selected.account_settings_hash(),
            self.service._account_settings_hash,
        )
        generation_before = self.service.coordinator.account_generation
        configured = await client.coordinator.configure(
            settings_path=str(self.settings.source_path),
            settings_hash=selected.settings_hash(),
            account_settings_hash=selected.account_settings_hash(),
        )
        self.assertIsNotNone(configured)
        self.assertTrue(configured["ok"])
        self.assertFalse(configured["reconfigured"])
        self.assertEqual(
            selected.account_settings_hash(),
            configured["account_settings_hash"],
        )
        self.assertEqual(
            generation_before, self.service.coordinator.account_generation
        )
        # A mismatched account hash still fails closed when the file changed
        # between the runner load and the daemon reload.
        stale = await client.coordinator.configure(
            settings_path=str(self.settings.source_path),
            settings_hash=selected.settings_hash(),
            account_settings_hash="not-the-current-account-hash",
        )
        self.assertIsNotNone(stale)
        self.assertFalse(stale["ok"])
        self.assertIn("settings_hash_mismatch", str(stale["error"]))
        await client.close()
        await ext.close()

    async def test_asset_collection_lease_standby_and_takeover(self) -> None:
        from engines.runtime.daemon_service import AssetCollectionLease

        lease_a = AssetCollectionLease(
            self.settings,
            daemon_id="daemon-a",
            account="tournament2",
            port=self.port,
        )
        lease_b = AssetCollectionLease(
            self.settings,
            daemon_id="daemon-b",
            account="other",
            port=9999,
        )
        self.assertTrue(lease_a.claim("US2000_N", active_id=1473, now=100.0))
        self.assertFalse(lease_b.claim("US2000_N", active_id=1473, now=101.0))
        # Once A stops sending frames, B takes over after stale window.
        self.assertTrue(lease_b.claim("US2000_N", active_id=1473, now=120.0))
        lease_b.release_all()
        lease_a.release_all()



    async def test_history_daemon_capture_client_receives_frames(self) -> None:
        from tools.history_data.capture import CaptureWriter, DaemonCaptureServer

        writer = CaptureWriter(root=self.root / "data" / "capture", session_id="s1")
        server = DaemonCaptureServer(
            self.settings,
            "127.0.0.1",
            self.port,
            writer,
            run_id="history-test",
        )
        task = asyncio.create_task(server.serve())
        ext = await self._extension()
        await asyncio.sleep(0.8)
        await ext.send(self._tick_frame(1473, 103.0, time.time_ns()))
        await asyncio.sleep(0.3)
        self.assertGreater(int(writer.frames), 0)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        writer.close()
        await ext.close()

    def test_runner_build_client_is_daemon_with_active_id_subscriptions(self) -> None:
        from engines.market.assets import AssetRegistry, default_registry_path

        path = _write_real_settings_copy(
            self.root, port=free_port(), account="tournament2"
        )
        settings = load_settings(
            path,
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
            enforce_lane_selection=True,
        )
        registry = AssetRegistry.load(default_registry_path(ROOT))
        client = runner._build_client(settings, registry, run_id="run-x")
        self.assertTrue(client.daemon_mode)
        self.assertFalse(client.bridge.all_frames)
        expected = {
            1480,
            1479,
            1478,
            1475,
            1477,
            1473,
            1912,
            1914,
            2335,
            1916,
        }
        self.assertEqual(expected, client.bridge.subscriptions)
        self.assertIsNotNone(client.limits)


class BlitzCoordinatorIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_blitz_engine_uses_coordinator_for_admission_and_settlement(
        self,
    ) -> None:
        import tempfile

        from engines.contracts import RuntimeState
        from engines.execution.blitz import BlitzExecutionEngine
        from tests.paper_helpers import make_signal, write_settings
        from tests.test_execution_blitz import (
            FakeBrokerClient,
            make_order,
            make_settlement,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = write_settings(
                root,
                mode="demo",
                payout=None,
                active_id=2148,
                engine="cycle_driven",
            )

            class FakeCoordinator:
                def __init__(self) -> None:
                    self.calls: list[tuple[str, dict]] = []
                    self.state = {
                        "level": 1,
                        "current_level": 1,
                        "current_amount": 1.0,
                        "consecutive_losses": 0,
                        "halted": False,
                        "account_halted": False,
                        "lane_halted": False,
                        "kill_switch": False,
                        "halt_reason": None,
                        "halt_scope": None,
                    }

                async def risk_state(self, symbol):
                    return dict(self.state)

                async def admit_order(self, **kw):
                    self.calls.append(("admit", kw))
                    return {
                        "ok": True,
                        "allowed": True,
                        "token": "tok-1",
                        "reason": "ok",
                        "state": dict(self.state),
                    }

                async def confirm_order(self, token, **kw):
                    self.calls.append(("confirm", {"token": token, **kw}))
                    return {"ok": True, "token": token, "state": dict(self.state)}

                async def settle_order(self, token, **kw):
                    self.calls.append(("settle", {"token": token, **kw}))
                    return {
                        "ok": True,
                        "token": token,
                        "state": dict(self.state),
                        "policy_outcome": "unchanged",
                        "halt_scope": "lane",
                    }

                async def cancel_order(self, token):
                    self.calls.append(("cancel", {"token": token}))
                    return {"ok": True, "cancelled": True}

                async def halt(self, reason, **_kw):
                    self.calls.append(("halt", {"reason": reason}))
                    return {"ok": True}

            client = FakeBrokerClient(
                order=make_order(), settlement=make_settlement()
            )
            coordinator = FakeCoordinator()
            client.coordinator = coordinator  # type: ignore[attr-defined]
            state = RuntimeState(
                asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
            )
            engine = BlitzExecutionEngine(
                settings,
                client,
                state,
                active_id=2148,
                run_id="r",
            )
            await engine.start()
            trade = await engine.on_signal(
                make_signal(signal_expires_at=10_000.0), 100.0, 100.0
            )
            self.assertIsNotNone(trade)
            await engine._settle_task
            names = [name for name, _ in coordinator.calls]
            self.assertEqual(["admit", "confirm", "settle"], names)
            self.assertEqual("US2000_N" if False else "BTCUSD_otc", coordinator.calls[0][1]["symbol"])
            await engine.on_tick(160.0, 101.0)

    async def test_blitz_engine_cancels_coordinator_claim_on_rejection(self) -> None:
        import tempfile

        from engines.contracts import RuntimeState
        from engines.execution.blitz import BlitzExecutionEngine
        from iqoption_api import Rejected
        from tests.paper_helpers import make_signal, write_settings
        from tests.test_execution_blitz import FakeBrokerClient, make_order

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = write_settings(
                root,
                mode="demo",
                payout=None,
                active_id=2148,
                engine="cycle_driven",
            )

            class FakeCoordinator:
                def __init__(self) -> None:
                    self.cancelled: list[str] = []

                async def risk_state(self, symbol):
                    return {"current_level": 1, "current_amount": 1.0, "halted": False}

                async def admit_order(self, **kw):
                    return {"ok": True, "allowed": True, "token": "tok-2"}

                async def confirm_order(self, token, **kw):
                    return {"ok": True}

                async def cancel_order(self, token):
                    self.cancelled.append(token)
                    return {"ok": True}

                async def halt(self, reason, **_kw):
                    return {"ok": True}

            client = FakeBrokerClient(
                order=make_order(), buy_error=Rejected("refused")
            )
            coordinator = FakeCoordinator()
            client.coordinator = coordinator  # type: ignore[attr-defined]
            state = RuntimeState(
                asset="BTCUSD_otc", is_running=True, run_id="r", run_source="paper"
            )
            engine = BlitzExecutionEngine(
                settings, client, state, active_id=2148, run_id="r"
            )
            await engine.start()
            trade = await engine.on_signal(
                make_signal(signal_expires_at=10_000.0), 100.0, 100.0
            )
            self.assertIsNone(trade)
            self.assertEqual(["tok-2"], coordinator.cancelled)



class AutoStartDaemonTest(unittest.TestCase):
    def test_ensure_daemon_and_explicit_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = free_port()
            path = _write_real_settings_copy(
                root, port=port, account="tournament2"
            )
            settings = load_settings(path, account="tournament2", repo_root=ROOT)
            try:
                row = ensure_daemon(settings, timeout=15)
                self.assertEqual(port, int(row["port"]))
                self.assertEqual("tournament2", row["account"])
                self.assertEqual(1, len(list_daemons(settings)))
                stopped = stop_daemons(settings, account="tournament2", timeout=10)
                self.assertTrue(stopped and stopped[0]["stopped"])
                self.assertEqual([], list_daemons(settings))
            finally:
                stop_daemons(settings, timeout=5)


if __name__ == "__main__":
    unittest.main()
