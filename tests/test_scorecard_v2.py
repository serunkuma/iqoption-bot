"""v2 scorecard, shared probability table, 8-band schema, and frozen bundle tests."""

from __future__ import annotations

import copy
import json
import math
import tempfile
import unittest
from pathlib import Path

from engines.risk.condition import load_risk_profile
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
    validate_v2_band_table,
)
from tests.test_playbook_matcher import _flat_row

from types import SimpleNamespace
import shutil

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.context_card import ManualContextGate
from engines.signal.event_driven.trigger import TriggerEngine
from tests.paper_helpers import write_settings
from tests.test_event_package import snapshot_and_event

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "config" / "playbooks" / "v2"


class ScorecardV2BundleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bundle = load_bundle("v2")
        self.policy = load_matcher_policy()

    def test_frozen_bundle_has_six_axes_lookup_table_and_eight_bands(self) -> None:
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
        for axis in scorecard["axes"]:
            for component in axis["components"]:
                self.assertIn("when", component)
                self.assertNotIn("model", component)
        calibration = scorecard["calibration"]
        self.assertEqual("score_probability_table", calibration["type"])
        table = calibration["probabilities_by_total"]
        self.assertEqual({str(i) for i in range(16)}, set(table))
        values = [float(table[str(i)]) for i in range(16)]
        self.assertEqual(sorted(values), values)
        self.assertIn(
            "beta_binomial_pava_monotone_day_blocked_oof",
            calibration["smoothing"]["method"],
        )
        oof = calibration["derivation"]["day_blocked_oof"]
        self.assertGreater(oof["n"], 1000)
        self.assertIsNotNone(oof["brier"])
        self.assertIn("table_fit", calibration["derivation"])

        bands = self.bundle.bands["bands"]
        self.assertEqual(list(CANONICAL_BAND_IDS), [b["id"] for b in bands])
        self.assertEqual(
            [0.0, 0.537634, 0.555, 0.57, 0.585, 0.60, 0.62, 0.65],
            [b["min_probability"] for b in bands],
        )
        self.assertIn("table_max_probability", self.bundle.bands["derivation"])
        self.assertEqual("production", self.bundle.playbook["status"])
        self.assertEqual("2.0.0", self.policy.payload["schema_version"])
        self.assertEqual(8, len(self.policy.payload["probability_bands"]))
        self.assertNotIn(
            "risk_expectancy", self.policy.payload["sizing_axis_weights"]
        )

    def test_worked_example_reproduces_by_hand(self) -> None:
        example = json.loads(
            (BUNDLE / "examples" / "worked_example.json").read_text(encoding="utf-8")
        )
        playbook = next(
            pb
            for pb in self.bundle.playbook["playbooks"]
            if pb["id"] == example["playbook_id"]
        )
        row = example["input_fields"]
        axes = score_axes_v2(row, self.bundle.scorecard)
        self.assertEqual(example["axis_total"], axes["total_score"])
        self.assertEqual(example["score_offset"], int(playbook["score_offset"]))
        effective = axes["total_score"] + int(playbook["score_offset"])
        self.assertEqual(example["effective_score"], effective)
        probability = calibration_probability_v2(effective, self.bundle.scorecard)
        self.assertAlmostEqual(example["probability"], probability, places=6)
        scored = score_candidate_v2(row, playbook, self.bundle.scorecard)
        self.assertAlmostEqual(probability, scored["probability"], places=6)
        self.assertAlmostEqual(
            probability * (1.0 + 0.86) - 1.0, scored["expected_value"], places=6
        )
        self.assertAlmostEqual(
            probability - 1.0 / (1.0 + 0.86), scored["edge"], places=6
        )
        matched_band = next(
            band
            for band in reversed(self.bundle.bands["bands"])
            if probability >= float(band["min_probability"])
        )
        self.assertEqual(example["band"]["id"], matched_band["id"])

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

    def test_matcher_decision_exposes_full_reproduction_trail(self) -> None:
        matcher = PlaybookMatcher(self.bundle, self.policy, mode="shadow")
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
        self.assertIn("probability", decision["scorecard"])
        self.assertIn("band_score_cutoffs", decision["scorecard"])
        self.assertEqual("scorecard_v2_table", decision["probability_source"])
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

    def test_trained_override_keeps_model_probability_and_scores_rubric_separately(
        self,
    ) -> None:
        matcher = PlaybookMatcher(self.bundle, self.policy, mode="shadow")
        decision = matcher.evaluate_row(
            _flat_row(),
            probability_override=0.69,
            probability_source="trained_model",
        )
        self.assertEqual("trained_model", decision["probability_source"])
        self.assertAlmostEqual(0.69, decision["probability_estimate"], places=6)
        self.assertNotAlmostEqual(
            decision["probability_estimate"],
            decision["rubric_probability"],
            places=6,
        )
        self.assertEqual("scorecard_v2_table", decision["scorecard"]["probability_source"])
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
        playbook = {"score_offset": 1}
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
    def test_manual_mode_uses_scorecard_probability_and_journals_full_trail(self) -> None:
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
            bands[1]["min_probability"] = 0.48
            calibration = EventDrivenCalibration.load(
                str(ROOT / "config" / "manual" / "scoring.json")
            ).with_overrides({"probability_bands": bands})
            calibration = copy.copy(calibration)
            object.__setattr__(
                calibration, "context_card_gate", ManualContextGate(enabled=False)
            )
            trigger = TriggerEngine(settings=settings, calibration=calibration)
            self.assertEqual("v2", trigger.playbook_matcher.bundle.version)
            self.assertEqual(8, len(trigger._probability_bands))
            self.assertAlmostEqual(0.48, trigger._probability_bands[1]["min_probability"])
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
            self.assertEqual("scorecard_v2_table", pb["probability_source"])
            self.assertIn("expected_value", pb["risk_expectancy"])
            self.assertAlmostEqual(
                signal.probability, pb["probability_estimate"], places=6
            )


if __name__ == "__main__":
    unittest.main()
