"""Neutral v2 scorecard, profile calibration, canonical 8-band, and runtime tests."""

from __future__ import annotations

import copy
import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from engines.risk.condition import load_risk_profile
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.context_card import ManualContextGate
from engines.signal.event_driven.playbook_matcher import (
    PlaybookMatcher,
    load_bundle,
    load_matcher_policy,
)
from engines.signal.event_driven.scorecard_v2 import (
    CANONICAL_BAND_IDS,
    band_score_cutoffs,
    calibration_probability_v2,
    score_axes_v2,
    score_candidate_v2,
    validate_profile_band_table,
    validate_profile_calibration,
    validate_v2_band_table,
)
from engines.signal.event_driven.trigger import TriggerEngine
from tests.paper_helpers import write_settings
from tests.test_event_package import snapshot_and_event
from tests.test_playbook_matcher import _flat_row

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "config" / "playbooks" / "v2"


def _profile_calibration(probability: float = 0.66):
    return {
        "method": "score_beta_binomial_pava_plus_family_offsets",
        "fitted_on_split": "discovery",
        "fitted_on_asset": "XAUUSD_op",
        "prior_strength": 20.0,
        "prior_mean": 0.5,
        "probabilities_by_total": {
            str(score): round(float(probability), 6) for score in range(16)
        },
        "family_offsets": {"pb-e4-rotation-liquidity-sweep-reversal": 1},
        "support": {},
        "day_blocked_oof": {"n": 100, "brier": 0.25},
        "derivation": {"source_split": "discovery"},
        "calibration_id": "test-calibration",
        "payout_rate": 0.86,
        "breakeven": 0.537634,
    }


class ScorecardV2BundleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = load_bundle("v2")
        self.policy = load_matcher_policy()

    def test_frozen_bundle_is_neutral_and_has_eight_bands(self) -> None:
        scorecard = self.bundle.scorecard
        self.assertEqual("2.0.0", scorecard["schema_version"])
        self.assertEqual("v2", scorecard["scorecard_version"])
        self.assertEqual(15, scorecard["total_max_score"])
        axis_ids = [axis["id"] for axis in scorecard["axes"]]
        self.assertEqual(
            [
                "location",
                "context",
                "trigger",
                "structure",
                "volatility_session",
                "path_180s",
            ],
            axis_ids,
        )
        self.assertNotIn("risk_expectancy", axis_ids)
        self.assertNotIn("calibration", scorecard)
        self.assertNotIn("probabilities_by_total", json.dumps(scorecard))
        for axis in scorecard["axes"]:
            for component in axis["components"]:
                self.assertIn("when", component)
                self.assertNotIn("model", component)

        playbook_text = json.dumps(self.bundle.playbook)
        self.assertNotIn("score_offset", playbook_text)
        self.assertNotIn("score_offset_derivation", playbook_text)
        for playbook in self.bundle.playbook["playbooks"]:
            self.assertNotIn("evidence", playbook)
            self.assertNotIn("score_offset", playbook)
        self.assertEqual(
            "neutral_shared_bundle",
            self.bundle.manifest["calibration_source"],
        )
        self.assertTrue(self.bundle.manifest["neutral"])

        bands = self.bundle.bands["bands"]
        self.assertEqual(list(CANONICAL_BAND_IDS), [b["id"] for b in bands])
        self.assertEqual(
            [0.0, 0.537634, 0.555, 0.57, 0.585, 0.60, 0.62, 0.65],
            [b["min_probability"] for b in bands],
        )
        self.assertNotIn("quantile_audit", self.bundle.bands["derivation"])
        self.assertEqual("production", self.bundle.playbook["status"])
        self.assertEqual("2.0.0", self.policy.payload["schema_version"])
        self.assertEqual(8, len(self.policy.payload["probability_bands"]))
        self.assertNotIn(
            "risk_expectancy", self.policy.payload["sizing_axis_weights"]
        )

    def test_profile_calibration_reproduces_score_to_probability_by_hand(self) -> None:
        row = _flat_row()
        playbook = next(
            pb
            for pb in self.bundle.playbook["playbooks"]
            if pb["id"] == "pb-e4-rotation-liquidity-sweep-reversal"
        )
        calibration = _profile_calibration(0.64)
        axes = score_axes_v2(row, self.bundle.scorecard)
        total = int(axes["total_score"])
        offset = int(calibration["family_offsets"][playbook["id"]])
        effective = max(0, min(15, total + offset))
        probability = calibration_probability_v2(
            effective, self.bundle.scorecard, calibration
        )
        self.assertAlmostEqual(0.64, probability, places=6)
        scored = score_candidate_v2(
            row, playbook, self.bundle.scorecard, calibration
        )
        self.assertEqual(offset, scored["score_offset"])
        self.assertEqual(effective, scored["effective_score"])
        self.assertAlmostEqual(0.64, scored["probability"], places=6)
        self.assertEqual("profile_calibration_table", scored["probability_source"])
        self.assertAlmostEqual(0.64 * 1.86 - 1.0, scored["expected_value"], places=6)
        self.assertAlmostEqual(0.64 - 1.0 / 1.86, scored["edge"], places=6)

    def test_missing_fields_do_not_match_components(self) -> None:
        row = {
            "event_id": 1,
            "reading": "rotation",
            "direction": "CALL",
            "trigger_level": "vah_3",
        }
        result = score_axes_v2(row, self.bundle.scorecard)
        self.assertEqual(0, result["total_score"])
        for axis in result["axes"].values():
            self.assertEqual(0, axis["score"])
            self.assertTrue(
                all(not component["matched"] for component in axis["components"])
            )

    def test_band_table_validation_is_hard_cut_eight_bands(self) -> None:
        valid = copy.deepcopy(self.bundle.bands["bands"])
        self.assertEqual(8, len(validate_v2_band_table(valid)))
        legacy = copy.deepcopy(valid[:4])
        with self.assertRaises(ValueError):
            validate_v2_band_table(legacy)
        wrong_cap = copy.deepcopy(valid)
        wrong_cap[4]["cap"] = 1.5
        normalized = validate_v2_band_table(wrong_cap)
        self.assertEqual(1.25, normalized[4]["cap"])
        wrong_admission = copy.deepcopy(valid)
        wrong_admission[1]["admission"] = "allow"
        with self.assertRaises(ValueError):
            validate_v2_band_table(wrong_admission)
        unordered = copy.deepcopy(valid)
        unordered[2]["min_probability"] = unordered[1]["min_probability"]
        with self.assertRaises(ValueError):
            validate_v2_band_table(unordered)
        nonzero_first = copy.deepcopy(valid)
        nonzero_first[0]["min_probability"] = 0.01
        with self.assertRaises(ValueError):
            validate_v2_band_table(nonzero_first)
        below = copy.deepcopy(valid)
        below[1]["min_probability"] = 0.50
        with self.assertRaises(ValueError):
            validate_profile_band_table(below)

    def test_profile_calibration_validation(self) -> None:
        valid = validate_profile_calibration(_profile_calibration())
        self.assertEqual(16, len(valid["probabilities_by_total"]))
        broken = _profile_calibration()
        del broken["probabilities_by_total"]["15"]
        with self.assertRaises(ValueError):
            validate_profile_calibration(broken)
        nonmono = _profile_calibration()
        nonmono["probabilities_by_total"] = {
            str(score): round(1.0 - score * 0.01, 6) for score in range(16)
        }
        with self.assertRaises(ValueError):
            validate_profile_calibration(nonmono)
        bad_offset = _profile_calibration()
        bad_offset["family_offsets"] = {"pb-x": 4}
        with self.assertRaises(ValueError):
            validate_profile_calibration(bad_offset)

    def test_matcher_decision_exposes_full_reproduction_trail(self) -> None:
        calibration = _profile_calibration(0.66)
        matcher = PlaybookMatcher(
            self.bundle,
            self.policy,
            mode="shadow",
            profile_calibration=calibration,
        )
        decision = matcher.evaluate_row(_flat_row(), payout=0.86)
        self.assertEqual("2.0.0", decision["schema_version"])
        policy = decision["policy"]
        self.assertEqual("iq-event-playbook-v2", policy["playbook_id"])
        self.assertTrue(policy["playbook_sha256"])
        self.assertEqual("iq-manual-scorecard", policy["scorecard_id"])
        self.assertTrue(policy["scorecard_sha256"])
        self.assertEqual(6, len(decision["scorecard"]["axes"]))
        self.assertIn("components", decision["scorecard"]["axes"]["location"])
        self.assertIn("effective_score", decision["scorecard"])
        self.assertAlmostEqual(0.66, decision["scorecard"]["probability"], places=6)
        self.assertEqual(
            "profile_calibration_table",
            decision["scorecard"]["probability_source"],
        )
        self.assertEqual("profile_calibration_table", decision["probability_source"])
        self.assertEqual("test-calibration", policy["profile_calibration_id"])
        self.assertIn("band_score_cutoffs", decision["scorecard"])
        self.assertEqual(
            decision["probability_estimate"], decision["rubric_probability"]
        )
        self.assertEqual(
            decision["probability_estimate"],
            decision["sizing"]["probability_used"],
        )
        self.assertEqual(
            decision["sizing"]["band_id"], decision["risk_expectancy"]["probability_band"]
        )
        self.assertEqual("iq-probability-bands", policy["bands_id"])
        self.assertTrue(policy["bands_sha256"])

    def test_neutral_matcher_without_profile_denies_unknown_probability(self) -> None:
        matcher = PlaybookMatcher(self.bundle, self.policy, mode="shadow")
        decision = matcher.evaluate_row(_flat_row(), payout=0.86)
        self.assertEqual("unavailable", decision["probability_source"])
        self.assertIsNone(decision["probability_estimate"])
        self.assertEqual("unknown", decision["sizing"]["band_id"])
        self.assertEqual("deny", decision["sizing"]["admission"])

    def test_trained_override_keeps_model_probability_and_scores_rubric_separately(
        self,
    ) -> None:
        matcher = PlaybookMatcher(
            self.bundle,
            self.policy,
            mode="shadow",
            profile_calibration=_profile_calibration(0.52),
        )
        decision = matcher.evaluate_row(
            _flat_row(),
            probability_override=0.69,
            probability_source="trained_model",
        )
        self.assertEqual("trained_model", decision["probability_source"])
        self.assertAlmostEqual(0.69, decision["probability_estimate"], places=6)
        self.assertAlmostEqual(0.52, decision["rubric_probability"], places=6)
        self.assertEqual(
            "profile_calibration_table",
            decision["scorecard"]["probability_source"],
        )
        self.assertEqual("edge_high_2", decision["sizing"]["band_id"])
        self.assertEqual(2.0, decision["sizing"]["band_cap"])

    def test_score_cutoffs_are_derived_from_table_and_offset(self) -> None:
        scorecard = {
            "total_max_score": 3,
            "calibration": {
                "probabilities_by_total": {
                    "0": 0.40,
                    "1": 0.50,
                    "2": 0.60,
                    "3": 0.70,
                }
            },
        }
        playbook = {"id": "pb", "score_offset": 1}
        bands = [
            {"id": "below_breakeven", "min_probability": 0.0},
            {"id": "edge_low_1", "min_probability": 0.50},
            {"id": "edge_moderate_1", "min_probability": 0.60},
            {"id": "edge_high_2", "min_probability": 0.80},
        ]
        cutoffs = band_score_cutoffs(scorecard, playbook, bands)
        by_band = cutoffs["by_band"]
        self.assertEqual(0, by_band["below_breakeven"]["min_total_score"])
        self.assertEqual(0, by_band["edge_low_1"]["min_total_score"])
        self.assertEqual(1, by_band["edge_moderate_1"]["min_total_score"])
        self.assertEqual(2, by_band["edge_moderate_1"]["min_effective_score"])
        self.assertIsNone(by_band["edge_high_2"]["min_total_score"])


class TrainedRiskProfileBandsTest(unittest.TestCase):
    def _payload(self):
        return {
            "schema_version": "1.0.0",
            "profile_id": "test-risk",
            "condition_risk": {
                "schema_version": "1.0.0",
                "default": {"action": "allow"},
                "conditions": {},
            },
            "probability_bands": load_matcher_policy().payload["probability_bands"],
        }

    def test_risk_profile_accepts_canonical_eight_bands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "risk.json"
            path.write_text(json.dumps(self._payload()), encoding="utf-8")
            loaded = load_risk_profile(path)
            self.assertEqual(8, len(loaded["probability_bands"]))
            self.assertEqual("test-risk", loaded["profile_id"])

    def test_risk_profile_rejects_legacy_four_band_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._payload()
            payload["probability_bands"] = payload["probability_bands"][:4]
            path = Path(tmp) / "risk.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_risk_profile(path)

    def test_current_trained_risk_profiles_are_untouched_and_use_global_v2_bands(
        self,
    ) -> None:
        for asset in ("US2000_N", "XAUUSD_op", "USSPX500_N", "USOUSD_op", "DXY"):
            path = ROOT / "config" / "risk" / asset / "risk-v1.json"
            loaded = load_risk_profile(path)
            self.assertNotIn("probability_bands", loaded)
        self.assertFalse(
            any(
                math.isnan(float(band["min_probability"]))
                for band in load_matcher_policy().payload["probability_bands"]
            )
        )


class ManualV2RuntimeTest(unittest.TestCase):
    def test_manual_mode_uses_profile_calibration_and_journals_full_trail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(BUNDLE, root / "config" / "playbooks" / "v2")
            (root / "config" / "playbooks").mkdir(parents=True, exist_ok=True)
            shutil.copy2(
                ROOT / "config" / "playbooks" / "matcher-policy.json",
                root / "config" / "playbooks" / "matcher-policy.json",
            )
            settings = write_settings(
                root,
                playbook={
                    "enabled": True,
                    "version": "v2",
                    "mode": "shadow",
                    "allow_statuses": ["production"],
                },
            )
            bands = copy.deepcopy(load_matcher_policy().payload["probability_bands"])
            calibration = EventDrivenCalibration.load(
                str(ROOT / "config" / "manual" / "scoring.json")
            ).with_overrides(
                {
                    "calibration": _profile_calibration(0.70),
                    "probability_bands": bands,
                    "allowed_families": [],
                    "context_card": {"gate": {"enabled": False}},
                }
            )
            trigger = TriggerEngine(settings=settings, calibration=calibration)
            self.assertEqual("v2", trigger.playbook_matcher.bundle.version)
            self.assertEqual(8, len(trigger._probability_bands))
            self.assertAlmostEqual(
                bands[1]["min_probability"],
                trigger._probability_bands[1]["min_probability"],
            )
            self.assertEqual(
                calibration.profile_calibration.get("calibration_id"),
                trigger.playbook_matcher.profile_calibration.get("calibration_id"),
            )
            snapshot, event = snapshot_and_event()
            decisions = []
            state = SimpleNamespace(
                asset="EURUSD_otc",
                run_source="paper",
                run_id="run-1",
                event_funnel={},
                candidate_sink=lambda **row: f"cand-{row.get('event_id')}-{row.get('reading')}",
                decision_sink=lambda **row: decisions.append(dict(row)),
                active_trade=None,
                martingale_level=1,
                payout_rate=0.86,
            )
            signal = trigger._generate_manual_signal([event], snapshot, state)
            self.assertIsNotNone(signal)
            assert signal is not None
            self.assertTrue(decisions)
            selected = [row for row in decisions if row["action"] == "take"]
            self.assertEqual(1, len(selected))
            row = selected[0]
            self.assertEqual("manual_rubric", row["decision_source"])
            self.assertIn(row["probability_band"], CANONICAL_BAND_IDS[1:])
            pb = row["playbook"]
            self.assertEqual("production", pb["status"])
            self.assertEqual("iq-event-playbook-v2", pb["policy"]["playbook_id"])
            self.assertTrue(pb["policy"]["playbook_sha256"])
            self.assertTrue(pb["policy"]["scorecard_sha256"])
            self.assertTrue(pb["policy"]["bands_sha256"])
            self.assertEqual(6, len(pb["scorecard"]["axes"]))
            self.assertIn("effective_score", pb["scorecard"])
            self.assertIn("components", pb["scorecard"]["axes"]["location"])
            self.assertEqual("profile_calibration_table", pb["probability_source"])
            self.assertIn("expected_value", pb["risk_expectancy"])
            self.assertAlmostEqual(
                signal.probability, pb["probability_estimate"], places=6
            )


if __name__ == "__main__":
    unittest.main()
