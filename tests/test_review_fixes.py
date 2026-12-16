"""Regression tests for the manual/trained coexistence review fixes."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import CalibrationCurve, WeightedDecisionEngine
from engines.signal.event_driven.playbook_matcher import (
    PlaybookMatcher,
    load_bundle,
    load_matcher_policy,
)
from engines.signal.event_driven.reentry import ReentryPolicy
from engines.signal.event_driven.tick_walk import summarize_tick_walk
from engines.signal.event_driven.trade_classification import (
    CANDIDATE_POLICY_FULL,
    candidate_readings,
)
from engines.signal.event_driven.trigger import TriggerEngine, _rank_from_card
from engines.storage.decisions import DecisionJournal
from engines.risk.engine import RiskEngine
from settings import SettingsError, load_settings
from tests.event_helpers import decision_features, decision_levels, make_event
from tests.paper_helpers import make_signal, write_settings
from tests.test_event_package import FakePackage, snapshot_and_event
from tests.test_playbook_matcher import _hash, _temp_bundle, _write_json
from tests.test_risk_engine import _qualified_decision
from tools.playbook.cli import _place_selected_rows


ROOT = Path(__file__).resolve().parents[1]


def _make_trained_trigger(root: Path, *, package: FakePackage, matcher=None):
    manifest = root / "manifest.json"
    manifest.write_text(
        '{"asset": "EURUSD_otc", "artifact_path": "unused", '
        '"promotion_scope": "paper"}',
        encoding="utf-8",
    )
    calibration = EventDrivenCalibration.from_mapping(
        {"mode": "trained", "trained_manifest": str(manifest)}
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
    trigger.playbook_matcher = matcher
    return trigger


class TickWalkTest(unittest.TestCase):
    def test_flat_walk_is_neither_aligned_nor_against(self) -> None:
        ticks = [(0.0, 100.0), (60.0, 100.0), (120.0, 100.0), (179.0, 100.0)]
        for side in (1, -1):
            result = summarize_tick_walk(
                ticks,
                trigger_time=180.0,
                side=side,
                atr3=1.0,
                atr7=1.0,
                window_seconds=180,
            )
            self.assertTrue(result["available"])
            self.assertIs(result["aligned_with_side"], False)
            self.assertIs(result["against_side"], False)

    def test_directional_walk_still_marks_alignment(self) -> None:
        up = [(0.0, 100.0), (60.0, 100.5), (120.0, 101.0), (179.0, 101.5)]
        result = summarize_tick_walk(
            up, trigger_time=180.0, side=1, atr3=1.0, atr7=1.0, window_seconds=180
        )
        self.assertIs(result["aligned_with_side"], True)
        self.assertIs(result["against_side"], False)
        put = summarize_tick_walk(
            up, trigger_time=180.0, side=-1, atr3=1.0, atr7=1.0, window_seconds=180
        )
        self.assertIs(put["aligned_with_side"], False)
        self.assertIs(put["against_side"], True)


class CandidateFamilyCoexistenceTest(unittest.TestCase):
    def test_legacy_flag_excludes_event2_continuation(self) -> None:
        self.assertEqual(
            ("rotation", "continuation"),
            candidate_readings(2, CANDIDATE_POLICY_FULL),
        )
        self.assertEqual(
            ("rotation",),
            candidate_readings(
                2,
                CANDIDATE_POLICY_FULL,
                include_event2_continuation=False,
            ),
        )

    def test_legacy_v4_package_does_not_emit_event2_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot, _ = snapshot_and_event()
            event2 = make_event(
                event_id=2,
                features=decision_features(),
                levels=decision_levels(),
                price=float(snapshot.source.current_price),
                timestamp=float(snapshot.source.event_timestamp),
            )
            package = FakePackage(candidate_policy="full")
            trigger = _make_trained_trigger(root, package=package)
            rows = []
            state = SimpleNamespace(
                asset="EURUSD_otc",
                run_source="paper",
                run_id="run-1",
                event_funnel={},
                candidate_sink=lambda **row: rows.append(row),
                decision_sink=lambda **row: None,
                active_trade=None,
                martingale_level=1,
                payout_rate=0.86,
            )
            trigger._generate_package_signal([event2], snapshot, state)
            self.assertEqual(
                [(2, "rotation")],
                [(row["event_id"], row["reading"]) for row in rows],
            )

            # A package explicitly trained on the ten-family schema gets both.
            package.supports_event2_continuation = True
            v5_dir = Path(tmp) / "v5"
            v5_dir.mkdir(parents=True, exist_ok=True)
            trigger2 = _make_trained_trigger(v5_dir, package=package)
            rows2 = []
            state.candidate_sink = lambda **row: rows2.append(row)
            trigger2._generate_package_signal([event2], snapshot, state)
            self.assertEqual(
                {(2, "rotation"), (2, "continuation")},
                {(row["event_id"], row["reading"]) for row in rows2},
            )

    def test_manual_profiles_calibrate_event2_continuation(self) -> None:
        from engines.signal.event_driven.manual_profiles import ManualProfileRouter
        from settings import ManualSettings

        scoring = EventDrivenCalibration.load("config/manual/scoring.json")
        self.assertIn("continuation", scoring.weights[2])
        router = ManualProfileRouter.from_settings(
            SimpleNamespace(
                manual=ManualSettings(
                    enabled=True,
                    profiles_path=Path("config/manual/profiles.json"),
                    active_profile=None,
                    auto_route=True,
                    hysteresis_seconds=300.0,
                ),
                repo_root=ROOT,
            )
        )
        self.assertIsNotNone(router)
        assert router is not None
        self.assertEqual(
            {"balanced", "trend_continuation", "range_rotation"},
            set(router.profiles),
        )
        for profile in router.profiles.values():
            self.assertIn("continuation", profile.calibration.weights[2])


class ManualModeGateTest(unittest.TestCase):
    def _calibration(self):
        calibration = EventDrivenCalibration.load(
            str(ROOT / "config" / "manual" / "scoring.json")
        )
        calibration = calibration.with_overrides(
            {"decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}}}
        )
        return replace(
            calibration,
            calibration=CalibrationCurve(fitted=True, slope=10.0, intercept=-2.0),
        )

    def _state(self, **overrides):
        rows = []
        values = dict(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: rows.append(row),
            decision_sink=lambda **row: None,
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        values.update(overrides)
        state = SimpleNamespace(**values)
        state.rows = rows
        return state

    def test_manual_mode_applies_cooldown(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = TriggerEngine(settings=None, calibration=self._calibration())
        state = self._state()
        first = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNotNone(first)
        second = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(second)
        self.assertTrue(
            all(row["reason"] == "cooldown" for row in state.rows[-2:])
        )

    def test_manual_mode_applies_open_trade_gate(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = TriggerEngine(settings=None, calibration=self._calibration())
        state = self._state(active_trade={"open": True})
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertTrue(
            all(row["reason"] == "open_trade" for row in state.rows)
        )

    def test_manual_mode_applies_reentry_chain(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = TriggerEngine(settings=None, calibration=self._calibration())
        policy = ReentryPolicy("chainG")
        policy.consecutive_losses = 1
        policy.last_event_id = int(event.event_id)
        trigger._reentry_policy = policy
        state = self._state()
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertTrue(
            all(
                row["reason"] == "reentry_chain_different_event"
                for row in state.rows
            )
        )

    def test_decision_journal_links_candidate_id(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = _make_trained_trigger(
            Path(tempfile.mkdtemp()), package=FakePackage(candidate_policy="edge_rotation")
        )
        ledger_rows = []
        decisions = []
        state = SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: (
                ledger_rows.append(row) or f"cand-{len(ledger_rows)}"
            ),
            decision_sink=lambda **row: decisions.append(dict(row)),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        trigger._generate_package_signal([event], snapshot, state)
        self.assertTrue(ledger_rows)
        selected = [row for row in decisions if row["action"] == "take"]
        self.assertEqual(1, len(selected))
        self.assertIsNotNone(selected[0]["candidate_id"])
        self.assertTrue(selected[0]["candidate_id"].startswith("cand-"))


class ShadowNeutralityTest(unittest.TestCase):
    def _bundle(self, root: Path):
        bundle_dir = _temp_bundle(root, status="validated")
        playbook = json.loads(
            (bundle_dir / "playbook.json").read_text(encoding="utf-8")
        )
        playbook["playbooks"][0]["dna"] = {
            "event_ids": [1],
            "readings": ["rotation", "continuation"],
            "trigger_levels": ["high_3", "low_3", "vah_3", "val_3"],
            "directions": ["CALL", "PUT"],
        }
        playbook["playbooks"][0]["match"] = None
        _write_json(bundle_dir / "playbook.json", playbook)
        manifest = json.loads(
            (bundle_dir / "manifest.json").read_text(encoding="utf-8")
        )
        manifest["playbook_sha256"] = _hash(bundle_dir / "playbook.json")
        _write_json(bundle_dir / "manifest.json", manifest)
        policy = json.loads(
            (ROOT / "config/playbooks/matcher-policy.json").read_text(
                encoding="utf-8"
            )
        )
        policy["vetoes"] = []
        policy_path = root / "policy.json"
        _write_json(policy_path, policy)
        return load_bundle("t1", repo_root=root), load_matcher_policy(policy_path)

    def _run(self, root: Path, matcher):
        snapshot, event = snapshot_and_event()
        trigger = _make_trained_trigger(
            root,
            package=FakePackage(candidate_policy="edge_rotation"),
            matcher=matcher,
        )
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
        signal = trigger._generate_package_signal([event], snapshot, state)
        return signal, decisions

    def test_shadow_does_not_change_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle, policy = self._bundle(root)
            off_dir = root / "off"
            off_dir.mkdir(exist_ok=True)
            baseline_signal, _ = self._run(off_dir, None)
            shadow = PlaybookMatcher(bundle, policy, mode="shadow")
            shadow_signal, shadow_decisions = self._run(root, shadow)
            self.assertIsNotNone(baseline_signal)
            self.assertIsNotNone(shadow_signal)
            assert baseline_signal is not None and shadow_signal is not None
            self.assertEqual(
                (
                    baseline_signal.context_snapshot.get("event_id"),
                    baseline_signal.direction,
                    baseline_signal.context_snapshot.get("reading"),
                ),
                (
                    shadow_signal.context_snapshot.get("event_id"),
                    shadow_signal.direction,
                    shadow_signal.context_snapshot.get("reading"),
                ),
            )
            self.assertTrue(shadow_decisions)

    def test_shadow_ranking_ignores_playbook_scorecard(self) -> None:
        card = {
            "playbook_decision": {
                "playbook_id": "pb-test",
                "scorecard": {"total_score": 2.0},
            }
        }
        score, source, _ = _rank_from_card(
            card, 0.6, 0.6, use_scorecard=False
        )
        self.assertAlmostEqual(0.6 * 17.0, score)
        self.assertEqual("probability_scaled", source)
        enforced_score, enforced_source, _ = _rank_from_card(
            card, 0.6, 0.6, use_scorecard=True
        )
        self.assertEqual(2.0, enforced_score)
        self.assertEqual("playbook_scorecard", enforced_source)


class DecisionJournalLinkTest(unittest.TestCase):
    def test_candidate_id_flows_to_decisions_and_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = DecisionJournal(
                source="paper",
                run_id="run-1",
                root=Path(tmp),
                assets=["US2000_N"],
            )
            decision_id = journal.record(
                timestamp=100.0,
                asset="US2000_N",
                entry_price=100.0,
                candidate_id="cand-42",
                event_id=4,
                reading="rotation",
                direction="PUT",
                action="take",
                primary_reason="signal_selected",
                schedule_label=False,
            )
            journal.write_known_label(
                str(decision_id),
                outcome="win",
                win=True,
                label_timestamp=160.0,
                label_expiry=160.0,
                price=99.0,
                delta_price=-1.0,
            )
            journal.close()
            decision = json.loads(
                (journal.directory / "decisions.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()[0]
            )
            label = json.loads(
                (journal.directory / "labels.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()[0]
            )
            self.assertEqual("cand-42", decision["candidate_id"])
            self.assertEqual("cand-42", label["candidate_id"])
            self.assertEqual("win", label["outcome"])


class RiskAndSettingsTest(unittest.TestCase):
    def test_dynamic_stake_requires_playbook_at_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = write_settings(
                root,
                execution={
                    "stake": 1.0,
                    "dynamic_stake": {"enabled": True},
                },
            )
            with self.assertRaises(SettingsError):
                settings.validate_for_mode()
            enabled = write_settings(
                root,
                execution={
                    "stake": 1.0,
                    "dynamic_stake": {"enabled": True},
                },
                playbook={"enabled": True, "version": "v1", "mode": "shadow"},
            )
            calibration_path = root / "config" / "test_event.json"
            calibration_path.parent.mkdir(parents=True, exist_ok=True)
            calibration_path.write_text("{}\n", encoding="utf-8")
            enabled.validate_for_mode()

    def test_dynamic_stake_never_exceeds_balance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = write_settings(
                Path(tmp),
                execution={
                    "stake": 1.0,
                    "payout": 0.86,
                    "dynamic_stake": {
                        "enabled": True,
                        "max_multiplier": 2.0,
                        "stake_step": 0.01,
                    },
                },
            )
            engine = RiskEngine(settings, asset="BTCUSD_otc")
            decision = engine.evaluate(
                make_signal(),
                playbook_decision=_qualified_decision(conviction=1.0, band_cap=2.0),
                balance=1.5,
            )
            self.assertTrue(decision.allowed)
            self.assertEqual(1.5, decision.stake)
            self.assertEqual("balance", decision.cap_applied)


class PlacementFilterTest(unittest.TestCase):
    def test_duplicates_conflicts_and_cooldown_are_removed(self) -> None:
        records = [
            {"asset": "A", "timestamp": 100.0, "direction": "PUT", "rank_score": 10, "candidate_id": "a1"},
            {"asset": "A", "timestamp": 100.0, "direction": "PUT", "rank_score": 12, "candidate_id": "a2"},
            {"asset": "A", "timestamp": 100.0, "direction": "CALL", "rank_score": 11, "candidate_id": "a3"},
            {"asset": "A", "timestamp": 200.0, "direction": "PUT", "rank_score": 9, "candidate_id": "a4"},
            {"asset": "A", "timestamp": 230.0, "direction": "PUT", "rank_score": 9, "candidate_id": "a5"},
            {"asset": "A", "timestamp": 300.0, "direction": "PUT", "rank_score": 9, "candidate_id": "a6"},
        ]
        placed = _place_selected_rows(records)
        # 100.0 has conflicting PUT/CALL -> skipped; 230 inside 60s cooldown.
        self.assertEqual(["a4", "a6"], [item["candidate_id"] for item in placed])


if __name__ == "__main__":
    unittest.main()
