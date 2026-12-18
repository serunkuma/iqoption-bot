"""Per-lane journal/ledger isolation and chronological shutdown consolidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import runner
from engines.contracts import TickData
from engines.research import trade_reconstruction
from engines.reporting import run_report
from engines.runtime.session import RunSession
from engines.signal.event_driven.ledger import CandidateLedger
from engines.signal.runtime import SignalRuntime
from engines.storage.decisions import DecisionJournal
from settings import load_settings
from tests.test_multi_asset import multi_lane_payload
from tools.manual import cli as manual_cli


def _read_jsonl(path: Path):
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class _NoSignalTrigger:
    def update_from_context(self, tick, state):
        return None

    def generate_signal(self, *, tick, state):
        return None


class LaneJournalIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        calibration = self.root / "config" / "test_event.json"
        calibration.parent.mkdir(parents=True)
        calibration.write_text("{}", encoding="utf-8")
        path = self.root / "settings.json"
        path.write_text(
            json.dumps(multi_lane_payload(self.root, count=2)), encoding="utf-8"
        )
        self.settings = load_settings(path, paper=True, repo_root=self.root)
        self.plans = runner._build_plans(self.settings)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _open_session(self, *, prefix: str = "paper") -> RunSession:
        return RunSession.open(
            self.settings,
            lane=self.plans[0].lane,
            calibration=self.plans[0].calibration,
            prefix=prefix,
            include_ticks=False,
            plans=self.plans,
        )

    def test_storage_rejects_shared_multi_asset_instances(self) -> None:
        with self.assertRaises(ValueError):
            DecisionJournal(
                source="paper",
                run_id="r1",
                root=self.root / "decisions",
                assets=["US2000_N", "XAUUSD_op"],
            )
        with self.assertRaises(ValueError):
            CandidateLedger(
                source="paper",
                run_id="r1",
                root=self.root / "event_ledger",
                assets=["US2000_N", "XAUUSD_op"],
            )

    def test_per_lane_writers_isolate_labels_and_ids(self) -> None:
        journal_a = DecisionJournal(
            source="paper",
            run_id="run-1",
            root=self.root / "decisions",
            assets=["US2000_N"],
        )
        journal_b = DecisionJournal(
            source="paper",
            run_id="run-1",
            root=self.root / "decisions",
            assets=["XAUUSD_op"],
        )
        ledger_a = CandidateLedger(
            source="paper",
            run_id="run-1",
            root=self.root / "event_ledger",
            assets=["US2000_N"],
        )
        ledger_b = CandidateLedger(
            source="paper",
            run_id="run-1",
            root=self.root / "event_ledger",
            assets=["XAUUSD_op"],
        )
        try:
            decision_a = journal_a.record(
                timestamp=100.0,
                asset="US2000_N",
                entry_price=100.0,
                direction="CALL",
                action="take",
                primary_reason="signal_selected",
            )
            decision_b = journal_b.record(
                timestamp=100.0,
                asset="XAUUSD_op",
                entry_price=2000.0,
                direction="PUT",
                action="take",
                primary_reason="signal_selected",
            )
            self.assertNotEqual(decision_a, decision_b)
            self.assertIn("US2000_N", str(decision_a))
            self.assertIn("XAUUSD_op", str(decision_b))
            with self.assertRaises(ValueError):
                journal_a.record(
                    timestamp=100.0,
                    asset="XAUUSD_op",
                    entry_price=2000.0,
                    direction="CALL",
                    action="skip",
                    primary_reason="score_below_cutoff",
                )
            cand_a = ledger_a.record(
                timestamp=100.0,
                asset="US2000_N",
                entry_price=100.0,
                pip_size=1.0,
                event_id=1,
                event_direction=1,
                reading="rotation",
                direction="CALL",
                score=0.6,
                probability=0.6,
                calibrated=True,
                level=1,
                min_score=0.5,
                admitted=True,
                reason="passed",
                features={},
                available_features=(),
            )
            cand_b = ledger_b.record(
                timestamp=100.0,
                asset="XAUUSD_op",
                entry_price=2000.0,
                pip_size=0.1,
                event_id=1,
                event_direction=1,
                reading="rotation",
                direction="PUT",
                score=0.6,
                probability=0.6,
                calibrated=True,
                level=1,
                min_score=0.5,
                admitted=True,
                reason="passed",
                features={},
                available_features=(),
            )
            self.assertNotEqual(cand_a, cand_b)
            with self.assertRaises(ValueError):
                ledger_a.record(
                    timestamp=100.0,
                    asset="XAUUSD_op",
                    entry_price=2000.0,
                    pip_size=0.1,
                    event_id=1,
                    event_direction=1,
                    reading="rotation",
                    direction="CALL",
                    score=0.6,
                    probability=0.6,
                    calibrated=True,
                    level=1,
                    min_score=0.5,
                    admitted=True,
                    reason="passed",
                    features={},
                    available_features=(),
                )
            # Cross-lane ticks are ignored by the storage API itself.
            journal_a.on_tick(160.5, 1999.0, asset="XAUUSD_op")
            journal_b.on_tick(160.5, 1999.0, asset="XAUUSD_op")
            ledger_a.on_tick(160.5, 1999.0, asset="XAUUSD_op")
            ledger_b.on_tick(160.5, 1999.0, asset="XAUUSD_op")
            # Lane A stays unresolved; lane B resolves with its own price scale.
            self.assertEqual([], _read_jsonl(journal_a.directory / "labels.jsonl"))
            self.assertEqual([], _read_jsonl(ledger_a.directory / "labels.jsonl"))
            b_dec_labels = _read_jsonl(journal_b.directory / "labels.jsonl")
            b_cand_labels = _read_jsonl(ledger_b.directory / "labels.jsonl")
            self.assertEqual(1, len(b_dec_labels))
            self.assertEqual(1, len(b_cand_labels))
            self.assertEqual("XAUUSD_op", b_dec_labels[0]["asset"])
            self.assertEqual("XAUUSD_op", b_cand_labels[0]["asset"])
            self.assertEqual(1999.0, b_dec_labels[0]["price"])
            self.assertEqual(1999.0, b_cand_labels[0]["price"])
            self.assertTrue(b_dec_labels[0]["outcome"] == "win")
            # Now lane A resolves from its own tick.
            journal_a.on_tick(161.0, 99.0, asset="US2000_N")
            ledger_a.on_tick(161.0, 99.0, asset="US2000_N")
            a_dec_labels = _read_jsonl(journal_a.directory / "labels.jsonl")
            a_cand_labels = _read_jsonl(ledger_a.directory / "labels.jsonl")
            self.assertEqual(1, len(a_dec_labels))
            self.assertEqual(1, len(a_cand_labels))
            self.assertEqual("US2000_N", a_dec_labels[0]["asset"])
            self.assertEqual("US2000_N", a_cand_labels[0]["asset"])
            self.assertEqual(99.0, a_dec_labels[0]["price"])
            self.assertEqual("loss", a_dec_labels[0]["outcome"])
            self.assertFalse(a_cand_labels[0]["win"])
        finally:
            journal_a.close()
            journal_b.close()
            ledger_a.close()
            ledger_b.close()

    def test_signal_runtimes_are_wired_to_own_lane_literals(self) -> None:
        session = self._open_session()
        try:
            self.assertEqual(
                {"US2000_N", "XAUUSD_op"}, set(session.lane_ledgers)
            )
            self.assertEqual(
                {"US2000_N", "XAUUSD_op"}, set(session.lane_decisions)
            )
            self.assertIsNot(
                session.ledger_for("US2000_N"), session.ledger_for("XAUUSD_op")
            )
            self.assertIsNot(
                session.decision_journal_for("US2000_N"),
                session.decision_journal_for("XAUUSD_op"),
            )
            runtime_a = SignalRuntime(
                self.plans[0].settings,
                self.plans[0].calibration,
                _NoSignalTrigger(),
                candidate_ledger=session.ledger_for("US2000_N"),
                decision_journal=session.decision_journal_for("US2000_N"),
                run_id=session.run_id,
            )
            runtime_b = SignalRuntime(
                self.plans[1].settings,
                self.plans[1].calibration,
                _NoSignalTrigger(),
                candidate_ledger=session.ledger_for("XAUUSD_op"),
                decision_journal=session.decision_journal_for("XAUUSD_op"),
                run_id=session.run_id,
            )
            journal_a = session.decision_journal_for("US2000_N")
            journal_b = session.decision_journal_for("XAUUSD_op")
            journal_a.record(
                timestamp=100.0,
                asset="US2000_N",
                entry_price=100.0,
                direction="CALL",
                action="take",
                primary_reason="signal_selected",
            )
            journal_b.record(
                timestamp=100.0,
                asset="XAUUSD_op",
                entry_price=2000.0,
                direction="CALL",
                action="take",
                primary_reason="signal_selected",
            )
            # Interleave ticks: B crosses A's deadline first.
            runtime_b.on_tick(
                TickData(
                    current_price=2001.0,
                    previous_price=2000.0,
                    timestamp_ms=160_500,
                    asset="XAUUSD_op",
                )
            )
            self.assertEqual([], _read_jsonl(journal_a.directory / "labels.jsonl"))
            b_labels = _read_jsonl(journal_b.directory / "labels.jsonl")
            self.assertEqual(1, len(b_labels))
            self.assertEqual(2001.0, b_labels[0]["price"])
            runtime_a.on_tick(
                TickData(
                    current_price=101.0,
                    previous_price=100.0,
                    timestamp_ms=161_000,
                    asset="US2000_N",
                )
            )
            a_labels = _read_jsonl(journal_a.directory / "labels.jsonl")
            self.assertEqual(1, len(a_labels))
            self.assertEqual(101.0, a_labels[0]["price"])
        finally:
            for journal in session.lane_decisions.values():
                journal.close()
            for ledger in session.lane_ledgers.values():
                ledger.close()
            session.journals.close()
            session.close()

    def test_shutdown_consolidates_single_chronological_files(self) -> None:
        session = self._open_session(prefix="paper")
        run_id = session.run_id
        journal_a = session.decision_journal_for("US2000_N")
        journal_b = session.decision_journal_for("XAUUSD_op")
        ledger_a = session.ledger_for("US2000_N")
        ledger_b = session.ledger_for("XAUUSD_op")
        journal_a.record(
            timestamp=300.0,
            asset="US2000_N",
            entry_price=100.0,
            direction="CALL",
            action="take",
            primary_reason="signal_selected",
            candidate_id="cand-a",
        )
        journal_b.record(
            timestamp=200.0,
            asset="XAUUSD_op",
            entry_price=2000.0,
            direction="PUT",
            action="take",
            primary_reason="signal_selected",
            candidate_id="cand-b",
        )
        for ledger, symbol, price, direction in (
            (ledger_a, "US2000_N", 100.0, "CALL"),
            (ledger_b, "XAUUSD_op", 2000.0, "PUT"),
        ):
            ledger.record(
                timestamp=200.0 if symbol == "XAUUSD_op" else 300.0,
                asset=symbol,
                entry_price=price,
                pip_size=1.0,
                event_id=1,
                event_direction=1,
                reading="rotation",
                direction=direction,
                score=0.6,
                probability=0.6,
                calibrated=True,
                level=1,
                min_score=0.5,
                admitted=True,
                reason="passed",
                features={},
                available_features=(),
            )
        journal_a.on_tick(360.5, 101.0, asset="US2000_N")
        journal_b.on_tick(260.5, 1999.0, asset="XAUUSD_op")
        ledger_a.on_tick(360.5, 101.0, asset="US2000_N")
        ledger_b.on_tick(260.5, 1999.0, asset="XAUUSD_op")
        archived = session.finish(
            failed=False,
            archive=None,
            readiness={},
            shutdown_reason="test",
        )
        session.close()
        self.assertEqual("finished", archived)

        ledger_root = self.settings.storage.ledger_root / "paper" / run_id
        decision_root = self.settings.storage.decision_root / "paper" / run_id
        candidates = _read_jsonl(ledger_root / "candidates.jsonl")
        decisions = _read_jsonl(decision_root / "decisions.jsonl")
        self.assertEqual(2, len(candidates))
        self.assertEqual(["XAUUSD_op", "US2000_N"], [row["asset"] for row in candidates])
        self.assertEqual(["XAUUSD_op", "US2000_N"], [row["asset"] for row in decisions])
        self.assertTrue((ledger_root / "lanes" / "US2000_N" / "candidates.jsonl").is_file())
        self.assertTrue((decision_root / "lanes" / "XAUUSD_op" / "decisions.jsonl").is_file())
        metadata = json.loads((ledger_root / "ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(["US2000_N", "XAUUSD_op"], metadata["lanes"])
        self.assertEqual(
            "session_merged_v1", metadata["layout"]
        )
        journal_meta = json.loads(
            (decision_root / "journal.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            {"decisions": 2, "labels": 2}, journal_meta["row_counts"]
        )
        # Consolidated single files use one schema with unique IDs.
        self.assertEqual(2, len({row["decision_id"] for row in decisions}))

    def test_readers_merge_staged_lane_files_and_select_asset(self) -> None:
        ledger_root = self.root / "event_ledger"
        decision_root = self.root / "decisions"
        run_id = "run-staged"
        for symbol, price, outcome in (
            ("US2000_N", 100.0, True),
            ("XAUUSD_op", 2000.0, False),
        ):
            lane_ledger = ledger_root / "paper" / run_id / "lanes" / symbol
            lane_decision = decision_root / "paper" / run_id / "lanes" / symbol
            lane_ledger.mkdir(parents=True)
            lane_decision.mkdir(parents=True)
            cand_id = f"paper-{run_id}-{symbol}-00000001"
            dec_id = f"paper-{run_id}-{symbol}-d00000001"
            (lane_ledger / "candidates.jsonl").write_text(
                json.dumps(
                    {
                        "candidate_id": cand_id,
                        "asset": symbol,
                        "timestamp": 100.0 if symbol == "US2000_N" else 90.0,
                        "entry_price": price,
                        "direction": "CALL",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (lane_ledger / "labels.jsonl").write_text(
                json.dumps(
                    {
                        "candidate_id": cand_id,
                        "asset": symbol,
                        "expiry": 60,
                        "price": price + (1 if outcome else -1),
                        "win": outcome,
                        "missing": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (lane_decision / "decisions.jsonl").write_text(
                json.dumps(
                    {
                        "decision_id": dec_id,
                        "candidate_id": cand_id,
                        "asset": symbol,
                        "timestamp": 100.0 if symbol == "US2000_N" else 90.0,
                        "entry_price": price,
                        "direction": "CALL",
                        "action": "take",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (lane_decision / "labels.jsonl").write_text(
                json.dumps(
                    {
                        "decision_id": dec_id,
                        "candidate_id": cand_id,
                        "asset": symbol,
                        "outcome": "win" if outcome else "loss",
                        "win": outcome,
                        "missing": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        manual_settings = SimpleNamespace(
            storage=SimpleNamespace(
                ledger_root=ledger_root,
                decision_root=decision_root,
                run_root=self.root / "runs",
            )
        )
        runs = manual_cli._discover_runs(manual_settings, None)
        self.assertEqual([run_id], [run["run_id"] for run in runs])
        loaded = manual_cli._load_run(manual_settings, runs[0])
        self.assertEqual(2, len(loaded["rows"]))
        self.assertEqual(2, len(loaded["labels"]))
        decisions, labels = manual_cli._load_journal(manual_settings, runs[0])
        self.assertEqual(2, len(decisions))
        self.assertEqual(2, len(labels))
        env = trade_reconstruction.ResearchEnvironment(
            repo_root=self.root,
            data_root=self.root,
            run_root=self.root / "runs",
            ledger_root=ledger_root,
            tick_root=self.root / "ticks",
            datasets_root=self.root / "datasets",
        )
        faux_run = {"mode": "paper", "run_id": run_id}
        candidates, _ = trade_reconstruction._load_ledger(env, faux_run, "US2000_N")
        self.assertEqual(["US2000_N"], [row["asset"] for row in candidates])
        decisions, _, path = trade_reconstruction._load_decision_journal(
            env, faux_run, "US2000_N"
        )
        self.assertEqual(["US2000_N"], [row["asset"] for row in decisions])
        self.assertEqual("US2000_N", path.parent.name)
        summary = run_report._candidate_summary(ledger_root / "paper" / run_id)
        self.assertEqual(2, summary["total"])


if __name__ == "__main__":
    unittest.main()
