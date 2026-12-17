"""Tests for the eval_trade reconstruction and research tool."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from engines.research.trade_reconstruction import (
    ResearchEnvironment,
    _logistic_attribution,
    canonical_asset,
    parse_requested_time,
    reconstruct,
    render_markdown,
    render_text,
)
from engines.signal.event_driven.v5_features import V5_FEATURE_NAMES
from tools import __main__ as hub
from tools.eval_trade import cli as eval_cli

TRIGGER = 1_797_321_343.983  # 2026-12-15 10:55:43.983 local (UTC+03:00)
RUN_ID = "20261215T073824902915Z-live-US2000_N"
ASSET = "US2000_N"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row) for row in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )


def _seed_ticks() -> list[dict]:
    rows = []
    # 1s ticks from 360s before trigger to 120s after expiry.
    for offset in range(-360, 181):
        if offset <= -180:
            price = 2641.50
        elif offset < -5:
            price = 2641.50 + (2640.50 - 2641.50) * ((offset + 180) / 175.0)
        elif offset < 0:
            price = 2640.50 + (offset + 5) * 0.04  # small bounce path
        elif offset == 0:
            price = 2640.69
        elif offset <= 60:
            price = 2640.68 + (2639.83 - 2640.68) * (offset / 60.0)
        else:
            price = 2639.74 + (2639.20 - 2639.74) * ((offset - 60) / 60.0)
        rows.append(
            {
                "asset": "US2000:N",
                "price": round(price, 4),
                "sequence": offset + 360,
                "timestamp_ms": int(round((TRIGGER + offset) * 1000)),
            }
        )
    return rows


def _candidate(
    candidate_id: str,
    direction: str,
    admitted: bool,
    reason: str,
    pdir: float,
    pfilter: float,
    *,
    event_id: int = 4,
    trigger: str = "low_3",
    timestamp: float = TRIGGER,
) -> dict:
    path_ticks = [
        {"price": 2640.50, "sequence": 0, "timestamp": TRIGGER - 5.0},
        {"price": 2640.50, "sequence": 0, "timestamp": TRIGGER - 4.0},
        {"price": 2640.75, "sequence": 0, "timestamp": TRIGGER - 3.0},
        {"price": 2640.74, "sequence": 0, "timestamp": TRIGGER - 2.0},
        {"price": 2640.74, "sequence": 0, "timestamp": TRIGGER - 1.0},
    ]
    return {
        "ledger_schema_version": 1,
        "feature_schema_version": "6.1.0",
        "candidate_id": candidate_id,
        "timestamp": timestamp,
        "asset": ASSET,
        "source": "live",
        "run_id": RUN_ID,
        "settings_hash": "test",
        "entry_price": 2640.69,
        "pip_size": 1.0,
        "event_id": event_id,
        "event_direction": -1,
        "reading": "rotation",
        "direction": direction,
        "direction_code": 1 if direction == "CALL" else -1,
        "score": pfilter,
        "probability": pfilter,
        "calibrated": True,
        "level": 1,
        "min_score": 0.56,
        "admitted": admitted,
        "reason": reason,
        "features": [0.0] * 19,
        "available_features": [],
        "levels": {
            "atr_7": 0.5357,
            "high_3": 2642.07,
            "low_3": 2640.73,
            "poc_3": 2641.54,
            "vah_3": 2641.58,
            "val_3": 2641.31,
        },
        "trigger_level": trigger,
        "directional_probability": pdir,
        "filter_raw_score": pfilter,
        "filter_probability": pfilter,
        "model_features": {},
        "path_ticks": path_ticks,
        "path_context": {"atr3": 0.67, "atr7": 0.5357, "range3": 1.34},
        "regime": None,
        "reentry_chain": "chainF",
        "sequence": {
            "chain": "chainF",
            "consecutive_losses": 0,
            "last_event_id": 4,
            "last_outcome": "win",
            "last_side": -1,
            "last_trigger_level": "high_3",
            "shadow_active": False,
            "shadow_required": 0,
            "shadow_wins": 0,
        },
    }


class EvalTradeFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.run_dir = self.data / "runs" / RUN_ID
        self.ledger_dir = self.data / "event_ledger" / "live" / RUN_ID
        self.run_dir.mkdir(parents=True)
        self.ledger_dir.mkdir(parents=True)

        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(
            json.dumps(
                {
                    "schema_version": 5,
                    "lanes": [
                        {
                            "symbol": ASSET,
                            "active_id": 1473,
                            "schedule": {
                                "timezone_offset_hours": 3.0,
                                "entry_buffer_seconds": 60,
                                "weekly": {"mon": [["00:00", "23:59"]]},
                            },
                        }
                    ],
                    "signal_sets": {
                        "test": {
                            "engine": "event_driven",
                            "mode": "manual",
                            "calibration_path": "config/test.json",
                        }
                    },
                    "accounts": {
                        "test": {
                            "kind": "live",
                            "balance_id": 900000001,
                            "bridge_port": 8766,
                            "signal_set": "test",
                            "stake": 1.0,
                            "stake_mode": "fixed",
                            "max_open_trades": 1,
                            "max_open_trades_per_asset": 1,
                            "journal_path": str(self.data / "trade" / "orders.jsonl"),
                            "day_ledger_root": str(self.data / "trade" / "ledger"),
                        }
                    },
                    "bridge": {"host": "127.0.0.1"},
                    "execution": {
                        "payout": None,
                        "min_payout": 86,
                        "settlement_grace_seconds": 5.0,
                        "cooldown_seconds": 0.0,
                        "settlement_timeout_seconds": 180.0,
                        "shutdown_settle_seconds": 180.0,
                        "kill_switch_path": "data/trade/KILL",
                    },
                    "storage": {
                        "data_root": str(self.data),
                        "run_root": str(self.data / "runs"),
                        "ledger_root": str(self.data / "event_ledger"),
                        "model_root": str(self.data / "signal_models"),
                        "manifest_root": str(self.data / "models"),
                        "history_root": str(self.data / "history"),
                        "datasets_root": str(self.data / "event_datasets"),
                        "tick_root": str(self.data / "ticks"),
                        "payout_root": str(self.data / "payouts"),
                        "decision_root": str(self.data / "decisions"),
                    },
                    "telemetry": {"heartbeat_seconds": 5.0},
                    "reporting": {"enabled": False, "markdown": False, "html": False},
                }
            ),
            encoding="utf-8",
        )
        run_meta = {
            "run_id": RUN_ID,
            "mode": "live",
            "asset": {"active_id": 1473, "symbol": ASSET},
            "settings": {
                "asset": {
                    "symbol": ASSET,
                    "schedule": {
                        "offset_minutes": 180,
                        "entry_buffer_seconds": 60.0,
                        "weekly": [
                            [[0, 86400]],
                            [[0, 86400]],
                            [[0, 86400]],
                            [[0, 86400]],
                            [[0, 86400]],
                            [],
                            [],
                        ],
                    },
                }
            },
            "lanes": [
                {
                    "symbol": ASSET,
                    "asset": {"active_id": 1473, "symbol": ASSET},
                }
            ],
        }
        (self.run_dir / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
        _write_jsonl(self.run_dir / "ticks.jsonl", _seed_ticks())

        trade_id = f"{RUN_ID}-live-14543538652"
        signal_context = {
            "event_id": 4,
            "reading": "rotation",
            "trigger_context": "low_3",
            "trigger_level": "low_3",
            "signal_timestamp": TRIGGER,
            "signal_entry_price": 2640.69,
            "setup_type": "CALL_MEAN_REVERSION",
            "confidence": 0.5998387,
            "probability": 0.5998387,
            "reentry_chain": "chainF",
        }
        open_row = {
            "event": "open",
            "trade_id": trade_id,
            "asset": ASSET,
            "direction": "CALL",
            "entry_price": 2640.68,
            "entry_time": TRIGGER,
            "expiry_time": TRIGGER + 59.017,
            "broker_created": int(TRIGGER),
            "broker_expiry": int(TRIGGER) + 60,
            "broker_option_id": 14543538652,
            "broker_request_id": 900048,
            "stake": 1.0,
            "payout": 0.86,
            "signal_context": signal_context,
            "signal_entry_price": 2640.69,
            "raw": {"created_millisecond": int(TRIGGER * 1000), "exp": int(TRIGGER) + 60},
        }
        settlement_row = {
            "event": "settlement",
            "trade_id": trade_id,
            "asset": ASSET,
            "direction": "CALL",
            "entry_price": 2640.68,
            "exit_price": 2639.74,
            "entry_time": TRIGGER,
            "expiry_time": TRIGGER + 59.017,
            "broker_created": int(TRIGGER),
            "broker_expiry": int(TRIGGER) + 60,
            "broker_option_id": 14543538652,
            "broker_request_id": 900048,
            "stake": 1.0,
            "payout": 0.86,
            "outcome": "loss",
            "profit": -1.0,
            "settlement_source": "broker",
            "settlement_time": TRIGGER + 61.0,
            "late_seconds": 0.0,
            "signal_context": signal_context,
            "signal_entry_price": 2640.69,
            "raw": {"balance_id": 1178575504, "result": "loose", "profit_amount": 0},
        }
        _write_jsonl(self.run_dir / "trades.jsonl", [open_row, settlement_row])
        _write_jsonl(
            self.run_dir / "signals.jsonl",
            [
                {
                    "asset": ASSET,
                    "timestamp": TRIGGER,
                    "direction": "CALL",
                    "confidence": 0.5998387,
                    "probability": 0.5998387,
                    "entry_price": 2640.69,
                    "setup_type": "CALL_MEAN_REVERSION",
                    "trigger_context": "low_3",
                    "context": {
                        "event_id": 4,
                        "event_name": "extreme_sweep",
                        "reading": "rotation",
                        "trigger_level": "low_3",
                        "directional_win_probability": 0.6022409,
                        "filter_calibrated_probability": 0.5998387,
                        "filter_raw_score": 0.5998387,
                        "filter_threshold": 0.56,
                        "expected_value": 0.1157,
                        "payout_rate": 0.86,
                        "levels": {
                            "atr_7": 0.5357,
                            "high_3": 2642.07,
                            "low_3": 2640.73,
                            "poc_3": 2641.54,
                            "vah_3": 2641.58,
                            "val_3": 2641.31,
                        },
                        "features": {"atr_7_pct_price": 0.02},
                        "snapshot_readiness": {"snapshot_ready": True},
                    },
                }
            ],
        )

        chosen = _candidate(
            f"live-{RUN_ID}-00000083",
            "CALL",
            True,
            "passed",
            0.6022409,
            0.5998387,
        )
        opposite = _candidate(
            f"live-{RUN_ID}-00000084",
            "PUT",
            False,
            "below_threshold",
            0.4518,
            0.4479,
        )
        untraded_time = TRIGGER - 220.0  # 10:52:03.983 local; before the 10:50 expiry window
        untraded = _candidate(
            f"live-{RUN_ID}-00000020",
            "CALL",
            False,
            "below_threshold",
            0.5438,
            0.5391,
            timestamp=untraded_time,
        )
        _write_jsonl(self.ledger_dir / "candidates.jsonl", [chosen, opposite, untraded])
        _write_jsonl(
            self.ledger_dir / "labels.jsonl",
            [
                {
                    "candidate_id": chosen["candidate_id"],
                    "expiry": 60,
                    "label_timestamp": TRIGGER + 60.1,
                    "price": 2639.74,
                    "delta_price": -0.95,
                    "win": False,
                    "missing": False,
                },
                {
                    "candidate_id": opposite["candidate_id"],
                    "expiry": 60,
                    "label_timestamp": TRIGGER + 60.1,
                    "price": 2639.74,
                    "delta_price": -0.95,
                    "win": True,
                    "missing": False,
                },
            ],
        )
        (self.data / "trade").mkdir(parents=True)
        _write_jsonl(
            self.data / "trade" / "live-orders.jsonl",
            [
                {"t": _iso(TRIGGER), "event": "intent", "request_id": 900048, "stake": 1.0},
                {"t": _iso(TRIGGER), "event": "confirmed", "request_id": 900048, "option_id": 14543538652},
                {"t": _iso(TRIGGER + 61), "event": "settlement", "option_id": 14543538652, "result": "loose", "profit": 0.0},
            ],
        )
        self.env = ResearchEnvironment(
            repo_root=self.root,
            data_root=self.data,
            run_root=self.data / "runs",
            ledger_root=self.data / "event_ledger",
            tick_root=self.data / "ticks",
            datasets_root=self.data / "event_datasets",
            symbol_hint=ASSET,
            offset_minutes_hint=180,
            active_id_hint=1473,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_asset_normalization(self) -> None:
        self.assertEqual(canonical_asset("US2000_N"), canonical_asset("US2000:N"))
        self.assertEqual(canonical_asset("US2000_N"), canonical_asset("us2000_n"))

    def test_local_time_and_utc_parse(self) -> None:
        epoch, _ = parse_requested_time("2026-12-15 10:56", 180)
        self.assertEqual("2026-12-15T07:56:00+00:00", _iso(epoch))
        epoch_utc, _ = parse_requested_time("2026-12-15T07:56:00Z", 180)
        self.assertEqual(epoch, epoch_utc)
        _, time_only = parse_requested_time("10:56", 180)
        self.assertEqual((10, 56, 0.0), time_only)

    def test_reconstruct_1056_trade(self) -> None:
        result = reconstruct(
            self.env,
            "US2000_N",
            "2026-12-15 10:56",
            tick_walk_seconds=180,
        )
        verdict = result["verdict"]
        self.assertEqual("trade", result["resolution"]["kind"])
        self.assertEqual("CALL", verdict["side"])
        self.assertEqual(2640.68, verdict["entry_price"])
        self.assertEqual(2639.74, verdict["exit_price"])
        self.assertEqual(-1.0, verdict["profit"])
        self.assertEqual("loss", verdict["outcome"])
        signal = result["signal"]
        self.assertEqual(4, signal["event_id"])
        self.assertEqual("extreme_sweep", signal["event_name"])
        self.assertEqual("rotation", signal["reading"])
        self.assertEqual("low_3", signal["trigger_level"])
        self.assertAlmostEqual(0.6022409, signal["directional_probability"], places=6)
        self.assertAlmostEqual(0.5998387, signal["filter_probability"], places=6)
        self.assertEqual(0, result["chain"]["consecutive_losses"])
        self.assertEqual("chainF", result["chain"]["chain"])
        walk = result["tick_walk"]
        self.assertIn("tiny pause in a selloff", walk["summary"])
        self.assertIn("bounce failed immediately", walk["summary"])
        self.assertIn("0.4518", walk["summary"])
        self.assertIn("losing side", walk["summary"])
        self.assertEqual(180, walk["window_seconds"])
        self.assertLess(walk["net_change"], 0)
        cue = result["execution"]
        self.assertTrue(cue["clean"])
        self.assertEqual(14543538652, cue["option_id"])
        self.assertEqual(-0.01, round(cue["fill_slippage_points"], 2))
        self.assertEqual(3, len(cue["journal_events"]))
        same = result["candidates"]["same_trigger"]
        self.assertEqual(1, len(same))
        self.assertEqual("PUT", same[0]["direction"])
        self.assertFalse(same[0]["admitted"])
        self.assertTrue(same[0]["hypothetical_win"])

    def test_time_only_and_asset_alias(self) -> None:
        result = reconstruct(self.env, "1473", "10:56")
        self.assertEqual("2026-12-15 10:56:00.000", result["query"]["requested_time_local"])
        self.assertEqual(14543538652, result["verdict"]["option_id"])

    def test_candidate_mode_untraded(self) -> None:
        result = reconstruct(
            self.env,
            "US2000_N",
            "2026-12-15 10:52:03",
            candidate_only=True,
        )
        self.assertEqual("candidate", result["resolution"]["kind"])
        self.assertTrue(result["verdict"]["hypothetical"])
        self.assertEqual("candidate_only", result["execution"]["kind"])
        self.assertTrue(result["verdict"]["candidate_id"].endswith("00000020"))

    def test_store_ticks_fallback(self) -> None:
        (self.run_dir / "ticks.jsonl").unlink()
        tick_dir = self.data / "ticks" / ASSET
        tick_dir.mkdir(parents=True)
        path = tick_dir / "2026-12-15.csv"
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
            for row in _seed_ticks():
                writer.writerow([row["timestamp_ms"], row["price"], row["price"], row["price"], row["sequence"], "live"])
        result = reconstruct(self.env, ASSET, "2026-12-15 10:56")
        self.assertEqual("canonical_tick_store", result["sources"]["ticks_source"])
        self.assertIsNotNone(result["price"]["mfe_points"])

    def test_cli_json_and_write(self) -> None:
        out_dir = self.root / "out"
        buffer = io.StringIO()
        from unittest import mock

        with mock.patch.object(eval_cli, "ROOT", self.root):
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
                code = eval_cli.main(
                    [
                        "--asset",
                        ASSET,
                        "--time",
                        "2026-12-15 10:56",
                        "--json",
                        "--write",
                        "--output-dir",
                        str(out_dir),
                    ]
                )
        self.assertEqual(0, code)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(14543538652, payload["verdict"]["option_id"])
        self.assertEqual(1, len(list(out_dir.glob("*.md"))))
        self.assertEqual(1, len(list(out_dir.glob("*.json"))))

    def test_cli_missing_trade_returns_two(self) -> None:
        err = io.StringIO()
        from unittest import mock

        with mock.patch.object(eval_cli, "ROOT", self.root):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = eval_cli.main(
                    [
                        "--asset",
                        ASSET,
                        "--time",
                        "2026-12-15 10:30:00",
                    ]
                )
        self.assertEqual(2, code)
        self.assertIn("no trade found", err.getvalue())

    def _append_decision(self, row: dict) -> None:
        directory = self.data / "decisions" / "live" / RUN_ID
        directory.mkdir(parents=True, exist_ok=True)
        _write_jsonl(directory / "decisions.jsonl", [row])

    def test_manual_decision_journal_and_render(self) -> None:
        candidates_path = self.ledger_dir / "candidates.jsonl"
        rows = [json.loads(line) for line in candidates_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for row in rows:
            if row["candidate_id"].endswith("00000083"):
                row["probability"] = 0.543337
                row["score"] = 12.0
                row["directional_probability"] = None
                row["filter_probability"] = None
                row["filter_raw_score"] = None
                row["context_card"] = {
                    "schema_version": "1.1.0",
                    "candidate": {
                        "asset": ASSET,
                        "mode": "manual",
                        "event_id": 4,
                        "reading": "rotation",
                        "direction": "CALL",
                    },
                    "model_opinion": {
                        "manual": {
                            "mode": "manual",
                            "score": 12.0,
                            "probability": 0.543337,
                            "admitted": True,
                            "reason": "passed",
                        },
                        "trained": None,
                    },
                }
        _write_jsonl(candidates_path, rows)
        chosen_id = next(row["candidate_id"] for row in rows if row["candidate_id"].endswith("00000083"))
        self._append_decision(
            {
                "schema_version": "1.0.0",
                "decision_id": f"live-{RUN_ID}-d00000001",
                "candidate_id": chosen_id,
                "run_id": RUN_ID,
                "source": "live",
                "timestamp": TRIGGER,
                "asset": ASSET,
                "entry_price": 2640.69,
                "event_id": 4,
                "reading": "rotation",
                "direction": "CALL",
                "direction_code": 1,
                "trigger_level": "low_3",
                "workflow": "auto",
                "execution_policy": "live",
                "engine_mode": "manual",
                "decision_source": "manual_rubric",
                "action": "take",
                "primary_reason": "signal_selected",
                "reason_codes": ["signal_selected"],
                "scores": {"manual_score": 12.0, "total": 12, "max": 15},
                "probability_band": "edge_low_1",
                "manual_probability": 0.543337,
                "profile": {"profile_id": "aggressive", "asset": ASSET},
                "condition": {
                    "key": "volatility.state=active",
                    "action": "allow",
                    "facts": {"volatility.state": "active"},
                },
                "playbook": {
                    "id": "pb-e1-rotation-responsive-fade",
                    "status": "production",
                    "decision": "pass",
                    "probability_estimate": 0.543337,
                },
                "candidate_rank": 1,
                "clear_winner": True,
                "signal_conflict": False,
                "context_card": rows[-1].get("context_card"),
            }
        )
        # Exercise risk decision rendering too.
        trades_path = self.run_dir / "trades.jsonl"
        trade_rows = [
            json.loads(line)
            for line in trades_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        for row in trade_rows:
            row["signal_context"] = dict(row.get("signal_context") or {})
            row["signal_context"]["risk_decision"] = {
                "stake_mode": "fixed",
                "base_stake": 1.0,
                "stake": 1.0,
                "multiplier": 1.0,
                "level": 1,
                "reason": "fixed",
                "probability_used": 0.543337,
                "probability_source": "manual",
                "probability_band": "edge_low_1",
                "band_cap": 1.0,
                "conviction": 0.0,
                "cap_applied": None,
            }
        _write_jsonl(trades_path, trade_rows)

        result = reconstruct(
            self.env, ASSET, "2026-12-15 10:56", tick_walk_seconds=180
        )
        self.assertEqual("manual", result["engine"]["mode"])
        self.assertEqual("manual_rubric", result["engine"]["decision_source"])
        decision = result["decision_journal"]
        self.assertEqual("take", decision["action"])
        self.assertEqual("manual", decision["engine_mode"])
        self.assertEqual("aggressive", decision["profile_id"])
        self.assertEqual("edge_low_1", decision["probability_band"])
        self.assertEqual("pb-e1-rotation-responsive-fade", decision["playbook_id"])
        self.assertAlmostEqual(0.543337, result["signal"]["manual_probability"], places=6)
        self.assertIsNone(result["signal"]["filter_probability"])
        self.assertIsNone(result["model_receipt"])
        self.assertFalse(result["model"]["attribution"]["available"])
        self.assertIn("manual mode", result["model"]["attribution"]["reason"])
        self.assertTrue(result["sources"]["decision_journal"])
        text = render_text(result)
        self.assertIn("Engine         mode=manual decision_source=manual_rubric", text)
        self.assertIn("Manual probability", text)
        self.assertIn("DECISION JOURNAL", text)
        self.assertIn("profile=aggressive", text)
        self.assertIn("RISK ENGINE DECISION", text)
        self.assertIn("Manual engine decision", text)
        markdown = render_markdown(result)
        self.assertIn("## Decision journal", markdown)
        self.assertIn("aggressive", markdown)
        self.assertNotIn("## Model receipt (generic)", markdown)

    def test_trained_v5_model_receipt_attribution_and_render(self) -> None:
        root = Path(__file__).resolve().parents[1]
        artifact = root / "tests" / "fixtures" / "v5_fixture_models" / "US2000_N" / "v5-fixture"
        manifest = root / "tests" / "fixtures" / "v5_fixture_manifests" / "US2000_N.json"
        run_meta = json.loads((self.run_dir / "run.json").read_text(encoding="utf-8"))
        run_meta["package"] = {
            "artifact_path": str(artifact),
            "manifest": str(manifest),
            "promotion_scope": "paper",
            "version": "v5-fixture",
        }
        (self.run_dir / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
        candidates_path = self.ledger_dir / "candidates.jsonl"
        rows = [json.loads(line) for line in candidates_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        chosen_id = ""
        features = {name: 0.0 for name in V5_FEATURE_NAMES}
        features["walk_evidence_alignment"] = 0.5
        features["playbook_total_score"] = 9.0
        receipt = {
            "model_id": "v5:US2000_N:v5-fixture",
            "version": "v5-fixture",
            "model_generation": "v5",
            "artifact_schema_version": 8,
            "target": "win_60s",
            "probability": 0.81,
            "rank_score": 0.81,
            "feature_schema_version": "v5.0.0",
            "calibration": {"method": "isotonic", "x": [0.0, 1.0], "y": [0.0, 1.0]},
            "threshold": 0.3,
            "attribution": {
                "directional_probability": 0.8,
                "filter_raw_score": 0.79,
                "filter_probability": 0.81,
            },
        }
        for row in rows:
            if row["candidate_id"].endswith("00000083"):
                chosen_id = row["candidate_id"]
                row["v5_features"] = dict(features)
                row["model_features"] = dict(features)
                row["directional_probability"] = 0.8
                row["filter_raw_score"] = 0.79
                row["filter_probability"] = 0.81
                row["min_score"] = 0.3
                row["model_receipt"] = receipt
                row["context_card"] = {
                    "schema_version": "1.1.0",
                    "candidate": {
                        "asset": ASSET,
                        "mode": "trained",
                        "event_id": 4,
                        "reading": "rotation",
                        "direction": "CALL",
                    },
                    "model_opinion": {"manual": None, "trained": {"model_receipt": receipt}},
                }
        _write_jsonl(candidates_path, rows)
        self._append_decision(
            {
                "schema_version": "1.0.0",
                "decision_id": f"live-{RUN_ID}-d00000002",
                "candidate_id": chosen_id,
                "run_id": RUN_ID,
                "source": "live",
                "timestamp": TRIGGER,
                "asset": ASSET,
                "entry_price": 2640.69,
                "event_id": 4,
                "reading": "rotation",
                "direction": "CALL",
                "direction_code": 1,
                "trigger_level": "low_3",
                "workflow": "auto",
                "execution_policy": "live",
                "engine_mode": "trained",
                "decision_source": "trained_model",
                "action": "take",
                "primary_reason": "signal_selected",
                "reason_codes": ["signal_selected"],
                "scores": {"total": 9, "max": 15},
                "probability_band": "edge_high_2",
                "manual_probability": 0.81,
                "candidate_rank": 1,
                "clear_winner": True,
                "signal_conflict": False,
                "model_receipt": receipt,
            }
        )
        result = reconstruct(
            self.env, ASSET, "2026-12-15 10:56", tick_walk_seconds=180
        )
        self.assertEqual("trained", result["engine"]["mode"])
        self.assertEqual("trained_model", result["engine"]["decision_source"])
        self.assertEqual(0.81, result["model_receipt"]["probability"])
        self.assertEqual("v5", result["model_receipt"]["model_generation"])
        self.assertEqual("v5", result["model"]["package"]["model_generation"])
        self.assertEqual(8, result["model"]["package"]["artifact_schema_version"])
        self.assertEqual("v5.0.0", result["model"]["package"]["feature_schema_version"])
        self.assertTrue(result["model"]["attribution"]["available"])
        self.assertTrue(result["model"]["attribution"]["directional"]["available"])
        self.assertTrue(result["model"]["attribution"]["filter"]["available"])
        self.assertEqual("take", result["decision_journal"]["action"])
        self.assertEqual("trained", result["decision_journal"]["engine_mode"])
        text = render_text(result)
        self.assertIn("Engine         mode=trained decision_source=trained_model", text)
        self.assertIn("MODEL RECEIPT (GENERIC)", text)
        self.assertIn("generation=v5 schema=8 feature_schema=v5.0.0", text)
        self.assertIn("DECISION JOURNAL", text)
        markdown = render_markdown(result)
        self.assertIn("## Model receipt (generic)", markdown)
        self.assertIn("generation=v5", markdown)
        self.assertIn("## Decision journal", markdown)

    def test_tool_hub_registration(self) -> None:
        self.assertIn("eval_trade", hub.COMMANDS)
        self.assertIn("eval_trade", hub.usage())

    def test_no_network_imports(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for relative in (
            "engines/research/trade_reconstruction.py",
            "tools/eval_trade/cli.py",
        ):
            text = (root / relative).read_text(encoding="utf-8")
            for forbidden in ("iqoption_api", "websockets", "requests", "httpx", "socket"):
                self.assertNotIn(f"import {forbidden}", text)
                self.assertNotIn(f"from {forbidden}", text)


class AttributionTest(unittest.TestCase):
    def test_logistic_attribution_matches_probability(self) -> None:
        scaler = SimpleNamespace(mean_=[1.0, 2.0], scale_=[2.0, 4.0])
        classifier = SimpleNamespace(coef_=[[0.5, -0.75]], intercept_=[0.1])
        model = SimpleNamespace(steps=[("standardscaler", scaler), ("logisticregression", classifier)])
        result = _logistic_attribution(
            model,
            ["a", "b"],
            {"a": 3.0, "b": 6.0},
            {"a": 1.0, "b": 2.0},
        )
        self.assertTrue(result["available"])
        # z = [1, 1], contributions = [0.5, -0.75], logit = 0.1 + 0.5 - 0.75 = -0.15
        self.assertAlmostEqual(-0.15, result["logit"], places=6)
        expected = 1.0 / (1.0 + 2.718281828459045 ** (-(-0.15)))
        self.assertAlmostEqual(expected, result["reconstructed_probability"], places=5)
        self.assertEqual("a", result["top_positive"][0]["feature"])
        self.assertEqual("b", result["top_negative"][0]["feature"])


if __name__ == "__main__":
    unittest.main()
