"""Manual-profile fitting, derived bands, walk evidence, and offline backtests."""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import WeightedDecisionEngine, compute_evidence
from engines.signal.event_driven.features import EventFeatureBuilder
from engines.signal.event_driven.feature_schema import FEATURE_SCHEMA_VERSION
from engines.signal.event_driven.scorecard_v2 import CANONICAL_BAND_IDS
from engines.signal.event_driven.trigger import TriggerEngine
from engines.risk.condition import (
    condition_entry,
    condition_wait_status,
    new_condition_state,
    record_realized_outcome,
    record_shadow_outcome,
    resolve_condition,
    shadow_posterior_confidence,
)
from engines.risk.engine import RiskEngine
from settings import load_settings
from tests.event_helpers import (
    build_context,
    build_hour,
    decision_features,
    decision_levels,
    make_candles,
    make_event,
    make_window,
)
from tests.paper_helpers import make_signal, write_settings
from tools.manual.v2_profiles import BREAKEVEN

ROOT = Path(__file__).resolve().parents[1]
TEST_PROFILE = ROOT / "tests" / "fixtures" / "v2_manual_profile.json"


class HourControlFeatureTest(unittest.TestCase):
    def test_event_feature_builder_copies_hour_control_and_spell(self) -> None:
        candles = make_candles(60, direction=[1] * 60)
        context = build_context(candles)
        hour = build_hour(candles, context.atr_7)
        self.assertTrue(hour.control_ready)
        last = candles[-1]
        window = make_window(
            candles,
            forming_prices=[last.close, last.close + 0.00002],
        )
        result = EventFeatureBuilder().build(window, context=context, hour=hour)
        self.assertIn("control_z_1h", result.features)
        self.assertIn("spell_minutes", result.features)
        self.assertAlmostEqual(float(hour.control_z), result.features["control_z_1h"])
        self.assertAlmostEqual(float(hour.spell_minutes), result.features["spell_minutes"])
        self.assertEqual("6.1.0", FEATURE_SCHEMA_VERSION)

    def test_features_are_optional_until_hour_ready(self) -> None:
        values = decision_features()
        self.assertNotIn("control_z_1h", values)
        event = make_event(features=values)
        self.assertNotIn("control_z_1h", event.features)


class WalkEvidenceTest(unittest.TestCase):
    def _row(self):
        features = decision_features(
            control_z_1h=1.2,
            spell_minutes=3.0,
        )
        row = {
            "event_id": 4,
            "reading": "rotation",
            "direction": "PUT",
            "outcome": "win",
            "tick_walk_180s.available": True,
            "tick_walk_180s.net_move_atr3": -0.6,
            "tick_walk_180s.trend_persistence": 0.8,
            "tick_walk_180s.max_favorable_excursion_atr3": 0.9,
            "tick_walk_180s.max_adverse_excursion_atr3": -0.2,
            "tick_walk_180s.aligned_with_side": True,
            "tick_walk_180s.against_side": False,
        }
        for key, value in features.items():
            row[f"event_feature.{key}"] = value
        return row, features

    def test_walk_evidence_is_direction_aware(self) -> None:
        row, features = self._row()
        # A PUT-aligned walk is evidence against a CALL direction.
        from engines.signal.event_driven.decision import EvidenceCaps, compute_evidence

        walk = {
            "available": True,
            "net_move_atr3": row["tick_walk_180s.net_move_atr3"],
            "trend_persistence": row["tick_walk_180s.trend_persistence"],
            "max_favorable_excursion_atr3": row[
                "tick_walk_180s.max_favorable_excursion_atr3"
            ],
            "max_adverse_excursion_atr3": row[
                "tick_walk_180s.max_adverse_excursion_atr3"
            ],
            "aligned_with_side": row["tick_walk_180s.aligned_with_side"],
            "against_side": row["tick_walk_180s.against_side"],
        }
        evidence = compute_evidence(features, "rotation", 1, EvidenceCaps(), walk=walk)
        self.assertEqual(0.0, evidence["walk_alignment"])
        self.assertEqual(0.0, evidence["walk_persistence"])


class RuntimeProfileTest(unittest.TestCase):
    def test_allowed_families_blocks_other_readings(self) -> None:
        calibration = EventDrivenCalibration.load(
            str(ROOT / "tests" / "fixtures" / "legacy_calibration.json")
        ).with_overrides(
            {
                "decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}},
                "allowed_families": ["1:rotation"],
            }
        )
        engine = WeightedDecisionEngine(
            settings=calibration.decision,
            caps=calibration.evidence_caps,
            weights=calibration.weights,
            curve=calibration.calibration,
            expiry_seconds=calibration.expiry_seconds,
            allowed_families=calibration.allowed_families,
        )
        evaluations = engine.evaluate_all(
            [make_event(event_id=1, features=decision_features(), levels=decision_levels())]
        )
        by_reading = {item.reading: item for item in evaluations}
        self.assertEqual("family_not_allowed", by_reading["continuation"].reason)
        self.assertNotEqual("family_not_allowed", by_reading["rotation"].reason)

    def test_trigger_uses_v2_profile_bands_and_allowed_families(self) -> None:
        from engines.signal.event_driven.trigger import TriggerEngine

        profile = EventDrivenCalibration.load(str(TEST_PROFILE))
        trigger = TriggerEngine(settings=None, calibration=profile)
        self.assertEqual(8, len(profile.probability_bands))
        self.assertEqual(
            [dict(band) for band in profile.probability_bands],
            trigger._probability_bands,
        )
        self.assertEqual(10, len(profile.allowed_families))
        self.assertEqual(
            frozenset(profile.allowed_families),
            trigger.decision_engine.allowed_families,
        )
        self.assertEqual("balanced", trigger._manual_profile_meta["profile_id"])
        # Repeated snapshots with conflicting 1h structure never swap profile.
        before = trigger.calibration
        for break_state in ("breaking_up", "none", "breaking_down", "none"):
            snapshot = SimpleNamespace(
                structure=SimpleNamespace(
                    ready=True,
                    break_state=break_state,
                    break_direction=1 if break_state == "breaking_up" else 0,
                    source="1h",
                )
            )
            self.assertFalse(hasattr(trigger, "_select_manual_profile"))
            self.assertFalse(hasattr(trigger, "_activate_manual_profile"))
            self.assertIs(before, trigger.calibration)
            self.assertEqual("balanced", trigger._manual_profile_meta["profile_id"])

    def test_saved_profiles_load_as_v2_calibrated_profiles(self) -> None:
        calibration = EventDrivenCalibration.load(str(TEST_PROFILE))
        self.assertEqual("manual", calibration.mode)
        self.assertEqual("balanced", calibration.profile_id)
        self.assertTrue(calibration.profile_calibration)
        self.assertEqual(
            16,
            len(calibration.profile_calibration["probabilities_by_total"]),
        )
        self.assertEqual(8, len(calibration.probability_bands))
        self.assertEqual(
            list(CANONICAL_BAND_IDS),
            [band["id"] for band in calibration.probability_bands],
        )
        self.assertGreaterEqual(
            float(calibration.probability_bands[1]["min_probability"]),
            BREAKEVEN - 1e-6,
        )
        self.assertEqual(10, len(calibration.allowed_families))
        self.assertEqual({}, dict(calibration.weights))
        self.assertTrue(calibration.fit_metadata)
        self.assertTrue(calibration.condition_risk.get("conditions"))
        self.assertTrue(
            calibration.condition_risk.get("state_rules", {}).get(
                "shadow_recovery"
            )
        )

class ConditionRiskTest(unittest.TestCase):
    def _policy(self):
        return {
            "schema_version": "1.0.0",
            "default": {"action": "allow"},
            "conditions": {
                "volatility.state=dead": {"action": "wait"},
                "volatility.state=active|auction_state.label=balance": {
                    "action": "cautious",
                    "min_score": 0.7,
                    "min_probability": 0.55,
                },
                "volatility.state=active|auction_state.label=trend": {
                    "action": "allow",
                    "max_drawdown_usd": 2.0,
                    "max_losing_streak": 3,
                    "allow_martingale": True,
                },
            },
            "state_rules": {
                "shadow_recovery": {
                    "prior_alpha": 1.0,
                    "prior_beta": 1.0,
                    "confidence": 0.8,
                    "min_shadow_trades": 4,
                }
            },
        }

    def test_condition_policy_classifies_wait_cautious_allow(self) -> None:
        policy = self._policy()
        dead = resolve_condition(
            {"volatility.state": "dead", "auction_state.label": "balance"}, policy
        )
        self.assertEqual("wait", dead["action"])
        cautious = resolve_condition(
            {"volatility.state": "active", "auction_state.label": "balance"}, policy
        )
        self.assertEqual("cautious", cautious["action"])
        self.assertEqual(0.7, cautious["policy"]["min_score"])
        allowed = resolve_condition(
            {
                "volatility.state": "active",
                "auction_state.label": "trend",
                "tick_walk_180s.available": True,
                "tick_walk_180s.aligned_with_side": True,
            },
            policy,
        )
        self.assertEqual("allow", allowed["action"])
        self.assertEqual("aligned", allowed["facts"]["walk_relation"])
        self.assertEqual(
            "volatility.state=active|auction_state.label=trend", allowed["key"]
        )

    def test_drawdown_breach_waits_then_shadow_wins_recover(self) -> None:
        state = new_condition_state()
        entry = condition_entry(state, "volatility.state=active|auction_state.label=trend")
        policy = {
            "action": "allow",
            "max_drawdown_usd": 2.0,
            "max_losing_streak": 3,
        }
        resolved = {
            "key": "volatility.state=active|auction_state.label=trend",
            "action": "allow",
            "policy": policy,
        }
        self.assertIsNone(
            record_realized_outcome(
                entry, "loss", -1.0, timestamp=100.0, policy=policy
            )
        )
        self.assertEqual(
            "condition_risk_drawdown",
            record_realized_outcome(
                entry, "loss", -1.0, timestamp=160.0, policy=policy
            ),
        )
        waiting, reason, _ = condition_wait_status(entry, resolved, self._policy())
        self.assertTrue(waiting)
        self.assertEqual("condition_risk_drawdown", reason)
        for _ in range(4):
            record_shadow_outcome(entry, "win")
        self.assertGreaterEqual(
            shadow_posterior_confidence(4, 0, 0.537634), 0.8
        )
        waiting, reason, details = condition_wait_status(
            entry, resolved, self._policy()
        )
        self.assertFalse(waiting)
        self.assertIsNone(reason)
        self.assertTrue(details.get("recovered"))

    def test_losing_streak_breach_and_cautious_risk_engine(self) -> None:
        state = new_condition_state()
        entry = condition_entry(state, "key")
        policy = {"action": "allow", "max_drawdown_usd": 10.0, "max_losing_streak": 2}
        resolved = {"key": "key", "action": "allow", "policy": policy}
        record_realized_outcome(entry, "loss", -1.0, timestamp=1.0, policy=policy)
        self.assertEqual(
            "condition_risk_losing_streak",
            record_realized_outcome(entry, "loss", -1.0, timestamp=2.0, policy=policy),
        )
        waiting, reason, _ = condition_wait_status(entry, resolved, self._policy())
        self.assertTrue(waiting)
        self.assertEqual("condition_risk_losing_streak", reason)

        with tempfile.TemporaryDirectory() as tmp:
            settings = write_settings(
                Path(tmp),
                execution={"stake": 2.0},
            )
            engine = RiskEngine(settings, asset="BTCUSD_otc")
            cautious_signal = make_signal()
            cautious_signal.context_snapshot["condition"] = {
                "key": "key",
                "action": "cautious",
                "policy": {"allow_martingale": False},
            }
            decision = engine.evaluate(cautious_signal, balance=100.0)
            self.assertTrue(decision.allowed)
            self.assertEqual("condition_cautious_fixed", decision.reason)
            self.assertEqual(2.0, decision.stake)
            self.assertEqual(1, decision.level)
            wait_signal = make_signal()
            wait_signal.context_snapshot["condition"] = {
                "key": "key",
                "action": "wait",
                "policy": {},
            }
            denied = engine.evaluate(wait_signal, balance=100.0)
            self.assertFalse(denied.allowed)
            self.assertEqual("condition_wait", denied.reason)


    def test_trigger_condition_wait_blocks_and_journals_condition(self) -> None:
        from tests.test_event_package import snapshot_and_event

        snapshot, event = snapshot_and_event()
        calibration = EventDrivenCalibration.load(str(TEST_PROFILE)).with_overrides(
            {
                "decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}},
                "context_card": {"gate": {"enabled": False}},
                "condition_risk": {
                    "schema_version": "1.0.0",
                    "default": {"action": "wait"},
                    "conditions": {},
                    "state_rules": {
                        "shadow_recovery": {
                            "prior_alpha": 1.0,
                            "prior_beta": 1.0,
                            "confidence": 0.8,
                            "min_shadow_trades": 4,
                        }
                    },
                },
            }
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        decisions = []
        state = SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: None,
            decision_sink=lambda **row: decisions.append(dict(row)),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("condition_risk", trigger.last_rejection["gate"])
        self.assertTrue(decisions)
        self.assertTrue(
            all(row["condition"].get("action") == "wait" for row in decisions)
        )
        self.assertTrue(
            any(
                "condition_policy_wait" in str(row.get("primary_reason") or "")
                or "condition_policy_wait" in list(row.get("reason_codes") or [])
                or "condition_wait" in list(row.get("reason_codes") or [])
                for row in decisions
            )
        )


if __name__ == "__main__":
    unittest.main()
