"""Settings validation tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from settings import SettingsError, load_settings
from tests.paper_helpers import write_settings


class SettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loads_and_resolves_paths(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(self.root)
        self.assertEqual("paper", settings.mode)
        self.assertEqual(1, settings.asset.active_id)
        self.assertEqual(self.root / "data/runs", settings.storage.run_root)
        self.assertEqual(calibration, settings.signal.calibration_path)
        json.dumps(settings.to_dict())

    def test_validate_rejects_a_missing_calibration_file(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(self.root)
        calibration.unlink()
        with self.assertRaises(SettingsError):
            settings.validate_for_mode()

    def test_validate_allows_a_null_active_id_but_requires_payout(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        # Identity is the asset symbol; the active_id resolves from the registry.
        settings = write_settings(self.root, active_id=None)
        settings.validate_for_paper()
        settings = write_settings(self.root, payout=None)
        with self.assertRaises(SettingsError):
            settings.validate_for_paper()

    def test_rejects_invalid_values(self) -> None:
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"stake": 0})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"payout": 0})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"max_open_trades": 2})
        with self.assertRaises(SettingsError):
            write_settings(self.root, bridge={"port": 0})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"min_payout": 0})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"demo_balance_id": 0})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"demo_balance_id": "bad"})
        with self.assertRaises(SettingsError):
            write_settings(self.root, execution={"demo_journal_path": ""})

    def test_live_mode_requires_pinned_balance_and_no_demo_only(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        base = {"demo_only": False, "live_balance_id": 900000001}
        settings = write_settings(
            self.root, mode="live", payout=None, execution=base
        )
        settings.validate_for_mode()
        self.assertEqual(900000001, settings.execution.live_balance_id)
        with self.assertRaises(SettingsError):
            write_settings(
                self.root, mode="live", payout=None, execution={"demo_only": False}
            )

    def test_demo_mode_needs_no_paper_payout(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(self.root, mode="demo", payout=None)
        settings.validate_for_mode()
        self.assertEqual("demo", settings.mode)
        self.assertTrue(settings.execution.demo_only)

    def test_demo_mode_can_pin_balance_and_journal(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            execution={
                "demo_balance_id": 108121381,
                "demo_journal_path": "data/trade/gold-demo-orders.jsonl",
            },
        )
        settings.validate_for_mode()
        self.assertEqual(108121381, settings.execution.demo_balance_id)
        self.assertEqual(
            self.root / "data" / "trade" / "gold-demo-orders.jsonl",
            settings.execution.demo_journal_path,
        )
        json.dumps(settings.to_dict())

    def test_demo_account_derives_demo_only_from_kind(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(self.root, mode="demo", payout=None)
        settings.validate_for_mode()
        self.assertTrue(settings.execution.demo_only)
        self.assertEqual("demo", settings.account_kind)

    def test_live_account_derives_live_kind(self) -> None:
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}\n", encoding="utf-8")
        settings = write_settings(
            self.root,
            mode="live",
            payout=None,
            execution={"live_balance_id": 900000001},
        )
        settings.validate_for_mode()
        self.assertFalse(settings.execution.demo_only)
        self.assertEqual("live", settings.account_kind)

    def test_missing_settings_file_fails(self) -> None:
        with self.assertRaises(SettingsError):
            load_settings(self.root / "missing.json", repo_root=self.root)

    def test_invalid_schema_fails(self) -> None:
        path = self.root / "bad.json"
        path.write_text(json.dumps({"schema_version": 1}) + "\n", encoding="utf-8")
        with self.assertRaises(SettingsError):
            load_settings(path, repo_root=self.root)


if __name__ == "__main__":
    unittest.main()
