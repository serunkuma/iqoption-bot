"""Tests for the read-only manual context-card walk CLI."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.hour_auction import HourAuctionBuilder
from engines.signal.event_driven.context_card import build_context_card
from tests.event_helpers import (
    build_context,
    decision_features,
    decision_levels,
    make_candles,
    make_event,
    make_window,
)
from tools.manual import cli as manual_cli


def _card() -> dict:
    candles = make_candles(30, ticks_per_candle=20)
    window = make_window(candles, forming_prices=[1.10010, 1.10012, 1.10015, 1.10016])
    context = build_context(candles)
    quarter = HourAuctionBuilder(min_control_minutes=15, edge_minutes=15).build(
        tuple(candles)[-15:], context.atr_7, window.min_tick_size
    )
    snapshot = MarketSnapshotBuilder().build(
        window, context=context, quarter_auction=quarter
    )
    event = make_event(
        event_id=1,
        features=decision_features(),
        levels=decision_levels(),
        price=float(window.current_price),
        timestamp=float(window.event_timestamp),
    )
    return build_context_card(
        snapshot,
        event,
        reading="rotation",
        direction="PUT",
        mode="manual",
        model_opinion={
            "manual": {
                "mode": "manual",
                "score": 0.62,
                "min_score": 0.60,
                "admitted": True,
                "reason": "passed",
                "calibrated": False,
                "probability": None,
                "evidence": {"location": 0.5},
            }
        },
    )


class ManualToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ledger_root = self.root / "ledger"
        self.run_root = self.root / "runs"
        self.run_id = "20261216T100000000000Z-paper-EURUSD_otc"
        run_dir = self.ledger_root / "paper" / self.run_id
        run_dir.mkdir(parents=True)
        self.card = _card()
        rows = [
            {
                "candidate_id": "paper-run-00000001",
                "timestamp": 1_700_001_783.0,
                "asset": "EURUSD_otc",
                "event_id": 1,
                "reading": "rotation",
                "direction": "PUT",
                "trigger_level": "vah_3",
                "score": 0.62,
                "probability": 0.62,
                "min_score": 0.60,
                "admitted": True,
                "reason": "passed",
                "context_card": self.card,
            },
            {
                "candidate_id": "paper-run-00000002",
                "timestamp": 1_700_001_850.0,
                "asset": "EURUSD_otc",
                "event_id": 4,
                "reading": "continuation",
                "direction": "CALL",
                "trigger_level": "low_3",
                "score": 0.40,
                "probability": 0.40,
                "min_score": 0.60,
                "admitted": False,
                "reason": "below_min_score",
                "context_card": None,
            },
        ]
        (run_dir / "candidates.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
        labels = [
            {"candidate_id": "paper-run-00000001", "win": True, "missing": False},
            {"candidate_id": "paper-run-00000002", "win": False, "missing": False},
        ]
        (run_dir / "labels.jsonl").write_text(
            "\n".join(json.dumps(row) for row in labels) + "\n", encoding="utf-8"
        )
        settings_payload = {
            "schema_version": 5,
            "lanes": [
                {
                    "symbol": "EURUSD_otc",
                    "active_id": 1,
                    "display_name": "EUR/USD OTC",
                }
            ],
            "signal_sets": {
                "test": {
                    "engine": "event_driven",
                    "mode": "manual",
                    "profiles": {
                        "EURUSD_otc": str(
                            Path(__file__).resolve().parents[1]
                            / "config"
                            / "manual"
                            / "XAUUSD_op"
                            / "balanced.json"
                        )
                    },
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
                    "journal_path": str(self.root / "orders.jsonl"),
                    "day_ledger_root": str(self.root / "ledger"),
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
                "data_root": str(self.root),
                "run_root": str(self.run_root),
                "ledger_root": str(self.ledger_root),
                "model_root": str(self.root / "models"),
                "manifest_root": str(self.root / "manifests"),
            },
            "telemetry": {"heartbeat_seconds": 5.0},
            "reporting": {"enabled": False, "markdown": False, "html": False},
        }
        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(json.dumps(settings_payload), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, argv):
        from unittest import mock

        buffer = io.StringIO()
        errors = io.StringIO()
        with mock.patch.object(manual_cli, "ROOT", self.root):
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
                code = manual_cli.main(list(argv))
        return code, buffer.getvalue(), errors.getvalue()

    def test_inspect_renders_card_and_legacy_row(self) -> None:
        code, output, errors = self._run(
            ["inspect", "--run", self.run_id, "--candidate", "1"]
        )
        self.assertEqual(0, code, errors)
        self.assertIn("Context card", output)
        self.assertIn("Auction state", output)
        self.assertIn("outcome: label WIN", output)
        code, output, _ = self._run(
            ["inspect", "--run", self.run_id, "--candidate", "paper-run-00000002"]
        )
        self.assertEqual(0, code)
        self.assertIn("No context card recorded", output)

    def test_walk_and_reveal_and_json(self) -> None:
        code, output, errors = self._run(["walk", "--run", self.run_id, "--reveal"])
        self.assertEqual(0, code, errors)
        self.assertIn("Manual walk", output)
        self.assertIn("context card", output.lower())
        self.assertIn("Outcome: label WIN", output)
        self.assertIn("Outcome: label LOSS", output)
        code, output, _ = self._run(
            ["walk", "--run", self.run_id, "--admitted", "--json"]
        )
        self.assertEqual(0, code)
        payload = json.loads(output)
        self.assertEqual(1, len(payload["candidates"]))

    def test_summary_groups_cards_and_labels(self) -> None:
        code, output, errors = self._run(["summary", "--run", self.run_id])
        self.assertEqual(0, code, errors)
        self.assertIn("auction_state.label", output)
        self.assertIn("probe", output)
        code, output, _ = self._run(["summary", "--run", self.run_id, "--json"])
        self.assertEqual(0, code)
        payload = json.loads(output)
        self.assertIn("auction_state.label", payload["groups"])


if __name__ == "__main__":
    unittest.main()
