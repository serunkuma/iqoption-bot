"""Tests for playbook matching, scorecard scoring, and frozen bundle verification."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from engines.signal.event_driven.playbook import (
    AXIS_DEFINITIONS,
    AXIS_FEATURE_NAMES,
    AXIS_IDS,
    BREAKEVEN,
    TOTAL_MAX_SCORE,
    axis_feature_vector,
    calibrate_axis_thresholds,
    match_playbook,
    match_predicate,
    score_row,
)
from tools.playbook.templates import GLOBAL_VETOES, playbook_templates, split_for

ROOT = Path(__file__).resolve().parents[1]


def _row(**overrides):
    row = {
        "event_id": 4,
        "reading": "rotation",
        "direction": "PUT",
        "trigger_level": "high_3",
        "location.position_vs_value": "above_value",
        "location.zone_3": 6.0,
        "location.outside_value_atr": 0.4,
        "location.range_pos_8": 0.9,
        "location.distances_atr.dist_poc_3_atr": 0.8,
        "auction_state.label": "probe",
        "auction_state.rule_id": "outside_value_probe",
        "auction_state.evidence.va_overlap_3v7": 0.3,
        "auction_state.evidence.poc_migration_3v7": 0.1,
        "auction_state.evidence.acceptance_time_ratio": 0.2,
        "auction_state.evidence.time_outside_value_8": 0.8,
        "auction_state.evidence.roc_3": 0.1,
        "auction_state.evidence.roc_7": 0.2,
        "structure.short_term": "mixed",
        "structure.breakout_state": "breaking_up",
        "structure.failed_breakout": False,
        "structure.poc_migration_3v7": 0.1,
        "structure.va_overlap_3v7": 0.3,
        "structure.one_hour.ready": True,
        "structure.one_hour.break_direction": 1,
        "volatility.state": "active",
        "volatility.atr_7_pct_price": 0.03,
        "volatility.range_3_atr": 1.2,
        "volatility.recent_range_ratio": 1.1,
        "session.phase": "midday",
        "session.minutes_since_open": 300.0,
        "session.minutes_to_close": 600.0,
        "tick_walk_180s.available": True,
        "tick_walk_180s.net_move_atr3": 0.6,
        "tick_walk_180s.range_position": 0.9,
        "tick_walk_180s.trend_persistence": 0.5,
        "tick_walk_180s.final_30s_impulse_atr3": -0.1,
        "tick_walk_180s.max_favorable_excursion_atr3": 0.1,
        "tick_walk_180s.max_adverse_excursion_atr3": -0.2,
        "tick_walk_180s.aligned_with_side": False,
        "tick_walk_180s.against_side": True,
        "tick_walk_180s.abs_net_move_atr3": 0.6,
    }
    for name in AXIS_FEATURE_NAMES["trigger"]:
        row.setdefault(name, 0.0)
    row.update(overrides)
    return row


class PredicateTest(unittest.TestCase):
    def test_operators_and_composition(self) -> None:
        row = _row()
        self.assertTrue(match_predicate(row, {"field": "event_id", "op": "eq", "value": 4}))
        self.assertTrue(match_predicate(row, {"field": "event_id", "op": "in", "value": [1, 4]}))
        self.assertTrue(
            match_predicate(
                row,
                {"field": "tick_walk_180s.abs_net_move_atr3", "op": "abs_gte", "value": 0.5},
            )
        )
        self.assertTrue(
            match_predicate(
                row,
                {
                    "all": [
                        {"field": "reading", "op": "eq", "value": "rotation"},
                        {
                            "any": [
                                {"field": "auction_state.label", "op": "eq", "value": "balance"},
                                {"field": "auction_state.label", "op": "eq", "value": "probe"},
                            ]
                        },
                    ]
                },
            )
        )
        self.assertTrue(
            match_predicate(
                row,
                {
                    "not": {
                        "field": "structure.failed_breakout",
                        "op": "is_true",
                    }
                },
            )
        )
        self.assertFalse(
            match_predicate(row, {"field": "structure.failed_breakout", "op": "is_true"})
        )

    def test_global_vetoes_apply(self) -> None:
        playbook = playbook_templates()[0]
        bad = _row(
            event_id=1,
            reading="rotation",
            direction="PUT",
            trigger_level="vah_3",
            **{"tick_walk_180s.available": True},
        )
        # Make one global veto fire: dead volatility.
        bad["volatility.state"] = "dead"
        matched, global_hits, playbook_hits = match_playbook(
            bad, playbook, global_vetoes=GLOBAL_VETOES
        )
        # Template match requires balance/rejection/probe; probe holds here.
        self.assertFalse(matched)
        self.assertIn("volatility_dead", global_hits)

    def test_templates_cover_all_ten_families(self) -> None:
        templates = playbook_templates()
        self.assertEqual(10, len(templates))
        families = {
            f"{t['dna']['event_ids'][0]}:{t['dna']['readings'][0]}" for t in templates
        }
        expected = {
            f"{event_id}:{reading}"
            for event_id in (1, 2, 3, 4, 5)
            for reading in ("rotation", "continuation")
        }
        self.assertEqual(expected, families)

    def test_split_dates(self) -> None:
        self.assertEqual("discovery", split_for("US2000_N", "synthetic_5s", "2026-12-09"))
        self.assertEqual("holdout", split_for("US2000_N", "synthetic_5s", "2026-12-11"))
        self.assertEqual("live_validation", split_for("US2000_N", "live", "2026-12-15"))
        self.assertIsNone(split_for("DXY", "synthetic_5s", "2026-12-12"))


class ScorecardTest(unittest.TestCase):
    def test_feature_vector_and_score_row_shape(self) -> None:
        row = _row()
        vector = axis_feature_vector(row, "trigger")
        self.assertIn("path_feature.path_last_tick_impulse_atr3", vector)
        self.assertIn("derived.auction_support", axis_feature_vector(row, "context"))
        thresholds = calibrate_axis_thresholds([0.1, 0.2, 0.3, 0.4], 2)
        self.assertEqual(2, len(thresholds))
        self.assertEqual(17, TOTAL_MAX_SCORE)
        self.assertEqual(
            ["location", "context", "trigger", "structure", "volatility_session", "risk_expectancy", "path_180s"],
            [axis["id"] for axis in AXIS_DEFINITIONS],
        )
        profile = {
            "probability_estimate": 0.56,
            "probability_source": "discovery_empirical",
            "axis_thresholds": {axis_id: [0.0] * 1 for axis_id in AXIS_IDS},
            "recommended_min_total": 1,
            "recommended_axis_minimums": {},
        }
        scorecard = {
            "axes": [dict(axis) for axis in AXIS_DEFINITIONS],
            "playbook_profiles": {"pb-test": profile},
        }
        result = score_row(row, "pb-test", scorecard)
        self.assertEqual(7, len(result["axes"]))
        self.assertGreaterEqual(result["total_score"], 0)
        self.assertLessEqual(result["total_score"], TOTAL_MAX_SCORE)
        self.assertIn("vetoes", result)
        self.assertAlmostEqual(BREAKEVEN, 1.0 / 1.86, places=6)


class FrozenBundleTest(unittest.TestCase):
    def test_v1_bundle_is_present_and_covers_ten_families(self) -> None:
        config_root = ROOT / "config" / "playbooks" / "v1"
        manifest_path = config_root / "manifest.json"
        if not manifest_path.is_file():
            self.skipTest("v1 playbook bundle not built")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        playbook = json.loads((config_root / "playbook.json").read_text(encoding="utf-8"))
        scorecard = json.loads((config_root / "scorecard.json").read_text(encoding="utf-8"))
        self.assertEqual("frozen", manifest["status"])
        self.assertEqual(10, len(playbook["playbooks"]))
        self.assertEqual(10, len(scorecard["playbook_profiles"]))
        self.assertEqual(["location", "context", "trigger", "structure", "volatility_session", "risk_expectancy", "path_180s"], [axis["id"] for axis in scorecard["axes"]])
        self.assertEqual(17, scorecard["total_max_score"])
        statuses = {item["status"] for item in playbook["playbooks"]}
        self.assertTrue(statuses <= {"validated", "watch", "excluded"})
        families = {
            f"{item['dna']['event_ids'][0]}:{item['dna']['readings'][0]}"
            for item in playbook["playbooks"]
        }
        self.assertEqual(10, len(families))
        self.assertTrue(all(item["status"] != "watch" or item["confidence"] == "low" for item in playbook["playbooks"]))
        for filename, key in (
            ("playbook.json", "playbook_sha256"),
            ("scorecard.json", "scorecard_sha256"),
        ):
            digest = hashlib.sha256((config_root / filename).read_bytes()).hexdigest()
            self.assertEqual(manifest[key], digest)


if __name__ == "__main__":
    unittest.main()
