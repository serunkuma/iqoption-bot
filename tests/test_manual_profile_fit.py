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
from engines.signal.event_driven.decision import (
    EVIDENCE_NAMES,
    CalibrationCurve,
    DecisionSettings,
    EvidenceCaps,
    WeightedDecisionEngine,
    compute_evidence,
)
from engines.signal.event_driven.features import EventFeatureBuilder
from engines.signal.event_driven.feature_schema import FEATURE_SCHEMA_VERSION
from engines.signal.event_driven.playbook_matcher import probability_admission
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
from tools.manual.offline import (
    BREAKEVEN,
    _fit_curve,
    derive_bands,
    derive_caps,
    derive_decision_settings,
    features_from_row,
    fit_weights,
    load_saved_profiles,
    prepare_rows,
    row_evidence,
    simulate_profile,
    walk_from_row,
)

ROOT = Path(__file__).resolve().parents[1]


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

    def test_offline_and_runtime_evidence_match_exactly(self) -> None:
        row, features = self._row()
        caps = EvidenceCaps()
        offline = row_evidence(row, caps)
        runtime = compute_evidence(
            features,
            "rotation",
            -1,
            caps,
            walk=walk_from_row(row),
        )
        for name in EVIDENCE_NAMES:
            self.assertEqual(offline.get(name), runtime.get(name), name)
        self.assertGreater(offline["walk_alignment"], 0.0)
        self.assertAlmostEqual(0.8, offline["walk_persistence"])
        self.assertGreater(offline["walk_footprint"], 0.0)
        self.assertIn("leader", offline)
        self.assertIn("spell", offline)

    def test_walk_evidence_is_direction_aware(self) -> None:
        row, _ = self._row()
        caps = EvidenceCaps()
        evidence = compute_evidence(
            features_from_row(row),
            "rotation",
            1,
            caps,
            walk=walk_from_row(row),
        )
        # A PUT-aligned walk is evidence against a CALL direction.
        self.assertEqual(0.0, evidence["walk_alignment"])
        self.assertEqual(0.0, evidence["walk_persistence"])


class FitAndBandsTest(unittest.TestCase):
    def test_curve_fit_is_monotone_and_fitted(self) -> None:
        scores = [index / 200.0 for index in range(200)]
        labels = [1 if score >= 0.55 else 0 for score in scores]
        curve = _fit_curve(scores, labels)
        self.assertTrue(curve.fitted)
        self.assertGreater(curve.slope, 0.0)
        low, _ = curve.probability(0.1)
        high, _ = curve.probability(0.9)
        self.assertLess(low, high)

    def test_data_derived_bands_require_discovery_wilson_lower_bound(self) -> None:
        curve = CalibrationCurve(fitted=True, slope=8.0, intercept=-4.0)
        rows = []
        for index in range(400):
            score = 0.55 + (index % 40) / 100.0
            outcome = "win" if index % 10 < 7 else "loss"
            rows.append({"_score": score, "outcome": outcome})
        bands, derivation = derive_bands(rows, curve, min_support=40)
        by_id = {band["id"]: band for band in bands}
        self.assertEqual(round(BREAKEVEN, 6), by_id["edge_low"]["min_probability"])
        self.assertEqual("deny", by_id["below_breakeven"]["admission"])
        self.assertEqual("allow_fixed", by_id["edge_low"]["admission"])
        self.assertIn("basis", derivation["edge_low"])
        self.assertIn("basis", derivation["edge_moderate"])
        self.assertNotEqual(BREAKEVEN, by_id["edge_moderate"]["min_probability"])
        decision = derive_decision_settings(curve, bands)
        self.assertGreaterEqual(
            float(decision["min_score_by_level"]["1"]), 0.0
        )
        self.assertLessEqual(
            float(decision["min_score_by_level"]["1"]), 1.0
        )
        self.assertEqual(
            round(float(by_id["edge_low"]["min_probability"]), 6),
            float(decision["min_probability_by_level"]["1"]),
        )
        self.assertEqual(
            ("below_breakeven", "deny"), probability_admission(0.2, bands)
        )

    def test_caps_and_weights_are_derived_from_discovery_rows(self) -> None:
        rows = []
        for index in range(240):
            direction = "CALL"
            features = decision_features(
                outside_value_3_atr=0.1 + (index % 10) / 100.0,
                roc_8=0.1 if index % 3 else -0.1,
            )
            row = {
                "event_id": 1 + (index % 2),
                "reading": "continuation" if index % 2 else "rotation",
                "direction": direction,
                "outcome": "win" if index % 2 == 0 else "loss",
                "split": "discovery",
            }
            for key, value in features.items():
                row[f"event_feature.{key}"] = value
            rows.append(row)
        caps = derive_caps(rows)
        self.assertGreater(caps.location, 0.0)
        weights = fit_weights(rows, caps=caps, min_family_rows=30)
        self.assertIn("1:rotation", weights)
        self.assertEqual(set(EVIDENCE_NAMES), set(weights["1:rotation"]))
        self.assertAlmostEqual(1.0, sum(weights["1:rotation"].values()), places=6)
        prepared = prepare_rows(rows, caps=caps)
        self.assertIn("_family", prepared[0])
        self.assertIn("_evidence", prepared[0])

    def test_band_validation_rejects_unsafe_caps(self) -> None:
        with self.assertRaises(ValueError):
            EventDrivenCalibration.from_mapping(
                {
                    "mode": "manual",
                    "weights": {"1": {"rotation": {"turn": 1.0}}},
                    "probability_bands": [
                        {"id": "below_breakeven", "min_probability": 0, "cap": 0.5, "admission": "deny"}
                    ],
                }
            )


class RuntimeProfileTest(unittest.TestCase):
    def test_allowed_families_blocks_other_readings(self) -> None:
        calibration = EventDrivenCalibration.load(
            str(ROOT / "config" / "manual" / "scoring.json")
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

    def test_trigger_uses_global_v2_bands_and_allowed_families(self) -> None:
        from engines.signal.event_driven.trigger import TriggerEngine

        profiles = load_saved_profiles()
        profile = profiles["XAUUSD_op"]
        trigger = TriggerEngine(settings=None, calibration=profile)
        # Untouched legacy manual profile files carry the old four-band table;
        # the v2 hard cut ignores it and uses the canonical 8-band fallback.
        self.assertEqual(4, len(profile.probability_bands))
        self.assertEqual(8, len(trigger._probability_bands))
        self.assertEqual(
            [dict(band) for band in trigger._global_probability_bands],
            trigger._probability_bands,
        )
        self.assertEqual(
            frozenset(profile.allowed_families), frozenset()
        )
        self.assertEqual(
            frozenset(profile.allowed_families),
            trigger.decision_engine.allowed_families,
        )
        self.assertEqual("balanced", trigger._manual_profile_meta["profile_id"])
        self.assertNotEqual(
            [dict(band) for band in profile.probability_bands],
            trigger._probability_bands,
        )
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

    def test_saved_profiles_load_as_full_fitted_profiles(self) -> None:
        profiles = load_saved_profiles()
        self.assertEqual({"XAUUSD_op"}, set(profiles))
        for symbol, calibration in profiles.items():
            self.assertEqual("manual", calibration.mode)
            self.assertEqual("balanced", calibration.profile_id)
            self.assertTrue(calibration.calibration.fitted, symbol)
            self.assertGreater(calibration.calibration.slope, 0.0)
            self.assertEqual(12, len(calibration.evidence_caps.__dataclass_fields__))
            self.assertTrue(calibration.probability_bands, symbol)
            self.assertIn("edge_low", {b["id"] for b in calibration.probability_bands})
            self.assertEqual((), tuple(calibration.allowed_families))
            for event_readings in calibration.weights.values():
                for reading_weights in event_readings.values():
                    self.assertEqual(set(EVIDENCE_NAMES), set(reading_weights))
            self.assertTrue(calibration.fit_metadata)
            self.assertTrue(calibration.condition_risk.get("conditions"))
            self.assertTrue(
                calibration.condition_risk.get("state_rules", {}).get(
                    "shadow_recovery"
                )
            )

    def test_simulate_profile_enforces_gate_cooldown_and_open_trade(self) -> None:
        curves = CalibrationCurve(fitted=True, slope=20.0, intercept=-10.0)
        bands = [
            {"id": "below_breakeven", "min_probability": 0.0, "cap": 1.0, "admission": "deny"},
            {"id": "edge_low", "min_probability": 0.5376, "cap": 1.0, "admission": "allow_fixed"},
        ]
        weights = {"1:rotation": {"turn": 1.0}}
        rows = []
        for index, stamp in enumerate((100.0, 110.0, 161.0, 200.0)):
            rows.append(
                {
                    "asset": "XAUUSD_op",
                    "timestamp": stamp,
                    "event_id": 1,
                    "reading": "rotation",
                    "direction": "PUT",
                    "outcome": "win" if index % 2 == 0 else "loss",
                    "day": "2026-12-11",
                    "_family": "1:rotation",
                    "_evidence": {"turn": 1.0},
                    "auction_state.label": "balance",
                    "volatility.state": "active",
                    "structure.short_term": "mixed",
                    "tick_walk_180s.available": True,
                    "tick_walk_180s.against_side": False,
                }
            )
        gate = {
            "enabled": True,
            "veto_auction_states": ["unclear"],
            "veto_volatility_states": [],
            "veto_short_term_structures": [],
            "veto_against_180s_trend": True,
            "require_180s_walk": True,
        }
        first = simulate_profile(
            rows,
            weights=weights,
            curve=curves,
            bands=bands,
            gate=gate,
            cooldown_seconds=60.0,
            allowed_families=["1:rotation"],
            score_floor=0.0,
        )
        second = simulate_profile(
            rows,
            weights=weights,
            curve=curves,
            bands=bands,
            gate=gate,
            cooldown_seconds=60.0,
            allowed_families=["1:rotation"],
            score_floor=0.0,
        )
        self.assertEqual(first, second)
        stamps = [trade["timestamp"] for trade in first["trades_detail"]]
        # 100 placed; 110 blocked while open; 161 after expiry; 200 within
        # cooldown of the same event key (161) is blocked.
        self.assertEqual([100.0, 161.0], stamps)
        self.assertEqual(2, first["decided"])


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
        profile = load_saved_profiles()["XAUUSD_op"]
        calibration = profile.with_overrides(
            {
                "decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}},
                "context_card": {"gate": {"enabled": False}},
            }
        )
        calibration = replace(
            calibration,
            calibration=CalibrationCurve(fitted=True, slope=20.0, intercept=-10.0),
            condition_risk={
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
