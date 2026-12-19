"""Price-only v4 runtime wiring tests (demo watch mode + execution path)."""

from __future__ import annotations

import asyncio
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import runner
from engines.contracts import RuntimeState, TickData
from engines.signal.lane import build_lane
from engines.signal.price_v4 import (
    PRICE_V4_ENGINE,
    PRICE_V4_MIN_BARS,
    PriceV4Calibration,
)
from settings import SettingsError, load_settings
from tests.test_execution_blitz import (
    FakeBrokerClient,
    make_order,
    make_settlement,
)

ROOT = Path(__file__).resolve().parents[1]
V4_BUNDLE = str((ROOT / "config" / "playbooks" / "v4").resolve())


def _payload(
    root: Path,
    *,
    kind: str = "demo",
    allow_watch: bool = True,
    enabled_families: list[str] | None = None,
    disabled_families: list[str] | None = None,
    schedule: dict | None = None,
) -> dict:
    lane = {
        "symbol": "AXY",
        "active_id": 2335,
        "display_name": "Australian Dollar Index",
        "min_tick_size": 1e-5,
        "pip_size": 0.001,
        "collect_only": False,
    }
    if schedule is not None:
        lane["schedule"] = schedule
    account = {
        "kind": kind,
        "balance_id": 108121381 if kind == "demo" else 12633665,
        "bridge_port": 8777 if kind == "demo" else 8766,
        "signal_set": "price_v4",
        "stake": 1.0,
        "stake_mode": "fixed",
        "max_open_trades": 1,
        "max_open_trades_per_asset": 1,
        "journal_path": "data/trade/test-orders.jsonl",
        "day_ledger_root": "data/trade/test-ledger",
    }
    return {
        "schema_version": 5,
        "lanes": [lane],
        "signal_sets": {
            "price_v4": {
                "engine": PRICE_V4_ENGINE,
                "mode": "v4",
                "payout_floor": 0.84,
                "playbook_bundle": V4_BUNDLE,
                "allow_watch_families": allow_watch,
                "enabled_families": enabled_families or [],
                "disabled_families": disabled_families or [],
            }
        },
        "accounts": {"demo": account},
        "bridge": {"host": "127.0.0.1"},
        "execution": {
            "payout": 0.85,
            "min_payout": 84,
            "settlement_grace_seconds": 5.0,
            "cooldown_seconds": 0.0,
            "settlement_timeout_seconds": 180.0,
            "shutdown_settle_seconds": 180.0,
            "kill_switch_path": str(root / "data" / "trade" / "KILL"),
            "payout_refresh_seconds": 30.0,
            "payout_max_age_seconds": 90.0,
        },
        "storage": {
            "data_root": "data",
            "run_root": "data/runs",
            "ledger_root": "data/event_ledger",
            "model_root": "data/signal_models",
            "manifest_root": "data/models",
            "tick_root": "data/ticks",
            "payout_root": "data/payouts",
        },
        "telemetry": {"heartbeat_seconds": 5.0},
        "reporting": {"enabled": False, "markdown": False, "html": False},
    }


def _write_settings(root: Path, **kwargs) -> Path:
    path = root / "settings.json"
    path.write_text(json.dumps(_payload(root, **kwargs), indent=2), encoding="utf-8")
    return path


def _ticks(count: int = 550) -> list[TickData]:
    base = 1_700_000_000.0 - (1_700_000_000.0 % 5.0)
    return [
        TickData(
            current_price=100.0 + 0.001 * second,
            previous_price=100.0 + 0.001 * max(0, second - 1),
            timestamp_ms=int((base + second) * 1000),
            asset="AXY",
            bid=100.0 + 0.001 * second,
            ask=100.0 + 0.001 * second,
            sequence=second + 1,
        )
        for second in range(count)
    ]


class FakeFeedAxy:
    def __init__(self, settings, client, *, registry=None) -> None:
        self._ticks = _ticks()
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


class PriceV4RuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_demo_lane_builds_and_live_rejects_watch_opt_in(self) -> None:
        path = _write_settings(
            self.root, enabled_families=["v4-axy-fresh-overbought-fade"]
        )
        settings = load_settings(path, account="demo", repo_root=self.root)
        settings.validate_for_mode()
        lane = build_lane(settings)
        self.assertEqual(PRICE_V4_ENGINE, lane.engine)
        self.assertEqual("v4", lane.mode)
        self.assertIsNone(lane.package)
        self.assertIsInstance(lane.calibration, PriceV4Calibration)
        self.assertTrue(lane.calibration.allow_watch_families)
        self.assertEqual(("v4-axy-fresh-overbought-fade",), lane.trigger.last_family_ids)

        live_root = self.root / "live"
        live_root.mkdir()
        live_path = _write_settings(live_root, kind="live", allow_watch=True)
        live_settings = load_settings(live_path, account="demo", repo_root=live_root)
        with self.assertRaises(SettingsError):
            live_settings.validate_for_mode()
        with self.assertRaises(SettingsError):
            build_lane(live_settings)

    def test_unknown_or_disabled_family_is_rejected(self) -> None:
        path = _write_settings(
            self.root,
            enabled_families=["not-a-family"],
        )
        settings = load_settings(path, account="demo", repo_root=self.root)
        with self.assertRaises(SettingsError):
            build_lane(settings)

        all_watch = [
            "v4-axy-fresh-overbought-fade",
            "v4-axy-ema-overbought-fade",
            "v4-axy-rsi-overbought-fade",
            "v4-axy-rsi-oversold-bounce",
        ]
        path = _write_settings(self.root, disabled_families=all_watch)
        settings = load_settings(path, account="demo", repo_root=self.root)
        with self.assertRaises(SettingsError):
            build_lane(settings)

    def test_multiple_watch_families_load_and_can_be_disabled(self) -> None:
        path = _write_settings(self.root)
        settings = load_settings(path, account="demo", repo_root=self.root)
        lane = build_lane(settings)
        self.assertEqual(4, len(lane.trigger.last_family_ids))
        self.assertIn("v4-axy-fresh-overbought-fade", lane.trigger.last_family_ids)
        self.assertIn("v4-axy-ema-overbought-fade", lane.trigger.last_family_ids)
        self.assertIn("v4-axy-rsi-oversold-bounce", lane.trigger.last_family_ids)
        # Excluded families from the frozen bundle are not silently enabled.
        self.assertNotIn("v4-axy-fast-overbought-fade", lane.trigger.last_family_ids)

        disabled_path = _write_settings(
            self.root,
            enabled_families=[
                "v4-axy-fresh-overbought-fade",
                "v4-axy-ema-overbought-fade",
            ],
            disabled_families=["v4-axy-ema-overbought-fade"],
        )
        with self.assertRaises(SettingsError):
            load_settings(disabled_path, account="demo", repo_root=self.root)

        subset_path = _write_settings(
            self.root,
            disabled_families=["v4-axy-ema-overbought-fade"],
        )
        subset = load_settings(subset_path, account="demo", repo_root=self.root)
        self.assertEqual(
            3, len(build_lane(subset).trigger.last_family_ids)
        )

    def test_trigger_builds_5s_bars_and_emits_v4_signal(self) -> None:
        path = _write_settings(
            self.root, enabled_families=["v4-axy-fresh-overbought-fade"]
        )
        settings = load_settings(path, account="demo", repo_root=self.root)
        lane = build_lane(settings)
        trigger = lane.trigger
        state = RuntimeState(
            asset="AXY",
            is_running=True,
            run_id="test-v4",
            run_source="demo",
            payout_rate=0.85,
        )
        self.assertEqual(
            PRICE_V4_MIN_BARS, trigger.warmup_payload()["bars_required"]
        )
        self.assertFalse(trigger.warmup_payload()["market_ready"])
        signal = None
        tick_time = None
        for tick in _ticks(450):
            tick_time = tick.timestamp_ms / 1000.0
            trigger.update_from_context(tick, state)
            got = trigger.generate_signal(tick=tick, state=state)
            if got is not None:
                signal = got
                break
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual("PUT", signal.direction)
        self.assertEqual(60, signal.duration_seconds)
        self.assertEqual("V4_v4-axy-fresh-overbought-fade", signal.setup_type)
        self.assertTrue(signal.confidence_is_calibrated_probability)
        self.assertAlmostEqual(signal.probability, signal.confidence)
        self.assertAlmostEqual(signal.timestamp % 5.0, 0.0)
        snapshot = signal.context_snapshot
        self.assertEqual("price_v4", snapshot["engine"])
        v4 = snapshot["v4"]
        self.assertEqual("v4-axy-fresh-overbought-fade", v4["family_id"])
        self.assertEqual("insufficient_validation", v4["evidence_status"])
        self.assertFalse(v4["production_ready"])
        self.assertTrue(v4["allow_watch_families"])
        self.assertEqual(3, v4["score"])
        self.assertIsNotNone(v4["probability"])
        self.assertGreater(v4["expected_value"], 0.0)
        self.assertEqual("ev_positive_high", v4["band_id"])
        self.assertGreater(v4["features"]["ret_24"], 0.000377633634)
        self.assertTrue(trigger.warmup_payload()["market_ready"])
        # Next signal must wait for the 300s quiet/cooldown window.
        second = None
        for tick in _ticks(450)[366:]:
            trigger.update_from_context(tick, state)
            got = trigger.generate_signal(tick=tick, state=state)
            if got is not None:
                second = got
                break
        self.assertIsNone(second)

    async def test_demo_runner_places_v4_order_and_records_context(self) -> None:
        path = _write_settings(
            self.root, enabled_families=["v4-axy-fresh-overbought-fade"]
        )
        settings = load_settings(path, account="demo", repo_root=self.root)
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        with mock.patch.object(runner, "_build_client", return_value=client):
            with mock.patch.object(runner, "BridgeFeed", FakeFeedAxy):
                code = await runner._run_paper_async(settings, include_ticks=False)
        self.assertEqual(0, code)
        self.assertEqual(1, len(client.buy_calls))
        self.assertTrue(client.buy_calls[0]["demo"])
        run_dirs = sorted((self.root / "data" / "runs").iterdir())
        self.assertEqual(1, len(run_dirs))
        run_dir = run_dirs[0]
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual("price_v4", payload["signal"]["engine"])
        self.assertEqual("v4", payload["signal"]["mode"])
        self.assertEqual(1, payload["counters"]["signals"])
        self.assertEqual(1, payload["counters"]["trades"])
        trades_text = (run_dir / "trades.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in trades_text.splitlines() if line.strip()]
        open_rows = [row for row in rows if row.get("event") == "open"]
        self.assertEqual(1, len(open_rows))
        context = open_rows[0]["signal_context"]
        self.assertEqual("v4-price", context["model_generation"])
        self.assertEqual(
            "v4-axy-fresh-overbought-fade", context["v4"]["family_id"]
        )
        self.assertTrue(context["v4"]["allow_watch_families"])
        self.assertEqual(3, context["v4"]["score"])
        self.assertIn("v4", context)


if __name__ == "__main__":
    unittest.main()
