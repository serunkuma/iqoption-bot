"""Trained-mode risk guardrail and manual/trained coexistence tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from engines.risk.condition import load_risk_profile
from engines.risk.engine import RiskEngine
from engines.signal.calibration import resolve_calibration
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import WeightedDecisionEngine
from engines.signal.event_driven.trigger import TriggerEngine
from engines.signal.lane import build_lane
from settings import load_settings
from tests.event_helpers import make_event
from tests.paper_helpers import make_signal, write_settings
from tests.test_event_package import FakePackage, snapshot_and_event

ROOT = Path(__file__).resolve().parents[1]


class TrainedRiskTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trigger(self, package: FakePackage, condition_risk: dict):
        manifest = self.root / "manifest.json"
        manifest.write_text(
            '{"asset": "EURUSD_otc", "artifact_path": "unused", '
            '"promotion_scope": "paper"}',
            encoding="utf-8",
        )
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": str(manifest),
                "condition_risk": condition_risk,
            }
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        trigger._package_engine = package
        trigger._manifest_scope = "paper"
        trigger.decision_engine = WeightedDecisionEngine(
            settings=calibration.decision,
            caps=calibration.evidence_caps,
            weights={},
            curve=calibration.calibration,
            expiry_seconds=60,
        )
        return trigger

    def _state(self, decision_rows=None):
        return SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: None,
            decision_sink=(
                (lambda **row: decision_rows.append(dict(row)))
                if decision_rows is not None
                else None
            ),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )

    def test_trained_signal_is_blocked_by_condition_wait_and_journaled(self) -> None:
        snapshot, event = snapshot_and_event()
        condition_risk = {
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
        }
        trigger = self._trigger(FakePackage(), condition_risk)
        decisions = []
        state = self._state(decisions)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("condition_risk", trigger.last_rejection["gate"])
        self.assertTrue(decisions)
        self.assertEqual("wait", decisions[0]["condition"]["action"])
        self.assertTrue(
            any(
                "condition_wait" in str(row.get("primary_reason") or "")
                or "condition_wait" in list(row.get("reason_codes") or [])
                for row in decisions
            )
        )

    def test_trained_cautious_condition_attaches_fixed_risk_context(self) -> None:
        snapshot, event = snapshot_and_event()
        condition_risk = {
            "schema_version": "1.0.0",
            "default": {
                "action": "cautious",
                "min_probability": 0.6,
                "min_expected_value": 0.0,
                "cooldown_multiplier": 2.0,
                "allow_martingale": False,
            },
            "conditions": {},
            "state_rules": {
                "shadow_recovery": {
                    "prior_alpha": 1.0,
                    "prior_beta": 1.0,
                    "confidence": 0.8,
                    "min_shadow_trades": 4,
                }
            },
        }
        trigger = self._trigger(FakePackage(filter_score=0.7), condition_risk)
        state = self._state()
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        assert signal is not None
        condition = signal.context_snapshot.get("condition")
        self.assertIsInstance(condition, dict)
        self.assertEqual("cautious", condition["action"])
        settings = write_settings(self.root, execution={"stake": 2.0})
        engine = RiskEngine(settings, asset="EURUSD_otc")
        decision = engine.evaluate(signal, balance=100.0)
        self.assertTrue(decision.allowed)
        self.assertEqual("condition_cautious_fixed", decision.reason)
        self.assertEqual(2.0, decision.stake)

    def test_trained_settlement_updates_condition_wait_state(self) -> None:
        snapshot, event = snapshot_and_event()
        condition_risk = {
            "schema_version": "1.0.0",
            "default": {"action": "wait"},
            "conditions": {
                "volatility.state=dead": {
                    "action": "allow",
                    "max_drawdown_usd": 1.0,
                    "max_losing_streak": 5,
                    "allow_martingale": True,
                }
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
        trigger = self._trigger(FakePackage(filter_score=0.7), condition_risk)
        state = self._state()
        first = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(first)
        assert first is not None
        trigger.on_trade_settled(
            SimpleNamespace(
                outcome="loss",
                profit=-1.0,
                settlement_time=float(event.timestamp) + 60.0,
                entry_time=float(event.timestamp),
                signal_context=first.context_snapshot,
            )
        )
        later_event = make_event(
            event_id=event.event_id,
            event_direction=event.event_direction,
            price=event.price,
            features=dict(event.features),
            levels=dict(event.levels),
            timestamp=float(event.timestamp) + 120.0,
        )
        second = trigger._generate_package_signal([later_event], snapshot, state)
        self.assertIsNone(second)
        self.assertEqual("condition_risk", trigger.last_rejection["gate"])

    def _trained_settings(self, account: str = "demo"):
        raw = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        raw["accounts"][account]["signal_set"] = (
            "trained_v4" if account == "demo" else "trained_v4_live"
        )
        path = self.root / "trained-settings.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return load_settings(
            path, account=account, repo_root=ROOT, lane_set="non_otc"
        )

    def test_trained_lanes_resolve_pinned_risk_profiles(self) -> None:
        for account in ("demo", "live"):
            settings = self._trained_settings(account)
            self.assertIsNotNone(
                settings.with_lane("XAUUSD_op").signal.risk_profile_path
            )
            lane = build_lane(settings.with_lane("XAUUSD_op"))
            self.assertTrue(lane.calibration.condition_risk.get("conditions"))
            self.assertTrue(lane.calibration.condition_risk.get("profile_id"))
        profile = load_risk_profile(
            ROOT / "config" / "risk" / "XAUUSD_op" / "risk-v1.json"
        )
        self.assertEqual("XAUUSD_op-risk-v1", profile["profile_id"])
        self.assertTrue(profile["condition_risk"]["conditions"])

    def test_manual_and_trained_coexist_with_separate_admission(self) -> None:
        demo = self._trained_settings("demo")
        trained = build_lane(demo.with_lane("XAUUSD_op"))
        self.assertEqual("trained", trained.mode)
        # Manual lane: same engine/calibration class, static profile own bands,
        # condition envelope, and no trained risk-profile requirement.
        temp = Path(self._tmp.name)
        manual_settings = write_settings(
            temp,
            asset={
                "symbol": "XAUUSD_op",
                "active_id": 1912,
                "min_tick_size": 0.005,
                "pip_size": 0.1,
            },
            manual={
                "enabled": True,
                "profiles": {
                    "XAUUSD_op": str(
                        ROOT
                        / "tests"
                        / "fixtures"
                        / "v2_manual_profile.json"
                    )
                },
            },
        )
        manual_calibration = resolve_calibration(manual_settings)
        self.assertEqual("manual", manual_calibration.mode)
        self.assertIsInstance(manual_calibration, EventDrivenCalibration)
        self.assertTrue(manual_calibration.probability_bands)
        self.assertTrue(manual_calibration.condition_risk.get("conditions"))
        self.assertIsInstance(trained.calibration, EventDrivenCalibration)
        self.assertTrue(trained.calibration.condition_risk.get("conditions"))
        self.assertFalse(trained.calibration.probability_bands)


if __name__ == "__main__":
    unittest.main()
