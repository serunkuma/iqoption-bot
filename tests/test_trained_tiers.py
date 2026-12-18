"""Trained-mode conservative / balanced / aggressive tier profiles."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from engines.risk.condition import load_risk_profile
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import WeightedDecisionEngine
from engines.signal.event_driven.trigger import TriggerEngine
from engines.signal.lane import build_lane
from engines.signal.trained_tiers import (
    build_all_trained_tier_profiles,
    build_tier_condition_risk,
    payout_breakeven,
    tier_admission_floor,
)
from settings import SettingsError, load_settings
from tests.event_helpers import make_event
from tests.test_event_package import FakePackage, snapshot_and_event

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_MANIFEST = ROOT / "tests" / "fixtures" / "v5_fixture_manifests" / "US2000_N.json"
FIXTURE_DATASET = ROOT / "tests" / "fixtures" / "v5_fixture_dataset.jsonl"


class TrainedTierProfileSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, payload: dict) -> Path:
        path = self.root / "risk.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _base(self) -> dict:
        return {
            "schema_version": "1.0.0",
            "profile_id": "TEST-risk-balanced-v1",
            "asset": "TEST",
            "tier": "balanced",
            "admission": {
                "min_probability": 0.56,
                "min_expected_value": 0.0,
            },
            "signal_cooldown_seconds": 60.0,
            "condition_risk": {
                "schema_version": "1.0.0",
                "default": {"action": "allow"},
                "conditions": {},
            },
        }

    def test_profile_loads_tier_admission_and_cooldown(self) -> None:
        loaded = load_risk_profile(self._write(self._base()))
        self.assertEqual("balanced", loaded["tier"])
        self.assertEqual(
            {"min_probability": 0.56, "min_expected_value": 0.0},
            loaded["admission"],
        )
        self.assertEqual(60.0, loaded["signal_cooldown_seconds"])

    def test_invalid_tier_fields_fail_closed(self) -> None:
        bad_payloads = []
        payload = self._base()
        payload["tier"] = "moderate"
        bad_payloads.append(payload)
        payload = self._base()
        payload["admission"] = {"min_probability": 0.56, "bogus": 1}
        bad_payloads.append(payload)
        payload = self._base()
        payload["admission"] = {"min_probability": 1.2}
        bad_payloads.append(payload)
        payload = self._base()
        payload["admission"] = {"min_expected_value": "bad"}
        bad_payloads.append(payload)
        payload = self._base()
        payload["signal_cooldown_seconds"] = -1.0
        bad_payloads.append(payload)
        for index, payload in enumerate(bad_payloads):
            with self.subTest(index=index):
                with self.assertRaises(ValueError):
                    load_risk_profile(self._write(payload))


class TrainedTierGenerationTest(unittest.TestCase):
    def test_tiers_differ_only_in_admission_condition_risk_and_cooldown(self) -> None:
        base = {
            "condition_risk": {
                "schema_version": "1.0.0",
                "default": {"action": "allow"},
                "conditions": {
                    "volatility.state=active": {
                        "action": "allow",
                        "derivation": {
                            "decided": 500,
                            "win_rate": 0.56,
                            "observed_max_drawdown_usd": 80.0,
                            "observed_max_losing_streak": 12,
                        },
                    },
                    "volatility.state=stable": {
                        "action": "cautious",
                        "min_probability": 0.55,
                        "derivation": {
                            "decided": 500,
                            "win_rate": 0.56,
                            "observed_max_drawdown_usd": 80.0,
                            "observed_max_losing_streak": 12,
                        },
                    },
                    "volatility.state=dead": {
                        "action": "wait",
                        "derivation": {
                            "decided": 500,
                            "win_rate": 0.40,
                            "observed_max_drawdown_usd": 80.0,
                            "observed_max_losing_streak": 12,
                        },
                    },
                },
                "state_rules": {
                    "breach_action": "wait",
                    "reset": ["condition_change", "utc_day_rollover"],
                    "shadow_recovery": {
                        "breakeven": 0.543478,
                        "confidence": 0.8,
                        "min_shadow_trades": 8,
                        "prior_alpha": 1.0,
                        "prior_beta": 1.0,
                    },
                },
                "taxonomy": {
                    "fallback": "deepest_supported_parent",
                    "levels": [
                        ["volatility.state"],
                        ["volatility.state", "auction_state.label"],
                        [
                            "volatility.state",
                            "auction_state.label",
                            "walk_relation",
                        ],
                    ],
                },
            },
            "fit_metadata": {"asset": "TEST", "payout": 0.84},
        }
        rows = [
            {"probability": 0.59, "win": True},
            {"probability": 0.58, "win": True},
            {"probability": 0.57, "win": False},
            {"probability": 0.55, "win": True},
            {"probability": 0.52, "win": False},
        ]
        bundle = build_all_trained_tier_profiles(
            asset="TEST",
            payout=0.84,
            package_threshold=0.50,
            base_profile=base,
            package_manifest="data/models/TEST/v5.json",
            package_version="v5",
            evaluation_rows=rows,
        )
        profiles = bundle["profiles"]
        self.assertEqual(
            {"conservative", "balanced", "aggressive"}, set(profiles)
        )
        floors = {
            tier: profiles[tier]["admission"]["min_probability"]
            for tier in ("conservative", "balanced", "aggressive")
        }
        self.assertGreaterEqual(floors["conservative"], floors["balanced"])
        self.assertGreaterEqual(floors["balanced"], floors["aggressive"])
        breakeven = payout_breakeven(0.84)
        for floor in floors.values():
            self.assertGreaterEqual(floor + 1e-6, breakeven)
        self.assertEqual(
            {
                "conservative": 90.0,
                "balanced": 60.0,
                "aggressive": 45.0,
            },
            {
                tier: profiles[tier]["signal_cooldown_seconds"]
                for tier in profiles
            },
        )
        # Conservative escalates base allow -> cautious; aggressive relaxes a
        # cautious condition to allow only when its derivation clears break-even;
        # wait stays blocked on every tier.
        cons_actions = {
            key: policy["action"]
            for key, policy in profiles["conservative"]["condition_risk"][
                "conditions"
            ].items()
        }
        bal_actions = {
            key: policy["action"]
            for key, policy in profiles["balanced"]["condition_risk"][
                "conditions"
            ].items()
        }
        agg_actions = {
            key: policy["action"]
            for key, policy in profiles["aggressive"]["condition_risk"][
                "conditions"
            ].items()
        }
        self.assertEqual("cautious", cons_actions["volatility.state=active"])
        self.assertEqual("allow", bal_actions["volatility.state=active"])
        self.assertEqual("allow", agg_actions["volatility.state=stable"])
        self.assertEqual(
            {"conservative": "wait", "balanced": "wait", "aggressive": "wait"},
            {
                "conservative": cons_actions["volatility.state=dead"],
                "balanced": bal_actions["volatility.state=dead"],
                "aggressive": agg_actions["volatility.state=dead"],
            },
        )
        self.assertEqual(
            {"conservative": 12.0, "balanced": 22.0, "aggressive": 35.0},
            {
                tier: profiles[tier]["condition_risk"]["default"][
                    "max_drawdown_usd"
                ]
                for tier in profiles
            },
        )
        # Package identity, schema and shared keys stay aligned across tiers.
        for tier, profile in profiles.items():
            self.assertEqual("TEST", profile["asset"])
            self.assertEqual(tier, profile["tier"])
            self.assertEqual(
                0.0, profile["admission"]["min_expected_value"]
            )
            self.assertNotIn("probability_bands", profile)
            self.assertIn("evaluation", profile["fit_metadata"])
        with tempfile.TemporaryDirectory() as tmp:
            for tier, profile in profiles.items():
                path = Path(tmp) / f"{tier}.json"
                path.write_text(json.dumps(profile), encoding="utf-8")
                loaded = load_risk_profile(path)
                self.assertEqual(tier, loaded["tier"])
                self.assertEqual(
                    floors[tier], loaded["admission"]["min_probability"]
                )

    def test_floor_respects_package_threshold(self) -> None:
        floor = tier_admission_floor(0.84, 0.65, "aggressive")
        self.assertEqual(0.65, floor)

    def test_tier_condition_risk_without_base_has_standard_taxonomy(self) -> None:
        risk = build_tier_condition_risk(
            {},
            asset="TEST",
            tier="balanced",
            payout=0.84,
            floor=0.558478,
        )
        self.assertEqual("allow", risk["default"]["action"])
        self.assertEqual(22.0, risk["default"]["max_drawdown_usd"])
        self.assertEqual(7, risk["default"]["max_losing_streak"])
        self.assertTrue(risk["taxonomy"]["levels"])


class TrainedTierRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        manifest = self.root / "manifest.json"
        manifest.write_text(
            '{"asset": "EURUSD_otc", "artifact_path": "unused", '
            '"promotion_scope": "paper"}',
            encoding="utf-8",
        )
        self.manifest = manifest

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trigger(
        self,
        package: FakePackage,
        *,
        admission: dict | None = None,
        tier: str = "balanced",
        profile_id: str = "EURUSD_otc-risk-balanced-v1",
        cooldown: float = 60.0,
        extra_condition_risk: dict | None = None,
    ):
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": str(self.manifest),
                "signal_cooldown_seconds": cooldown,
                "trained_tier": tier,
                "trained_profile_id": profile_id,
                "trained_admission": admission or {},
                "condition_risk": extra_condition_risk or {},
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

    def _state(self, *, decisions: list | None = None, rows: list | None = None):
        return SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=(
                (lambda **row: rows.append(dict(row)))
                if rows is not None
                else (lambda **row: "cand")
            ),
            rows=rows,
            decision_sink=(
                (lambda **row: decisions.append(dict(row)))
                if decisions is not None
                else None
            ),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )

    def test_admission_floor_blocks_below_tier_threshold_and_journals_tier(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(
            FakePackage(filter_score=0.60),
            admission={"min_probability": 0.65, "min_expected_value": 0.0},
            tier="conservative",
            profile_id="EURUSD_otc-risk-conservative-v1",
            cooldown=90.0,
        )
        rows: list[dict] = []
        decisions: list[dict] = []
        state = self._state(decisions=decisions, rows=rows)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("below_threshold", trigger.last_rejection["gate"])
        self.assertTrue(rows)
        self.assertFalse(rows[0]["admitted"])
        self.assertEqual("below_threshold", rows[0]["reason"])
        self.assertAlmostEqual(0.65, rows[0]["min_score"])
        self.assertTrue(decisions)
        profile = decisions[0]["profile"]
        self.assertEqual("conservative", profile["tier"])
        self.assertEqual(
            "EURUSD_otc-risk-conservative-v1", profile["profile_id"]
        )
        self.assertEqual(90.0, profile["signal_cooldown_seconds"])
        trained = decisions[0]["model_opinion"]["trained"]
        self.assertEqual("conservative", trained["trained_tier"])
        self.assertEqual(
            "EURUSD_otc-risk-conservative-v1",
            trained["trained_profile_id"],
        )
        self.assertAlmostEqual(0.65, trained["filter_threshold"])
        self.assertAlmostEqual(0.50, trained["package_filter_threshold"])

    def test_admission_floor_allows_candidate_and_records_effective_threshold(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(
            FakePackage(filter_score=0.70),
            admission={"min_probability": 0.65, "min_expected_value": 0.0},
            tier="balanced",
            profile_id="EURUSD_otc-risk-balanced-v1",
            cooldown=75.0,
        )
        rows: list[dict] = []
        state = self._state(rows=rows)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        assert signal is not None
        context = signal.context_snapshot
        self.assertEqual("balanced", context["trained_tier"])
        self.assertEqual(
            "EURUSD_otc-risk-balanced-v1", context["trained_profile_id"]
        )
        self.assertEqual(
            {"min_probability": 0.65, "min_expected_value": 0.0},
            context["trained_admission"],
        )
        self.assertAlmostEqual(0.65, context["filter_threshold"])
        self.assertAlmostEqual(0.50, context["package_filter_threshold"])
        self.assertTrue(rows and rows[0]["admitted"])

    def test_admission_min_expected_value_blocks_otherwise_passing_candidate(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(
            FakePackage(filter_score=0.60),
            admission={"min_expected_value": 0.20},
            tier="balanced",
            profile_id="EURUSD_otc-risk-balanced-v1",
        )
        rows: list[dict] = []
        state = self._state(rows=rows)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("below_threshold", trigger.last_rejection["gate"])
        self.assertEqual("below_threshold", rows[0]["reason"])

    def test_calibration_group_tier_fields_and_profile_cooldown(self) -> None:
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": str(self.manifest),
                "trained_tier": "aggressive",
                "trained_profile_id": "EURUSD_otc-risk-aggressive-v1",
                "trained_admission": {"min_probability": 0.55},
                "signal_cooldown_seconds": 45.0,
            }
        )
        self.assertEqual("aggressive", calibration.trained_tier)
        self.assertEqual(
            "EURUSD_otc-risk-aggressive-v1", calibration.trained_profile_id
        )
        mapping = calibration.to_mapping()
        self.assertEqual("aggressive", mapping["trained_tier"])
        self.assertEqual(
            {"min_probability": 0.55}, mapping["trained_admission"]
        )

    def test_profile_cooldown_controls_candidate_cooling(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(
            FakePackage(filter_score=0.70),
            tier="conservative",
            profile_id="EURUSD_otc-risk-conservative-v1",
            cooldown=90.0,
        )
        state = self._state()
        first = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(first)
        later = make_event(
            event_id=event.event_id,
            event_direction=event.event_direction,
            price=event.price,
            features=dict(event.features),
            levels=dict(event.levels),
            timestamp=float(event.timestamp) + 70.0,
        )
        second = trigger._generate_package_signal([later], snapshot, state)
        self.assertIsNone(second)
        self.assertEqual("cooldown", trigger.last_rejection["gate"])


class TrainedTierSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self, risk_profile_path: Path):
        raw = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        raw["lanes"] = [
            lane
            for lane in raw["lanes"]
            if lane.get("symbol") == "US2000_N"
        ]
        raw["signal_sets"] = {
            "test": {
                "engine": "event_driven",
                "mode": "trained",
                "payout_floor": 0.86,
                "signal_cooldown_seconds": 45.0,
                "packages": {
                    "US2000_N": "tests/fixtures/v5_fixture_manifests/US2000_N.json",
                },
                "risk_profiles": {"US2000_N": str(risk_profile_path)},
            }
        }
        demo = raw["accounts"]["demo"]
        demo.update(
            {
                "signal_set": "test",
                "stake": 1.0,
                "stake_mode": "fixed",
                "max_open_trades": 1,
                "max_open_trades_per_asset": 1,
            }
        )
        raw["accounts"] = {"demo": demo}
        path = self.root / "settings.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return load_settings(path, account="demo", repo_root=ROOT)

    def _write_profile(self, **overrides) -> Path:
        base_risk = json.loads(
            (ROOT / "config" / "risk" / "US2000_N" / "risk-v1.json").read_text(
                encoding="utf-8"
            )
        )
        payload = {
            "schema_version": "1.0.0",
            "profile_id": "US2000_N-risk-balanced-v1",
            "asset": "US2000_N",
            "tier": "balanced",
            "admission": {
                "min_probability": 0.55,
                "min_expected_value": 0.0,
            },
            "signal_cooldown_seconds": 75.0,
            "condition_risk": base_risk["condition_risk"],
        }
        payload.update(overrides)
        path = self.root / "tier-risk.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_lane_resolves_trained_tier_admission_and_cooldown(self) -> None:
        path = self._write_profile()
        settings = self._settings(path)
        lane = build_lane(settings.with_lane("US2000_N"))
        calibration = lane.calibration
        self.assertEqual("trained", calibration.mode)
        self.assertEqual("balanced", calibration.trained_tier)
        self.assertEqual(
            "US2000_N-risk-balanced-v1", calibration.trained_profile_id
        )
        self.assertEqual(
            {"min_probability": 0.55, "min_expected_value": 0.0},
            calibration.trained_admission,
        )
        self.assertEqual(75.0, calibration.signal_cooldown_seconds)
        self.assertTrue(calibration.condition_risk.get("conditions"))
        self.assertEqual(
            "US2000_N-risk-balanced-v1",
            calibration.condition_risk.get("profile_id"),
        )

    def test_tier_floor_below_break_even_fails_closed(self) -> None:
        path = self._write_profile(
            admission={"min_probability": 0.50, "min_expected_value": 0.0}
        )
        settings = self._settings(path)
        with self.assertRaises(SettingsError):
            build_lane(settings.with_lane("US2000_N"))

    def test_check_output_shows_trained_tier_fields(self) -> None:
        import runner

        path = self._write_profile()
        settings = self._settings(path)
        out = io.StringIO()
        with redirect_stdout(out):
            code = runner._run_check(settings)
        self.assertEqual(0, code)
        text = out.getvalue()
        self.assertIn("tier=balanced", text)
        self.assertIn("tier_profile=US2000_N-risk-balanced-v1", text)
        self.assertIn("admission_floor=0.55", text)
        self.assertIn("cooldown=75s", text)


class TrainedTierToolTest(unittest.TestCase):
    def test_cli_generates_three_valid_tier_profiles(self) -> None:
        from tools.signal.cli import main as signal_main

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "risk"
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                code = signal_main(
                    [
                        "tier-profiles",
                        "--package",
                        str(FIXTURE_MANIFEST),
                        "--dataset",
                        str(FIXTURE_DATASET),
                        "--base-risk",
                        "config/risk/US2000_N/risk-v1.json",
                        "--output-dir",
                        str(out_dir),
                        "--write",
                        "--json",
                    ]
                )
            self.assertEqual(0, code)
            for tier in ("conservative", "balanced", "aggressive"):
                path = out_dir / "US2000_N" / f"{tier}.json"
                self.assertTrue(path.is_file(), path)
                loaded = load_risk_profile(path)
                self.assertEqual(tier, loaded["tier"])
                self.assertEqual("US2000_N", loaded["asset"])
                self.assertIn("admission", loaded)
                self.assertIn("signal_cooldown_seconds", loaded)
                self.assertNotIn("probability_bands", loaded)
            report = json.loads(buffer.getvalue())
            self.assertEqual(
                {"conservative", "balanced", "aggressive"},
                set(report["tiers"]),
            )
            self.assertEqual("US2000_N", report["asset"])


if __name__ == "__main__":
    unittest.main()
