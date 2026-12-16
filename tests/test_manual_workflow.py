"""Tests for manual-mode workflows, decision journal, competition, and signal-only."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.events.reason_codes import (
    DECISION_REASON_CODES,
    normalize_reason_codes,
    reason_codes_from_text,
)
from engines.execution.signal_only import SignalOnlyExecution
from engines.signal.event_driven.manual_profiles import ManualProfileRouter
from engines.signal.event_driven.trigger import (
    SIGNAL_CONFLICT_MIN_GAP,
    _select_clear_winner,
    TriggerEngine,
)
from engines.storage.decisions import DecisionJournal
from settings import ManualSettings, load_settings
from tests.event_helpers import decision_features, decision_levels, make_event
from tests.paper_helpers import make_signal, write_settings
from tests.test_event_package import EventPackageTest, FakePackage, snapshot_and_event
from tools.manual.cli import (
    _compare_manual_model,
    _dataset_rows,
    _journal_summary,
    _simulate_decision_backtest,
)

ROOT = Path(__file__).resolve().parents[1]


class ReasonCodeTest(unittest.TestCase):
    def test_codes_are_canonical_and_deduplicated(self) -> None:
        self.assertIn("signal_conflict", DECISION_REASON_CODES)
        self.assertIn("no_clear_signal", DECISION_REASON_CODES)
        codes = normalize_reason_codes(
            ["location", "location", "not_a_code", "no_trigger"], "no_trigger"
        )
        self.assertEqual(["location", "no_trigger"], codes)

    def test_text_and_veto_mapping(self) -> None:
        codes = reason_codes_from_text(
            "playbook_vetoed",
            vetoes=["volatility_dead", "rotation_against_strong_180s_without_rejection"],
        )
        self.assertIn("volatility_dead", codes)
        self.assertIn("against_trend", codes)
        self.assertIn("rule_violation", codes)
        conflict = reason_codes_from_text("signal_conflict")
        self.assertIn("signal_conflict", conflict)


class DecisionJournalTest(unittest.TestCase):
    def test_records_decisions_labels_and_closes_missing(self) -> None:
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
                event_id=4,
                reading="rotation",
                direction="PUT",
                trigger_level="high_3",
                workflow="auto",
                execution_policy="signal_only",
                engine_mode="manual",
                action="take",
                reason_codes=["location", "no_trigger"],
                primary_reason="signal_selected",
                scores={"total": 14, "max": 17},
                manual_probability=0.61,
                playbook={"id": "pb-e4-rotation-liquidity-sweep-reversal"},
                model_opinion={"manual": {"score": 0.61}},
                profile={"profile_id": "balanced"},
                policy={"policy_sha256": "abc"},
                decision_source="manual_rubric",
                candidate_rank=1,
                clear_winner=True,
                signal_conflict=False,
            )
            self.assertIsNotNone(decision_id)
            journal.on_tick(160.0, 101.0)
            second = journal.record(
                timestamp=200.0,
                asset="US2000_N",
                entry_price=100.0,
                direction="CALL",
                action="skip",
                primary_reason="manual_skip",
            )
            self.assertIsNotNone(second)
            journal.close()
            decisions = [
                json.loads(line)
                for line in (journal.directory / "decisions.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            labels = [
                json.loads(line)
                for line in (journal.directory / "labels.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            self.assertEqual(2, len(decisions))
            self.assertEqual("take", decisions[0]["action"])
            self.assertEqual("signal_only", decisions[0]["execution_policy"])
            self.assertEqual("manual", decisions[0]["engine_mode"])
            self.assertEqual(1, decisions[0]["candidate_rank"])
            self.assertEqual(2, len(labels))
            self.assertEqual("loss", labels[0]["outcome"])
            self.assertTrue(labels[1]["missing"])


class CompetitionTest(unittest.TestCase):
    def test_clear_winner_and_conflict_and_gap(self) -> None:
        first = {"key": 1, "direction": "CALL", "rank_score": 12.0}
        second = {"key": 2, "direction": "PUT", "rank_score": 11.0}
        conflict = _select_clear_winner([first, second])
        self.assertFalse(conflict["clear"])
        self.assertEqual("signal_conflict", conflict["gate"])
        self.assertIsNone(conflict["winner"])
        near = {"key": 2, "direction": "CALL", "rank_score": 11.0}
        no_clear = _select_clear_winner([first, near])
        self.assertFalse(no_clear["clear"])
        self.assertEqual("no_clear_signal", no_clear["gate"])
        far = {"key": 2, "direction": "PUT", "rank_score": 9.0}
        clear = _select_clear_winner([first, far])
        self.assertTrue(clear["clear"])
        self.assertEqual(first, clear["winner"])
        self.assertEqual(SIGNAL_CONFLICT_MIN_GAP, 2.0)

    def _trigger(self, package, state):
        t = EventPackageTest("test_package_emits_signal_and_ledger_row")
        t.setUp()
        trigger = t._trigger(package)
        return t, trigger

    def test_decision_journal_records_selected_and_conflict(self) -> None:
        t = EventPackageTest("test_package_emits_signal_and_ledger_row")
        t.setUp()
        try:
            snapshot, event = snapshot_and_event()
            trigger = t._trigger(FakePackage(candidate_policy="edge_rotation"))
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
            event4 = make_event(
                event_id=4,
                features=decision_features(),
                levels=decision_levels(),
                price=float(snapshot.source.current_price),
                timestamp=float(snapshot.source.event_timestamp),
            )
            signal = trigger._generate_package_signal([event4], snapshot, state)
            self.assertIsNotNone(signal)
            self.assertTrue(decisions)
            selected = [row for row in decisions if row["action"] == "take"]
            self.assertEqual(1, len(selected))
            self.assertEqual("signal_selected", selected[0]["primary_reason"])
            self.assertTrue(selected[0]["clear_winner"])

            decisions.clear()
            trigger2 = t._trigger(FakePackage())
            state.decision_sink = lambda **row: decisions.append(dict(row))
            event1 = make_event(
                event_id=1,
                features=decision_features(),
                levels=decision_levels(),
                price=float(snapshot.source.current_price),
                timestamp=float(snapshot.source.event_timestamp),
            )
            blocked = trigger2._generate_package_signal([event1], snapshot, state)
            self.assertIsNone(blocked)
            self.assertIn(trigger2.last_rejection["gate"], ("signal_conflict", "no_clear_signal"))
            self.assertGreaterEqual(len(decisions), 2)
            self.assertTrue(all(row["action"] == "skip" for row in decisions))
            self.assertTrue(
                all(
                    row["primary_reason"] in ("signal_conflict", "no_clear_signal")
                    for row in decisions
                )
            )
            self.assertTrue(all(row["clear_winner"] is False for row in decisions))
        finally:
            t.tearDown()


class ManualProfileRouterTest(unittest.TestCase):
    def test_preloaded_profiles_route_deterministically_and_honor_hysteresis(self) -> None:
        settings = load_settings("settings.json", repo_root=ROOT)
        settings = replace(
            settings,
            manual=ManualSettings(
                enabled=True,
                profiles_path=Path("config/manual/profiles.json"),
                active_profile=None,
                auto_route=True,
                hysteresis_seconds=300.0,
            ),
        )
        router = ManualProfileRouter.from_settings(settings)
        assert router is not None
        self.assertEqual(
            {"balanced", "trend_continuation", "range_rotation"},
            set(router.profiles),
        )
        trend_snapshot = SimpleNamespace(
            structure=SimpleNamespace(
                ready=True, break_state="breaking_up", break_direction=1, source="1h"
            )
        )
        range_snapshot = SimpleNamespace(
            structure=SimpleNamespace(
                ready=True, break_state="none", break_direction=0, source="1h"
            )
        )
        self.assertEqual("trend_continuation", router.route(trend_snapshot)[0])
        self.assertEqual("range_rotation", router.route(range_snapshot)[0])
        selected = router.select(
            range_snapshot, current_profile=None, now=100.0, last_switch_at=None
        )
        self.assertEqual("range_rotation", selected.profile_id)
        held = router.select(
            trend_snapshot,
            current_profile="range_rotation",
            now=150.0,
            last_switch_at=100.0,
        )
        self.assertFalse(held.changed)
        self.assertEqual("range_rotation", held.profile_id)
        self.assertEqual("hysteresis_hold", held.reason)
        switched = router.select(
            trend_snapshot,
            current_profile="range_rotation",
            now=500.0,
            last_switch_at=100.0,
        )
        self.assertTrue(switched.changed)
        self.assertEqual("trend_continuation", switched.profile_id)


class SignalOnlyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_signal_only_execution_journals_signal_but_returns_no_trade(self) -> None:
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution={"stake": 1.0, "signal_only": True},
        )
        self.assertTrue(settings.execution.signal_only)
        state = SimpleNamespace()
        execution = SignalOnlyExecution(settings, state, run_id="r")
        await execution.start()
        result = await execution.on_signal(make_signal(), 100.0, 100.0)
        self.assertIsNone(result)
        self.assertEqual(1, execution.signal_count)
        status = execution.status()
        self.assertEqual("signal_only", status["execution_policy"])
        self.assertTrue(status["signal_only"])
        self.assertEqual(0, status["portfolio"]["open_trades"])

    def test_settings_flag_and_signal_only_manual_validation(self) -> None:
        settings = write_settings(
            self.root,
            mode="paper",
            payout=0.86,
            execution={"stake": 1.0, "signal_only": True},
            manual={
                "enabled": True,
                "profiles_path": str(ROOT / "config" / "manual" / "profiles.json"),
                "active_profile": "balanced",
                "auto_route": False,
            },
        )
        self.assertTrue(settings.execution.signal_only)
        self.assertTrue(settings.manual.enabled)
        payload = settings.to_dict()
        self.assertTrue(payload["execution"]["signal_only"])
        self.assertIn("profiles_path", payload["manual"])


class ManualToolFunctionsTest(unittest.TestCase):
    def _decisions(self):
        return [
            {
                "decision_id": "d1",
                "timestamp": 100.0,
                "asset": "US2000_N",
                "event_id": 4,
                "reading": "rotation",
                "direction": "PUT",
                "action": "take",
                "primary_reason": "signal_selected",
                "reason_codes": ["signal_selected"],
                "manual_probability_bucket": "60-65",
                "playbook": {"band": "edge_high", "conviction": 0.5},
                "model_opinion": {"trained": {"filter_probability": 0.61}},
            },
            {
                "decision_id": "d2",
                "timestamp": 161.0,
                "asset": "US2000_N",
                "event_id": 4,
                "reading": "rotation",
                "direction": "PUT",
                "action": "take",
                "primary_reason": "signal_selected",
                "reason_codes": ["signal_selected"],
                "manual_probability_bucket": "55-60",
                "playbook": {"band": "edge_moderate", "conviction": 0.2},
                "model_opinion": {"trained": {"filter_probability": 0.45}},
            },
            {
                "decision_id": "d3",
                "timestamp": 200.0,
                "asset": "US2000_N",
                "event_id": 4,
                "reading": "rotation",
                "direction": "PUT",
                "action": "skip",
                "primary_reason": "no_trigger",
                "reason_codes": ["no_trigger"],
                "manual_probability_bucket": "below_50",
                "playbook": {},
                "model_opinion": {"trained": {"filter_probability": 0.40}},
            },
        ]

    def test_journal_summary_backtest_compare_and_dataset(self) -> None:
        decisions = self._decisions()
        labels = {
            "d1": {"outcome": "win"},
            "d2": {"outcome": "loss"},
            "d3": {"outcome": "win"},
        }
        summary = _journal_summary(decisions, labels, payout=0.86)
        self.assertEqual(3, summary["decisions"])
        self.assertEqual(2, summary["actions"]["take"])
        self.assertEqual(1, summary["actions"]["skip"])
        self.assertIn("signal_selected", summary["reason_codes"])

        fixed = _simulate_decision_backtest(
            decisions,
            labels,
            payout=0.86,
            base_stake=1.0,
            stake_mode="fixed",
            max_multiplier=2.0,
            stake_step=0.01,
            band_caps={"edge_high": 2.0, "edge_moderate": 1.5},
        )
        self.assertEqual(2, fixed["trades"])
        self.assertAlmostEqual(0.86 - 1.0, fixed["pnl"])

        dynamic = _simulate_decision_backtest(
            decisions,
            labels,
            payout=0.86,
            base_stake=1.0,
            stake_mode="dynamic",
            max_multiplier=2.0,
            stake_step=0.01,
            band_caps={"edge_high": 2.0, "edge_moderate": 1.5},
        )
        self.assertEqual(2, dynamic["trades"])
        # d1: win at 1.5x stake = +1.29; d2: loss at 1.1x = -1.10
        self.assertAlmostEqual(0.19, dynamic["pnl"], places=2)

        ledger_data = {
            "rows": [
                {
                    "candidate_id": "c1",
                    "asset": "US2000_N",
                    "timestamp": 100.0,
                    "event_id": 4,
                    "reading": "rotation",
                    "direction": "PUT",
                    "filter_probability": 0.61,
                    "context_card": {"schema_version": "1.1.0"},
                },
                {
                    "candidate_id": "c2",
                    "asset": "US2000_N",
                    "timestamp": 161.0,
                    "event_id": 4,
                    "reading": "rotation",
                    "direction": "PUT",
                    "filter_probability": 0.45,
                    "context_card": {"schema_version": "1.1.0"},
                },
                {
                    "candidate_id": "c3",
                    "asset": "US2000_N",
                    "timestamp": 200.0,
                    "event_id": 4,
                    "reading": "rotation",
                    "direction": "PUT",
                    "filter_probability": 0.40,
                    "context_card": {"schema_version": "1.1.0"},
                },
            ],
            "labels": {
                "c1": {"win": True, "outcome": "win"},
                "c2": {"win": False, "outcome": "loss"},
                "c3": {"win": True, "outcome": "win"},
            },
        }
        comparison = _compare_manual_model(
            decisions, ledger_data, threshold=0.5376, payout=0.86
        )
        self.assertEqual(1, comparison["quadrants"]["both_take"]["wins"])
        self.assertEqual(1, comparison["quadrants"]["manual_only"]["losses"])
        self.assertEqual(0, comparison["unmatched_decisions"])
        dataset = _dataset_rows(decisions, ledger_data["rows"], ledger_data["labels"])
        self.assertEqual(3, len(dataset))
        self.assertEqual("win", dataset[0]["outcome"])
        self.assertIn("context_card", dataset[0])


if __name__ == "__main__":
    unittest.main()
