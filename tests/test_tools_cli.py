"""Tests for the tools hub and the data-history command line."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from engines.market.assets import AssetInfo, AssetRegistry
from engines.storage.dataset import DatasetWriter
from settings import SettingsError
from tools import __main__ as hub
from tools.history_data import cli as history_cli
from tools.history_data.models import resolve_expected_active_id


class ToolsHubTest(unittest.TestCase):
    def test_history_data_is_registered(self) -> None:
        self.assertIn("history_data", hub.COMMANDS)

    def test_usage_lists_every_command(self) -> None:
        text = hub.usage()
        for name in hub.COMMANDS:
            self.assertIn(name, text)

    def test_no_arguments_returns_usage_exit(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = hub.main([])
        self.assertEqual(2, code)
        self.assertIn("usage:", buffer.getvalue())

    def test_help_returns_zero(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = hub.main(["--help"])
        self.assertEqual(0, code)

    def test_unknown_command_returns_two(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hub.main(["does_not_exist"])
        self.assertEqual(2, code)
        self.assertIn("unknown command", err.getvalue())


class HistoryCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "mode": "paper",
                    "asset": {
                        "active_id": 76,
                        "symbol": "BTCUSD_otc",
                        "display_name": "BTC/USD OTC",
                    },
                    "signal": {"calibration_path": "config/event_driven.btcusd.paper.json"},
                    "receiver": {"host": "127.0.0.1", "port": 8765},
                    "execution": {
                        "stake": 1.0,
                        "payout": 0.9,
                        "max_open_trades": 1,
                        "settlement_grace_seconds": 5.0,
                        "cooldown_seconds": 0.0,
                    },
                    "storage": {
                        "data_root": str(self.root),
                        "run_root": str(self.root / "runs"),
                        "ledger_root": str(self.root / "ledger"),
                        "chain_root": str(self.root / "chain"),
                        "model_root": str(self.root / "models"),
                        "manifest_root": str(self.root / "manifests"),
                        "history_root": str(self.root / "history"),
                        "datasets_root": str(self.root / "datasets"),
                    },
                    "telemetry": {"heartbeat_seconds": 5.0},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_reports_captured_rows(self) -> None:
        writer = DatasetWriter(
            root=self.root / "history",
            asset="BTCUSD_otc",
            run_id="run-1",
        )
        writer.write(timestamp_ms=1_800_000_000_000, price=101.5, sequence=1, active_id=76)
        writer.close()

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = history_cli.main(["status", "--settings", str(self.settings_path)])

        self.assertEqual(0, code)
        output = buffer.getvalue()
        self.assertIn("history root", output)
        self.assertIn("rows       : 1", output)
        self.assertIn("BTCUSD_otc", output)

    def test_status_on_empty_root_is_clean(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = history_cli.main(["status", "--settings", str(self.settings_path)])
        self.assertEqual(0, code)
        self.assertIn("rows       : 0", buffer.getvalue())

    def test_record_rejects_missing_active_id(self) -> None:
        payload = json.loads(self.settings_path.read_text(encoding="utf-8"))
        payload["asset"]["active_id"] = None
        self.settings_path.write_text(json.dumps(payload), encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = history_cli.main(
                ["record", "--settings", str(self.settings_path)]
            )
        self.assertEqual(2, code)


class ActiveIdResolutionTest(unittest.TestCase):
    def test_cli_override_wins(self) -> None:
        class Fake:
            class asset:
                active_id = 76
                symbol = "BTCUSD_otc"

        self.assertEqual(
            "99", resolve_expected_active_id(Fake(), "99")  # type: ignore[arg-type]
        )

    def test_settings_value_is_used(self) -> None:
        class Fake:
            class asset:
                active_id = 76
                symbol = "BTCUSD_otc"

        self.assertEqual(
            "76", resolve_expected_active_id(Fake(), None)  # type: ignore[arg-type]
        )

    def test_registry_supplies_the_id_when_settings_is_null(self) -> None:
        class Fake:
            class asset:
                active_id = None
                symbol = "BTCUSD_otc"

        registry = AssetRegistry([AssetInfo(active_id="76", name="BTCUSD_otc")])
        self.assertEqual(
            "76",
            resolve_expected_active_id(Fake(), None, registry),  # type: ignore[arg-type]
        )

    def test_unresolved_returns_none(self) -> None:
        class Fake:
            class asset:
                active_id = None
                symbol = "BTCUSD_otc"

        self.assertIsNone(resolve_expected_active_id(Fake(), None))  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
