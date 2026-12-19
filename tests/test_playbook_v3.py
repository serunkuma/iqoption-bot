"""V6 label contract, event dataset, and v3 playbook/scorecard tests."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from engines.execution.models import TradeRecord
from engines.signal.event_driven.playbook_v3 import (
    DEFAULT_EV_BANDS,
    build_playbook_v3,
    evaluate_playbook,
    load_bundle,
    verify_bundle,
)
from engines.signal.event_driven.v6_event_dataset import build_event_dataset
from engines.signal.event_driven.v6_features import (
    V6_FEATURE_SCHEMA_VERSION,
    extract_v6_features,
    feature_block,
)
from engines.signal.event_driven.v6_handoff import (
    HANDOFF_CONTRACT_VERSION,
    bundle_identity,
    handoff_contract,
    score_candidate,
)
from engines.signal.event_driven.v6_labels import (
    LABEL_CONTRACT_VERSION,
    TickStoreResolver,
    evaluate_label_fidelity,
    expected_value,
    fidelity_matrix,
    normalize_broker_result,
    resolve_proxy_label,
)


def _ts(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: float = 0.0) -> float:
    return datetime(year, month, day, hour, minute, int(second), tzinfo=timezone.utc).timestamp() + (second - int(second))


def _write_ticks(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
        for stamp, price in rows:
            writer.writerow([int(round(stamp * 1000)), price, price, price, 1, "live"])


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, separators=(",", ":")) for row in rows) + "\n",
        encoding="utf-8",
    )


class V6LabelContractTest(unittest.TestCase):
    def test_proxy_latency_adjustment_outcomes_and_draw(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _ts(2026, 12, 18, 12, 0, 0)
            day = "2026-12-18"
            asset = "AAA"
            # Entry tick after latency 0.3s at 100; expiry tick after +60.3s.
            _write_ticks(
                root / asset / f"{day}.csv",
                [
                    (base + 0.35, 100.0),
                    (base + 60.35, 102.0),
                    (base + 120.35, 99.0),
                    (base + 180.35, 99.0),
                ],
            )
            resolver = TickStoreResolver(root)
            win = resolve_proxy_label(
                resolver,
                asset=asset,
                timestamp=base,
                entry_price=100.0,
                direction_code=1,
                latency_seconds=0.3,
            )
            self.assertFalse(win.missing)
            self.assertEqual("win", win.outcome)
            self.assertEqual(100.0, win.entry_price)
            self.assertEqual(102.0, win.label_price)
            self.assertAlmostEqual(base + 60.3, win.label_expiry, places=6)
            self.assertIn("first_at_or_after", win.method)
            # CALL at next expiry 99 -> loss.
            loss = resolve_proxy_label(
                resolver,
                asset=asset,
                timestamp=base + 60.0,
                entry_price=102.0,
                direction_code=1,
                latency_seconds=0.3,
            )
            self.assertEqual("loss", loss.outcome)
            # Draw when entry equals exit.
            draw = resolve_proxy_label(
                resolver,
                asset=asset,
                timestamp=base + 120.0,
                entry_price=99.0,
                direction_code=-1,
                latency_seconds=0.3,
            )
            self.assertEqual("draw", draw.outcome)
            self.assertEqual(0.0, draw.delta_price)
            missing = resolve_proxy_label(
                resolver,
                asset="NO_TICKS",
                timestamp=base,
                entry_price=100.0,
                direction_code=1,
            )
            self.assertTrue(missing.missing)

    def test_broker_normalization_ev_and_fidelity_matrix(self) -> None:
        self.assertEqual("loss", normalize_broker_result("loose"))
        self.assertEqual("draw", normalize_broker_result("equal"))
        self.assertEqual("draw", normalize_broker_result("tie"))
        self.assertIsNone(normalize_broker_result("unknown"))
        self.assertAlmostEqual(0.0, expected_value(0.5, 1.0))
        self.assertAlmostEqual(-0.075, expected_value(0.5, 0.85))
        matrix = fidelity_matrix([("win", "win"), ("loss", "win"), ("draw", "draw")])
        self.assertEqual(3, matrix["compared"])
        self.assertEqual(2, matrix["matched"])
        self.assertAlmostEqual(0.333333, matrix["mismatch_rate"], places=6)

    def test_evaluate_label_fidelity_reports_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = _ts(2026, 12, 18, 12, 0, 0)
            _write_ticks(
                root / "AAA" / "2026-12-18.csv",
                [(base + 0.35, 100.0), (base + 60.35, 102.0)],
            )
            resolver = TickStoreResolver(root)
            report = evaluate_label_fidelity(
                [
                    {
                        "asset": "AAA",
                        "timestamp": base,
                        "entry_price": 100.0,
                        "direction_code": 1,
                        "broker_outcome": "win",
                        "broker_entry_price": 100.0,
                        "broker_expiry": base + 60.0,
                    }
                ],
                resolver,
            )
            self.assertEqual(LABEL_CONTRACT_VERSION, report["contract_version"])
            self.assertEqual(1, report["proxy_comparisons"])
            self.assertIn("latency_proxy", report["variants"])


class V6FeatureWarehouseTest(unittest.TestCase):
    def _row(self):
        return {
            "event_id": 3,
            "reading": "rotation",
            "direction": "CALL",
            "trigger_level": "poc_3",
            "entry_price": 100.0,
            "levels": {"atr_7": 1.0, "poc_3": 99.0, "vah_3": 101.0, "val_3": 98.0},
            "model_features": {
                "event_id_3": 1.0,
                "event_zone_3": 3.0,
                "side_call": 1.0,
                "playbook_total_score": 9.0,
                "cc_position_inside_value": 1.0,
                "path_available": 1.0,
                "walk_available": 1.0,
            },
            "context_card": {
                "location": {
                    "available": True,
                    "position_vs_value": "inside_value",
                    "zone_3": 3.0,
                    "distances_atr": {"dist_poc_3_atr": -0.05},
                },
                "auction_state": {
                    "available": True,
                    "label": "balance",
                    "evidence": {"va_overlap_3v7": 0.95},
                },
                "structure": {
                    "available": True,
                    "short_term": "mixed",
                    "breakout_state": "none",
                    "failed_breakout": False,
                },
                "volatility": {
                    "available": True,
                    "state": "active",
                    "recent_range_ratio": 0.87,
                },
                "session": {
                    "available": True,
                    "phase": "midday",
                    "minutes_since_open": 500.0,
                },
                "path": {
                    "available": True,
                    "path_ticks_used": 5,
                    "features": {"path_efficiency_favorable": 0.4},
                },
                "tick_walk_180s": {
                    "available": True,
                    "net_move_atr3": 0.35,
                    "range_position": 0.55,
                    "trend_label": "drifted_higher",
                },
            },
        }

    def test_extractor_is_deterministic_causal_and_blocks_are_mapped(self) -> None:
        row = self._row()
        first = extract_v6_features(row)
        second = extract_v6_features(json.loads(json.dumps(row)))
        self.assertEqual(first, second)
        self.assertEqual(1.0, first["evt_event_id_3"])
        self.assertEqual(1.0, first["cc_position_inside_value"])
        self.assertEqual(1.0, first["cc_auction_label_balance"])
        self.assertEqual(1.0, first["cc_short_term_mixed"])
        self.assertEqual(1.0, first["cc_volatility_state_active"])
        self.assertEqual(1.0, first["cc_session_phase_midday"])
        self.assertEqual(1.0, first["walk_trend_label_drifted_higher"])
        self.assertIn("level_poc_3_atr", first)
        # Old playbook outputs and duplicate context/path/walk copies are not
        # inputs to the outcome-derived v6 feature warehouse.
        self.assertNotIn("evt_playbook_total_score", first)
        self.assertNotIn("evt_cc_position_inside_value", first)
        self.assertNotIn("evt_path_available", first)
        self.assertNotIn("evt_walk_available", first)
        self.assertEqual(1.0, first["cc_position_inside_value"])
        self.assertEqual(1.0, first["cc_path_available"])
        self.assertEqual(1.0, first["walk_available"])
        # Outcome/label/future fields must never affect features.
        contaminated = dict(row)
        contaminated.update(
            {
                "outcome": "win",
                "label": {"outcome": "win", "price": 999.0},
                "label_timestamp": 999999.0,
                "future_price": 12345.0,
                "context_card": dict(row["context_card"], model_opinion={"foo": 1.0}),
            }
        )
        self.assertEqual(first, extract_v6_features(contaminated))
        self.assertEqual("path_180s", feature_block("walk_net_move_atr3"))
        self.assertEqual("path_180s", feature_block("cc_path_efficiency_favorable"))
        self.assertEqual("auction_location", feature_block("cc_position_inside_value"))
        self.assertEqual("structure", feature_block("cc_breakout_none"))
        self.assertEqual("volatility_session", feature_block("cc_session_phase_midday"))

    def test_schema_version_constant(self) -> None:
        self.assertEqual("v6.0.0", V6_FEATURE_SCHEMA_VERSION)
        TradeRecord(
            trade_id="t",
            asset="AAA",
            direction="CALL",
            signal_entry_price=100.0,
            entry_price=100.1,
            entry_time=1.0,
            expiry_time=61.0,
            stake=1.0,
            payout=0.85,
        ).to_row()
        row = TradeRecord(
            trade_id="t",
            asset="AAA",
            direction="CALL",
            signal_entry_price=100.0,
            entry_price=100.1,
            entry_time=1.0,
            expiry_time=61.0,
            stake=1.0,
            payout=0.85,
            signal_timestamp=0.9,
            broker_created_ms=1250,
            broker_accepted_at=1.25,
            fill_latency_seconds=0.35,
        ).to_row()
        self.assertEqual(0.9, row["signal_timestamp"])
        self.assertEqual(1250, row["broker_created_ms"])
        self.assertEqual(1.25, row["broker_accepted_at"])
        self.assertEqual(0.35, row["fill_latency_seconds"])


class V6EventDatasetTest(unittest.TestCase):
    def test_grouping_broker_primary_and_proxy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = "2026-12-17"
            base = _ts(2026, 12, 17, 12, 0, 0)
            _write_ticks(
                root / "ticks" / "AAA" / f"{day}.csv",
                [
                    (base + 0.35, 100.0),
                    (base + 60.35, 102.0),
                    (base + 120.35, 99.0),
                ],
            )
            context = {
                "location": {"available": True, "position_vs_value": "inside_value"},
                "tick_walk_180s": {"available": True, "net_move_atr3": 0.2},
            }
            candidates = [
                {
                    "candidate_id": "c-call",
                    "asset": "AAA",
                    "timestamp": base,
                    "event_id": 1,
                    "reading": "rotation",
                    "direction": "CALL",
                    "direction_code": 1,
                    "trigger_level": "poc_3",
                    "entry_price": 100.0,
                    "payout_rate": 0.85,
                    "context_card": context,
                    "model_features": {"event_id_1": 1.0},
                },
                {
                    "candidate_id": "c-put",
                    "asset": "AAA",
                    "timestamp": base,
                    "event_id": 1,
                    "reading": "continuation",
                    "direction": "PUT",
                    "direction_code": -1,
                    "trigger_level": "poc_3",
                    "entry_price": 100.0,
                    "context_card": context,
                    "model_features": {"event_id_1": 1.0},
                },
            ]
            _write_jsonl(root / "ledger" / "demo" / "run1" / "candidates.jsonl", candidates)
            _write_jsonl(
                root / "runs" / "run1" / "trades.jsonl",
                [
                    {
                        "trade_id": "t1",
                        "event": "settlement",
                        "outcome": "loss",
                        "profit": -1.0,
                        "entry_price": 100.2,
                        "exit_price": 99.0,
                        "broker_expiry": base + 60,
                        "signal_context": {"candidate_id": "c-put"},
                    }
                ],
            )
            output = root / "out" / "events.jsonl"
            report = build_event_dataset(
                ledger_root=root / "ledger",
                tick_root=root / "ticks",
                runs_root=root / "runs",
                payout_root=root / "none",
                model_root=root / "none",
                output_path=output,
                report_path=root / "report.json",
                latency_seconds=0.3,
                validation_day="2026-12-18",
            )
            self.assertEqual(1, report["dataset_rows"])
            self.assertEqual(2, report["totals"]["arms"])
            events = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(1, len(events))
            event = events[0]
            self.assertEqual("discovery", event["split"])
            self.assertEqual(2, len(event["arms"]))
            self.assertEqual({"pb-e1-rotation", "pb-e1-continuation"}, {arm["family_id"] for arm in event["arms"]})
            by_candidate = {arm["candidate_id"]: arm for arm in event["arms"]}
            # PUT resolves as broker loss even though proxy at expiry for PUT from 102->? is different.
            self.assertEqual("broker", by_candidate["c-put"]["label_source"])
            self.assertEqual("loss", by_candidate["c-put"]["outcome"])
            self.assertEqual("tick_proxy", by_candidate["c-call"]["label_source"])
            self.assertEqual("win", by_candidate["c-call"]["outcome"])
            self.assertEqual(LABEL_CONTRACT_VERSION, event["label_contract_version"])
            self.assertEqual(report["dataset_sha256"], report["dataset_sha256"])


class V3PlaybookScorecardTest(unittest.TestCase):
    def _build_synthetic_dataset(self, path: Path) -> None:
        events = []
        # Discovery: 60 events with binary causal signal, balanced outcomes.
        for idx in range(60):
            ts = _ts(2026, 12, 17, 0, 0, 0) + idx * 60.0
            high = idx % 2 == 0
            outcome = "win" if high else "loss"
            events.append(
                {
                    "event_group_id": f"ev-d-{idx}",
                    "asset": "AAA",
                    "timestamp": ts,
                    "session_day": "2026-12-17",
                    "event_id": 1,
                    "split": "discovery",
                    "arms": [
                        {
                            "candidate_id": f"c-d-{idx}",
                            "reading": "rotation" if high else "continuation",
                            "direction": "CALL",
                            "direction_code": 1,
                            "trigger_level": "poc_3",
                            "family_id": f"pb-e1-{'rotation' if high else 'continuation'}",
                            "payout_rate": 0.86,
                            "entry_price": 100.0,
                            "outcome": outcome,
                            "label_source": "tick_proxy",
                            "features": {
                                "walk_signal": 1.0 if high else 0.0,
                                "cc_auction_label_probe": 1.0 if high else 0.0,
                            },
                        }
                    ],
                }
            )
        # Validation: 30 untouched events with the same true relation.
        for idx in range(30):
            ts = _ts(2026, 12, 18, 0, 0, 0) + idx * 60.0
            high = idx % 2 == 0
            outcome = "win" if high else "loss"
            events.append(
                {
                    "event_group_id": f"ev-v-{idx}",
                    "asset": "AAA",
                    "timestamp": ts,
                    "session_day": "2026-12-18",
                    "event_id": 1,
                    "split": "validation",
                    "arms": [
                        {
                            "candidate_id": f"c-v-{idx}",
                            "reading": "rotation" if high else "continuation",
                            "direction": "CALL",
                            "direction_code": 1,
                            "trigger_level": "poc_3",
                            "family_id": f"pb-e1-{'rotation' if high else 'continuation'}",
                            "payout_rate": 0.86,
                            "entry_price": 100.0,
                            "outcome": outcome,
                            "label_source": "tick_proxy",
                            "features": {
                                "walk_signal": 1.0 if high else 0.0,
                                "cc_auction_label_probe": 1.0 if high else 0.0,
                            },
                        }
                    ],
                }
            )
        _write_jsonl(path, events)

    def test_build_verify_score_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / "dataset.jsonl"
            self._build_synthetic_dataset(dataset)
            bundle_dir = root / "bundle"
            summary = build_playbook_v3(
                dataset_path=dataset,
                bundle_dir=bundle_dir,
                report_dir=root / "reports",
                min_support=10,
                min_blocks=1,
                min_validation_events=10,
                min_selected_validation_events=5,
            )
            self.assertTrue(summary["production_ready"])
            self.assertEqual("holdout_positive", summary["evidence_status"])
            self.assertGreaterEqual(summary["axes"], 1)
            verified = verify_bundle(bundle_dir)
            self.assertTrue(verified["ok"], verified["issues"])
            bundle = load_bundle(bundle_dir)
            features = {"walk_signal": 1.0, "cc_auction_label_probe": 1.0}
            score = evaluate_playbook(
                bundle["playbook"],
                bundle["scorecard"],
                DEFAULT_EV_BANDS,
                features,
                0.86,
                require_production_evidence=True,
                evidence_status=bundle["manifest"]["evidence_status"],
            )
            self.assertGreater(score["probability"], 0.5)
            self.assertGreater(score["expected_value"], 0.0)
            self.assertEqual("allow", score["admission"])
            low = evaluate_playbook(
                bundle["playbook"],
                bundle["scorecard"],
                DEFAULT_EV_BANDS,
                {"walk_signal": 0.0, "cc_auction_label_probe": 0.0},
                0.86,
                require_production_evidence=True,
                evidence_status=bundle["manifest"]["evidence_status"],
            )
            self.assertLess(low["probability"], score["probability"])
            # Tampered bundle must fail verification.
            (bundle_dir / "playbook.json").write_text("{}", encoding="utf-8")
            tampered = verify_bundle(bundle_dir)
            self.assertFalse(tampered["ok"])
            self.assertTrue(any("sha256 mismatch" in item for item in tampered["issues"]))

    def test_evidence_gate_denies_unvalidated_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dataset = root / "dataset.jsonl"
            self._build_synthetic_dataset(dataset)
            # Add inverse validation outcomes so holdout fails while discovery still fits.
            rows = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
            for row in rows:
                if row["split"] == "validation":
                    row["arms"][0]["outcome"] = "loss" if row["arms"][0]["outcome"] == "win" else "win"
            _write_jsonl(dataset, rows)
            bundle_dir = root / "bundle"
            summary = build_playbook_v3(
                dataset_path=dataset,
                bundle_dir=bundle_dir,
                min_support=10,
                min_blocks=1,
                min_validation_events=10,
                min_selected_validation_events=5,
            )
            self.assertFalse(summary["production_ready"])
            self.assertIn(summary["evidence_status"], ("validation_failed", "insufficient_validation"))
            bundle = load_bundle(bundle_dir)
            denied = evaluate_playbook(
                bundle["playbook"],
                bundle["scorecard"],
                DEFAULT_EV_BANDS,
                {"walk_signal": 1.0},
                0.86,
                require_production_evidence=True,
                evidence_status=bundle["manifest"]["evidence_status"],
            )
            self.assertEqual("deny", denied["admission"])


class V6HandoffContractTest(unittest.TestCase):
    def test_real_bundle_identity_contract_and_fail_closed_scoring(self) -> None:
        root = Path(__file__).resolve().parents[1]
        bundle_dir = root / "config" / "playbooks" / "v3"
        identity = bundle_identity(bundle_dir)
        self.assertEqual("iq-event-playbook-v3", identity["bundle_id"])
        self.assertEqual("3.0.0", identity["schema_version"])
        self.assertEqual("v6.0.0", identity["feature_schema_version"])
        self.assertEqual("v6.0.0", identity["label_contract_version"])
        self.assertIn(identity["evidence_status"], ("holdout_positive", "validation_failed", "insufficient_validation", "discovery_only"))
        contract = handoff_contract()
        self.assertEqual(HANDOFF_CONTRACT_VERSION, contract["contract_version"])
        self.assertEqual("not_implemented", contract["manual_v6_profile"]["status"])
        self.assertEqual("not_implemented", contract["trained_v6_package"]["status"])
        self.assertEqual("not_implemented", contract["risk_layer"]["status"])
        self.assertIn("playbook_bundle_sha256", contract["manual_v6_profile"]["required_fields"])
        bundle = load_bundle(bundle_dir)
        candidate = {
            "event_id": 1,
            "reading": "rotation",
            "direction": "CALL",
            "trigger_level": "poc_3",
            "entry_price": 100.0,
            "levels": {"atr_7": 1.0, "poc_3": 99.0},
            "model_features": {"event_id_1": 1.0, "event_zone_3": 1.0},
            "context_card": {
                "location": {"available": True, "position_vs_value": "inside_value"},
                "auction_state": {"available": True, "label": "balance"},
                "structure": {"available": True, "short_term": "mixed", "breakout_state": "none"},
                "volatility": {"available": True, "state": "contracting"},
                "session": {"available": True, "phase": "midday"},
                "path": {"available": True, "features": {"efficiency_favorable": 0.5}},
                "tick_walk_180s": {"available": True, "net_move_atr3": 0.1},
            },
        }
        result = score_candidate(
            bundle, candidate, 0.86, require_production_evidence=True
        )
        self.assertEqual(HANDOFF_CONTRACT_VERSION, result["handoff_contract_version"])
        self.assertEqual("v6.0.0", result["feature_schema_version"])
        self.assertEqual("deny", result["evaluation"]["admission"])
        self.assertIn("score", result["evaluation"])


if __name__ == "__main__":
    unittest.main()
