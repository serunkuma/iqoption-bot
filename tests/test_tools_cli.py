"""Tests for the tools hub and the two history commands."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import __main__ as hub
from tools.history_data import cli as history_cli

BASE = 1_797_100_000


def frame_record(direction: str, payload: dict) -> dict:
    return {
        "kind": "frame",
        "direction": direction,
        "name": payload.get("name"),
        "payload": json.dumps(payload),
    }


class ToolsHubTest(unittest.TestCase):
    def test_history_data_is_registered(self) -> None:
        self.assertIn("history_data", hub.COMMANDS)

    def test_signal_is_registered(self) -> None:
        self.assertIn("signal", hub.COMMANDS)

    def test_report_is_registered(self) -> None:
        self.assertIn("report", hub.COMMANDS)

    def test_usage_lists_commands(self) -> None:
        text = hub.usage()
        for name in hub.COMMANDS:
            self.assertIn(name, text)

    def test_no_arguments_returns_two(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = hub.main([])
        self.assertEqual(2, code)

    def test_help_returns_zero(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, hub.main(["--help"]))

    def test_unknown_command_returns_two(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(2, hub.main(["nope"]))
        self.assertIn("unknown command", err.getvalue())


class HistoryCommandSurfaceTest(unittest.TestCase):
    def test_only_harvest_and_status_exist(self) -> None:
        self.assertEqual({"harvest", "status"}, set(history_cli.HANDLERS))

    def test_removed_commands_are_rejected(self) -> None:
        for command in ("record", "listen", "mark", "review", "assets", "fetch", "probe"):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    history_cli.main([command])


class HistoryCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "mode": "paper",
                    "asset": {"active_id": 2148, "symbol": "BCHUSD_otc"},
                    "signal": {
                        "engine": "cycle_driven",
                        "calibration_path": "config/cycle_driven.bch.rule.json",
                    },
                    "bridge": {"host": "127.0.0.1", "port": 8766},
                    "execution": {
                        "stake": 1.0,
                        "payout": 0.9,
                        "max_open_trades": 1,
                        "settlement_grace_seconds": 5.0,
                        "cooldown_seconds": 0.0,
                        "settlement_timeout_seconds": 180.0,
                        "shutdown_settle_seconds": 180.0,
                        "min_payout": 85,
                        "demo_only": True,
                        "kill_switch_path": str(self.root / "data" / "trade" / "KILL"),
                        "payout_refresh_seconds": 0.0,
                    },
                    "storage": {
                        "data_root": str(self.root / "data"),
                        "run_root": str(self.root / "runs"),
                        "ledger_root": str(self.root / "ledger"),
                        "chain_root": str(self.root / "chain"),
                        "model_root": str(self.root / "models"),
                        "manifest_root": str(self.root / "manifests"),
                        "history_root": str(self.root / "history"),
                        "datasets_root": str(self.root / "datasets"),
                    },
                    "telemetry": {"heartbeat_seconds": 5.0},
                    "reporting": {"enabled": False},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def seed_capture(self) -> Path:
        capture = self.root / "data" / "capture" / "s1"
        capture.mkdir(parents=True)
        request = {
            "name": "sendMessage",
            "request_id": "1",
            "msg": {"name": "get-candles", "body": {"active_id": 2148, "size": 5}},
        }
        response = {
            "request_id": "1",
            "name": "candles",
            "msg": {
                "candles": [
                    {
                        "id": 1,
                        "from": BASE,
                        "to": BASE + 5,
                        "open": 100.0,
                        "close": 100.5,
                        "min": 99.0,
                        "max": 101.0,
                        "volume": 0,
                    }
                ]
            },
        }
        frames = capture / "frames.jsonl"
        frames.write_text(
            "\n".join(
                json.dumps(record)
                for record in (
                    frame_record("out", request),
                    frame_record("in", response),
                )
            )
            + "\n",
            encoding="utf-8",
        )
        return frames

    def test_status_on_empty_store(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = history_cli.main(["status", "--settings", str(self.settings_path)])
        self.assertEqual(0, code)
        self.assertIn("history root", buffer.getvalue())

    def test_harvest_parses_an_existing_session(self) -> None:
        frames = self.seed_capture()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = history_cli.main(
                [
                    "harvest",
                    "--settings",
                    str(self.settings_path),
                    "--session",
                    str(frames),
                    "--no-validate",
                ]
            )
        self.assertEqual(0, code)
        self.assertIn("candles", buffer.getvalue())
        self.assertTrue((self.root / "history" / "asset_2148" / "candles-5s.csv").is_file())

    def test_harvest_reports_an_unknown_session(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = history_cli.main(
                [
                    "harvest",
                    "--settings",
                    str(self.settings_path),
                    "--session",
                    "does-not-exist",
                ]
            )
        self.assertEqual(2, code)


if __name__ == "__main__":
    unittest.main()
