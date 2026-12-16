"""Tests for the runtime playbook matcher and matcher-policy overlay."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from engines.signal.event_driven.playbook_matcher import (
    PlaybookMatcher,
    flatten_candidate,
    load_bundle,
    load_matcher_policy,
)
from tests.event_helpers import (
    build_context,
    decision_features,
    decision_levels,
    make_candles,
    make_event,
    make_window,
)
from tests.test_event_package import FakePackage, snapshot_and_event
from tests.paper_helpers import write_settings
from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.hour_auction import HourAuctionBuilder
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import WeightedDecisionEngine
from engines.signal.event_driven.trigger import TriggerEngine
from types import SimpleNamespace


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _temp_bundle(root: Path, *, status: str = "production") -> Path:
    if status == "validated":
        status = "production"
    bundle_dir = root / "config" / "playbooks" / "t1"
    playbook = {
        "schema_version": "2.0.0",
        "playbook_id": "test-playbook",
        "version": "t1",
        "status": "production",
        "scorecard_ref": {"scorecard_id": "test-scorecard", "scorecard_version": "v2"},
        "bands_ref": {"bands_id": "iq-probability-bands", "bands_version": "v2"},
        "global_vetoes": [
            {"id": "auction_state_unclear", "field": "auction_state.label", "op": "eq", "value": "unclear"},
            {"id": "volatility_dead", "field": "volatility.state", "op": "eq", "value": "dead"},
            {"id": "missing_180s_walk", "field": "tick_walk_180s.available", "op": "is_false"},
        ],
        "playbooks": [
            {
                "id": "pb-test",
                "name": "Test playbook",
                "status": status,
                "confidence": "medium" if status == "production" else "low",
                "priority": 10,
                "dna": {
                    "event_ids": [4],
                    "readings": ["rotation"],
                    "trigger_levels": ["high_3", "low_3"],
                    "directions": ["CALL", "PUT"],
                },
                "match": {"all": [{"field": "auction_state.label", "op": "in", "value": ["probe", "rejection"]}]},
                "vetoes": [],
                "required_evidence": {"context": ["test"], "trigger": ["test"]},
                "invalidation": "Test invalidation",
                "scorecard_ref": {"scorecard_id": "test-scorecard", "scorecard_version": "v2"},
            }
        ],
    }
    scorecard = {
        "schema_version": "2.0.0",
        "scorecard_id": "test-scorecard",
        "scorecard_version": "v2",
        "playbook_id": "test-playbook",
        "playbook_version": "t1",
        "payout_rate": 0.86,
        "breakeven": 0.537634,
        "total_max_score": 15,
        "axes": [
            {
                "id": "location",
                "name": "Test axis",
                "max_score": 15,
                "question": "Test?",
                "components": [
                    {
                        "id": "test_component",
                        "points": 15,
                        "when": {
                            "field": "auction_state.label",
                            "op": "eq",
                            "value": "probe",
                        },
                    }
                ],
            }
        ],
    }
    bands = [
        {"id": "below_breakeven", "min_probability": 0.0, "cap": 1.0, "admission": "deny"},
        {"id": "edge_low_1", "min_probability": 0.537634, "cap": 1.0, "admission": "allow_fixed"},
        {"id": "edge_low_2", "min_probability": 0.555, "cap": 1.0, "admission": "allow_fixed"},
        {"id": "edge_low_3", "min_probability": 0.57, "cap": 1.0, "admission": "allow_fixed"},
        {"id": "edge_moderate_1", "min_probability": 0.585, "cap": 1.25, "admission": "allow"},
        {"id": "edge_moderate_2", "min_probability": 0.60, "cap": 1.5, "admission": "allow"},
        {"id": "edge_high_1", "min_probability": 0.62, "cap": 1.75, "admission": "allow"},
        {"id": "edge_high_2", "min_probability": 0.65, "cap": 2.0, "admission": "allow"},
    ]
    bands_payload = {
        "schema_version": "2.0.0",
        "bands_id": "iq-probability-bands",
        "version": "v2",
        "canonical_ids": [band["id"] for band in bands],
        "bands": bands,
        "derivation": {"basis": "test"},
    }
    pb_path = bundle_dir / "playbook.json"
    sc_path = bundle_dir / "scorecard.json"
    bands_path = bundle_dir / "bands.json"
    _write_json(pb_path, playbook)
    _write_json(sc_path, scorecard)
    _write_json(bands_path, bands_payload)
    _write_json(
        bundle_dir / "manifest.json",
        {
            "schema_version": "2.0.0",
            "playbook_id": "test-playbook-t1",
            "version": "t1",
            "status": "production",
            "playbook_sha256": _hash(pb_path),
            "scorecard_sha256": _hash(sc_path),
            "bands_sha256": _hash(bands_path),
        },
    )
    return bundle_dir


def _test_profile_calibration(family_offset: int = 0):
    probabilities = {
        str(score): round(0.45 + score * 0.014, 6) for score in range(16)
    }
    probabilities["15"] = 0.66
    return {
        "method": "score_beta_binomial_pava_plus_family_offsets",
        "fitted_on_split": "discovery",
        "fitted_on_asset": "TEST",
        "prior_strength": 20.0,
        "prior_mean": 0.5,
        "probabilities_by_total": probabilities,
        "family_offsets": {"pb-test": int(family_offset)},
        "support": {},
        "day_blocked_oof": {"n": 100, "brier": 0.25},
        "derivation": {"source_split": "discovery"},
        "calibration_id": "test-profile-calibration",
        "payout_rate": 0.86,
        "breakeven": 0.537634,
    }


def _flat_row(**overrides):
    row = {
        "event_id": 4,
        "reading": "rotation",
        "direction": "PUT",
        "trigger_level": "high_3",
        "auction_state.label": "probe",
        "location.available": True,
        "location.position_vs_value": "above_value",
        "location.zone_3": 6.0,
        "location.range_pos_8": 0.9,
        "location.outside_value_atr": 0.4,
        "location.distances_atr.dist_poc_3_atr": 0.8,
        "location.distances_atr.dist_vah_3_atr": 0.2,
        "location.distances_atr.dist_val_3_atr": 1.2,
        "location.distances_atr.dist_high_3_atr": 0.3,
        "location.distances_atr.dist_low_3_atr": 1.4,
        "location.distances_atr.dist_high_7_atr": 0.5,
        "location.distances_atr.dist_low_7_atr": 1.6,
        "auction_state.available": True,
        "auction_state.label": "probe",
        "auction_state.evidence.va_overlap_3v7": 0.3,
        "auction_state.evidence.poc_migration_3v7": 0.1,
        "auction_state.evidence.acceptance_time_ratio": 0.2,
        "auction_state.evidence.time_outside_value_8": 0.8,
        "auction_state.evidence.roc_3": 0.1,
        "auction_state.evidence.roc_7": 0.2,
        "structure.available": True,
        "structure.short_term": "mixed",
        "structure.breakout_state": "breaking_up",
        "structure.failed_breakout": False,
        "structure.poc_migration_3v7": 0.1,
        "structure.va_overlap_3v7": 0.3,
        "structure.one_hour.ready": True,
        "structure.one_hour.break_direction": 1,
        "volatility.available": True,
        "volatility.state": "active",
        "volatility.atr_7_pct_price": 0.03,
        "volatility.recent_range_ratio": 1.1,
        "volatility.range_3_atr": 1.2,
        "session.available": True,
        "session.phase": "midday",
        "session.minutes_since_open": 300.0,
        "session.minutes_to_close": 600.0,
        "tick_walk_180s.available": True,
        "tick_walk_180s.window_seconds": 180,
        "tick_walk_180s.net_move_atr3": -0.6,
        "tick_walk_180s.range_position": 0.9,
        "tick_walk_180s.trend_persistence": 0.1,
        "tick_walk_180s.final_30s_impulse_atr3": -0.1,
        "tick_walk_180s.max_favorable_excursion_atr3": 0.1,
        "tick_walk_180s.max_adverse_excursion_atr3": -0.2,
        "tick_walk_180s.aligned_with_side": False,
        "tick_walk_180s.against_side": True,
        "tick_walk_180s.abs_net_move_atr3": 0.6,
        "path.available": True,
        "path_feature.path_last_tick_impulse_atr3": 0.1,
        "news_window": False,
    }
    # Include all path feature columns used by the playbook feature model.
    from engines.signal.event_driven.path_features import PATH_FEATURES

    for name in PATH_FEATURES:
        row.setdefault(f"path_feature.{name}", 0.0)
    row.update(overrides)
    return row


class MatcherBundleTest(unittest.TestCase):
    def test_load_bundle_verifies_hashes_and_detects_tamper(self) -> None:
        bundle = load_bundle("v2")
        self.assertEqual("iq-event-playbook-v2", bundle.playbook["playbook_id"])
        self.assertEqual(10, len(bundle.playbook["playbooks"]))
        self.assertEqual(8, len(bundle.bands["bands"]))
        with self.assertRaises(ValueError):
            load_bundle("v1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root)
            loaded = load_bundle("t1", repo_root=root)
            self.assertEqual("test-playbook", loaded.playbook["playbook_id"])
            scorecard = root / "config" / "playbooks" / "t1" / "scorecard.json"
            scorecard.write_text(scorecard.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_bundle("t1", repo_root=root)

    def test_scorecard_override_is_hashed_and_does_not_touch_frozen_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle_dir = _temp_bundle(root)
            frozen_hash = _hash(bundle_dir / "scorecard.json")
            override = root / "scorecard-tuned.json"
            payload = json.loads((bundle_dir / "scorecard.json").read_text(encoding="utf-8"))
            payload["note"] = "tuned-override"
            _write_json(override, payload)
            loaded = load_bundle("t1", repo_root=root, scorecard_path=override)
            self.assertTrue(loaded.scorecard_override)
            self.assertEqual(_hash(override), loaded.scorecard_sha256)
            self.assertEqual(frozen_hash, _hash(bundle_dir / "scorecard.json"))


class MatcherDecisionTest(unittest.TestCase):
    def test_maps_dna_and_exposes_setup_trigger_invalidation_and_sizing(self) -> None:
        row = _flat_row()
        matcher = PlaybookMatcher(
            load_bundle("v2"),
            load_matcher_policy(),
            profile_calibration=_test_profile_calibration(),
        )
        decision = matcher.evaluate_row(row, payout=0.86)
        self.assertEqual("pb-e4-rotation-liquidity-sweep-reversal", decision["playbook_id"])
        self.assertEqual("rotation", decision["candidate"]["reading"])
        self.assertIn("setup", decision)
        self.assertIn("trigger", decision)
        self.assertIn("invalidation", decision)
        self.assertIn("risk_expectancy", decision)
        self.assertIn("sizing", decision)
        self.assertIn("axes", decision["scorecard"])
        self.assertEqual("profile_calibration_table", decision["probability_source"])
        self.assertIn("effective_score", decision["scorecard"])
        self.assertIn("band_score_cutoffs", decision["scorecard"])
        self.assertTrue(decision["setup"]["reading_appropriate"])

    def test_policy_overlay_vetoes_news_and_middle_of_range(self) -> None:
        policy_path = Path(__file__).resolve().parents[1] / "config" / "playbooks" / "matcher-policy.json"
        matcher = PlaybookMatcher(load_bundle("v2"), load_matcher_policy(policy_path))
        news = matcher.evaluate_row(_flat_row(news_window=True))
        self.assertIn("news_window", news["vetoes"])
        self.assertEqual("vetoed", news["decision"])
        middle = matcher.evaluate_row(
            _flat_row(
                **{
                    "location.range_pos_8": 0.5,
                    "tick_walk_180s.net_move_atr3": 0.05,
                    "tick_walk_180s.abs_net_move_atr3": 0.05,
                    "auction_state.label": "probe",
                    "structure.failed_breakout": False,
                }
            )
        )
        self.assertIn("middle_of_range_no_invalidation", middle["vetoes"])
        self.assertEqual("vetoed", middle["decision"])

    def test_disagreement_is_flagged_or_vetoed_by_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root)
            policy = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "config/playbooks/matcher-policy.json"
                ).read_text(encoding="utf-8")
            )
            policy["vetoes"] = []
            policy["model_manual_disagreement_action"] = "flag"
            policy_path = root / "policy.json"
            _write_json(policy_path, policy)
            matcher = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                profile_calibration=_test_profile_calibration(),
            )
            flagged = matcher.evaluate_row(
                _flat_row(),
                probability_override=0.90,
                probability_source="trained_model",
            )
            self.assertTrue(flagged["investigate"])
            self.assertFalse(flagged["eligible"])
            self.assertEqual("watch_shadow", flagged["decision"])
            policy["model_manual_disagreement_action"] = "veto"
            _write_json(policy_path, policy)
            vetoing = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                profile_calibration=_test_profile_calibration(),
            )
            vetoed = vetoing.evaluate_row(
                _flat_row(),
                probability_override=0.90,
                probability_source="trained_model",
            )
            self.assertIn("model_manual_disagreement", vetoed["vetoes"])
            self.assertEqual("vetoed", vetoed["decision"])

    def test_eligible_validated_decision_has_proportional_cap_and_conviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root, status="validated")
            policy = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "config/playbooks/matcher-policy.json"
                ).read_text(encoding="utf-8")
            )
            policy["vetoes"] = []
            policy_path = root / "policy.json"
            _write_json(policy_path, policy)
            matcher = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                mode="enforce",
                profile_calibration=_test_profile_calibration(),
            )
            decision = matcher.evaluate_row(_flat_row(), payout=0.86)
            self.assertTrue(decision["eligible"])
            self.assertEqual("pass", decision["decision"])
            self.assertEqual("edge_high_2", decision["sizing"]["band_id"])
            self.assertEqual(2.0, decision["sizing"]["band_cap"])
            self.assertGreater(decision["sizing"]["conviction"], 0.0)
            self.assertEqual(
                round(
                    1.0
                    + (decision["sizing"]["band_cap"] - 1.0)
                    * decision["sizing"]["conviction"],
                    6,
                ),
                round(1.0 + decision["sizing"]["conviction"], 6),
            )

    def test_watch_status_is_shadow_only_and_cannot_amplify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root, status="watch")
            policy = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "config/playbooks/matcher-policy.json"
                ).read_text(encoding="utf-8")
            )
            policy["vetoes"] = []
            policy_path = root / "policy.json"
            _write_json(policy_path, policy)
            matcher = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                allow_statuses=("validated",),
                profile_calibration=_test_profile_calibration(),
            )
            decision = matcher.evaluate_row(_flat_row())
            self.assertEqual("watch_shadow", decision["decision"])
            self.assertFalse(decision["eligible"])
            self.assertEqual(0.0, decision["sizing"]["conviction"])
            self.assertEqual(1.0, decision["sizing"]["band_cap"])

    def test_flatten_candidate_accepts_context_card_shape(self) -> None:
        card = {
            "schema_version": "1.1.0",
            "candidate": {"event_id": 4, "reading": "rotation", "direction": "PUT", "trigger_level": "high_3"},
            "location": {"available": True, "position_vs_value": "above_value", "zone_3": 6.0, "range_pos_8": 0.9, "distances_atr": {"dist_poc_3_atr": 0.8}},
            "auction_state": {"available": True, "label": "probe", "evidence": {"va_overlap_3v7": 0.3}},
            "structure": {"available": True, "short_term": "mixed", "breakout_state": "breaking_up", "failed_breakout": False, "one_hour": {"ready": True}},
            "volatility": {"available": True, "state": "active", "atr_7_pct_price": 0.03},
            "path": {"available": True, "features": {"path_last_tick_impulse_atr3": 0.1}},
            "tick_walk_180s": {"available": True, "net_move_atr3": 0.5, "range_position": 0.8, "trend_persistence": 0.2},
            "session": {"available": True, "phase": "midday"},
            "model_opinion": {"manual": {"probability": 0.6}},
        }
        row = flatten_candidate({"asset": "US2000_N", "timestamp": 1.0, "entry_price": 100.0}, card)
        self.assertEqual(4, row["event_id"])
        self.assertEqual("probe", row["auction_state.label"])
        self.assertTrue(row["location.available"])


class TriggerMatcherIntegrationTest(unittest.TestCase):
    def _trigger_with_matcher(self, matcher, *, mode: str = "shadow"):
        snapshot, event = snapshot_and_event()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "manifest.json"
            manifest.write_text(
                '{"asset": "EURUSD_otc", "artifact_path": "unused", "promotion_scope": "paper"}',
                encoding="utf-8",
            )
            calibration = EventDrivenCalibration.from_mapping(
                {"mode": "trained", "trained_manifest": str(manifest)}
            )
            trigger = TriggerEngine(settings=None, calibration=calibration)
            trigger._package_engine = FakePackage()
            trigger._manifest_scope = "paper"
            trigger.decision_engine = WeightedDecisionEngine(
                settings=calibration.decision,
                caps=calibration.evidence_caps,
                weights={},
                curve=calibration.calibration,
                expiry_seconds=60,
            )
            trigger.playbook_matcher = matcher
            state = SimpleNamespace(
                asset="EURUSD_otc",
                run_source="paper",
                run_id="run-1",
                event_funnel={},
                candidate_sink=lambda **row: rows.append(row),
                active_trade=None,
                martingale_level=1,
                payout_rate=0.86,
            )
            rows = []
            state.rows = rows
            return snapshot, event, trigger, state

    def test_shadow_logs_decision_without_blocking_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root, status="validated")
            policy = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "config/playbooks/matcher-policy.json"
                ).read_text(encoding="utf-8")
            )
            policy["vetoes"] = []
            policy_path = root / "policy.json"
            _write_json(policy_path, policy)
            matcher = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                mode="shadow",
            )
            snapshot, event, trigger, state = self._trigger_with_matcher(matcher)
            # Use the single edge-rotation candidate so the shadow test isolates
            # matcher logging rather than signal competition.
            trigger._package_engine = FakePackage(candidate_policy="edge_rotation")
            event4 = make_event(
                event_id=4,
                features=decision_features(),
                levels=decision_levels(),
                price=float(snapshot.source.current_price),
                timestamp=float(snapshot.source.event_timestamp),
            )
            signal = trigger._generate_package_signal([event4], snapshot, state)
            self.assertIsNotNone(signal)
            assert signal is not None
            self.assertIsNotNone(signal.context_snapshot.get("playbook_decision"))
            self.assertTrue(state.rows)
            self.assertIsNotNone(state.rows[-1].get("playbook_decision"))

    def test_enforce_blocks_candidate_when_playbook_rejects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _temp_bundle(root, status="validated")
            policy = json.loads(
                (
                    Path(__file__).resolve().parents[1]
                    / "config/playbooks/matcher-policy.json"
                ).read_text(encoding="utf-8")
            )
            policy["vetoes"] = [{"id": "volatility_dead", "field": "volatility.state", "op": "eq", "value": "dead"}]
            policy_path = root / "policy.json"
            _write_json(policy_path, policy)
            # Make the real card fail a policy veto by using an impossible field?  Use a
            # bundle whose match requires a state the test snapshot does not have.
            bundle_dir = root / "config" / "playbooks" / "t1"
            playbook = json.loads((bundle_dir / "playbook.json").read_text(encoding="utf-8"))
            playbook["playbooks"][0]["match"] = {
                "all": [{"field": "event_id", "op": "eq", "value": 999}]
            }
            _write_json(bundle_dir / "playbook.json", playbook)
            manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
            manifest["playbook_sha256"] = _hash(bundle_dir / "playbook.json")
            _write_json(bundle_dir / "manifest.json", manifest)
            matcher = PlaybookMatcher(
                load_bundle("t1", repo_root=root),
                load_matcher_policy(policy_path),
                mode="enforce",
            )
            snapshot, event, trigger, state = self._trigger_with_matcher(matcher)
            signal = trigger._generate_package_signal([event], snapshot, state)
            self.assertIsNone(signal)
            self.assertTrue(state.rows)
            self.assertTrue(str(state.rows[-1]["reason"]).startswith("playbook_"))
            self.assertIsNotNone(state.rows[-1]["playbook_decision"])


if __name__ == "__main__":
    unittest.main()
