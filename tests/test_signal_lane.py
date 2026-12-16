"""Signal lane selection and payout-floor tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engines.signal.calibration import tick_size
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.lane import build_lane
from settings import SettingsError, load_settings
from tests.paper_helpers import write_settings


class LaneTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, payload: dict) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_cycle_rule_lane_needs_no_package(self) -> None:
        calibration = self._write(
            "cycle.json",
            {"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86},
        )
        settings = write_settings(
            self.root,
            payout=0.86,
            calibration_path=str(calibration),
            signal={"engine": "cycle_driven"},
        )
        lane = build_lane(settings)
        self.assertEqual(lane.engine, "cycle_driven")
        self.assertEqual(lane.mode, "rule")
        self.assertIsNone(lane.package)
        self.assertIsInstance(lane.calibration, CycleDrivenCalibration)
        self.assertAlmostEqual(tick_size(lane.calibration, "BCHUSD_otc"), 0.00001)

    def test_cycle_lane_rejects_payout_below_floor(self) -> None:
        calibration = self._write(
            "cycle.json", {"mode": "rule", "payout_floor": 0.9}
        )
        settings = write_settings(
            self.root,
            payout=0.86,
            calibration_path=str(calibration),
            signal={"engine": "cycle_driven"},
        )
        with self.assertRaises(SettingsError):
            build_lane(settings)

    def test_event_manual_lane_needs_no_package(self) -> None:
        calibration = self._write(
            "event.json",
            {
                "mode": "manual",
                "min_tick_sizes": {"BTCUSD_otc": 1e-05},
                "pip_sizes": {"BTCUSD_otc": 0.0001},
            },
        )
        settings = write_settings(
            self.root,
            payout=0.87,
            calibration_path=str(calibration),
            signal={"engine": "event_driven"},
        )
        lane = build_lane(settings)
        self.assertEqual(lane.engine, "event_driven")
        self.assertEqual(lane.mode, "manual")
        self.assertIsNone(lane.package)
        self.assertIsInstance(lane.calibration, EventDrivenCalibration)
        self.assertAlmostEqual(tick_size(lane.calibration, "BTCUSD_otc"), 1e-05)

    def test_event_lane_requires_asset_tick_size(self) -> None:
        calibration = self._write(
            "event.json",
            {
                "mode": "manual",
                "min_tick_sizes": {"EURUSD_otc": 1e-05},
                "pip_sizes": {"EURUSD_otc": 0.0001},
            },
        )
        settings = write_settings(
            self.root,
            calibration_path=str(calibration),
            asset={"symbol": "NOPE_otc"},
            signal={"engine": "event_driven"},
        )
        with self.assertRaises(SettingsError):
            build_lane(settings)

    def test_lane_tick_sizes_override_calibration_fallback(self) -> None:
        calibration = self._write(
            "event.json",
            {
                "mode": "manual",
                "min_tick_sizes": {"BTCUSD_otc": 0.001},
                "pip_sizes": {"BTCUSD_otc": 0.01},
            },
        )
        settings = write_settings(
            self.root,
            payout=0.86,
            calibration_path=str(calibration),
            asset={"symbol": "BTCUSD_otc", "min_tick_size": 0.0001, "pip_size": 0.001},
            signal={"engine": "event_driven"},
        )
        lane = build_lane(settings)
        self.assertAlmostEqual(tick_size(lane.calibration, "BTCUSD_otc"), 0.0001)
        self.assertAlmostEqual(lane.calibration.pip_size("BTCUSD_otc"), 0.001)


class EngineSettingTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings_path = self.root / "settings.json"
        self.payload = {
            "schema_version": 5,
            "lanes": [{"symbol": "BCHUSD_otc", "active_id": 1}],
            "signal_sets": {
                "test": {
                    "engine": "cycle_driven",
                    "mode": "rule",
                    "calibration_path": "config/cycle.json",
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
                    "max_open_trades": 1,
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
                "kill_switch_path": str(self.root / "KILL"),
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
            "reporting": {"enabled": False},
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load(self):
        self.settings_path.write_text(json.dumps(self.payload), encoding="utf-8")
        return load_settings(self.settings_path, repo_root=self.root)

    def test_engine_defaults_to_event_driven(self) -> None:
        del self.payload["signal_sets"]["test"]["engine"]
        self.assertEqual(self._load().signal.engine, "event_driven")

    def test_unknown_engine_rejected(self) -> None:
        self.payload["signal_sets"]["test"]["engine"] = "both"
        with self.assertRaises(SettingsError):
            self._load()


if __name__ == "__main__":
    unittest.main()
