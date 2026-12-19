"""Account-based settings, signal sets, probability bands, and signal-only risk."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.execution.signal_only import SignalOnlyExecution
from engines.risk.engine import RiskEngine
from engines.runtime.session import broker_journal_path
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import CalibrationCurve
from engines.signal.event_driven.playbook_matcher import (
    FALLBACK_PROBABILITY_BANDS,
    classify_probability_band,
    load_matcher_policy,
    probability_admission,
)
from engines.signal.event_driven.trigger import TriggerEngine
from engines.signal.lane import build_lane
from engines.storage.decisions import DecisionJournal
from settings import SettingsError, load_settings
from tests.event_helpers import decision_features, decision_levels, make_event
from tests.paper_helpers import make_signal, write_settings
from tests.test_event_package import snapshot_and_event


ROOT = Path(__file__).resolve().parents[1]


class AccountResolutionTest(unittest.TestCase):
    def test_real_settings_resolve_accounts(self) -> None:
        demo = load_settings(
            "settings.json",
            account="demo",
            repo_root=ROOT,
            lane_set="non_otc",
        )
        live = load_settings(
            "settings.json",
            account="live",
            repo_root=ROOT,
            lane_set="non_otc",
        )
        tournament1 = load_settings(
            "settings.json",
            account="tournament1",
            repo_root=ROOT,
            lane_set="non_otc",
        )
        tournament2 = load_settings(
            "settings.json",
            account="tournament2",
            repo_root=ROOT,
            lane_set="non_otc",
        )
        tournament3 = load_settings(
            "settings.json",
            account="tournament3",
            repo_root=ROOT,
            lane_set="otc",
        )
        # non_otc catalog carries the three manual trading lanes and seven
        # collect-only research lanes.
        self.assertEqual(
            [
                "EU50_N",
                "FR40_N",
                "GER30_N",
                "UK100_N",
                "HK33_N",
                "US2000_N",
                "XAUUSD_op",
                "USOUSD_op",
                "AXY",
                "BTCUSD_op",
            ],
            [lane.symbol for lane in demo.lanes],
        )
        for symbol in ("US2000_N", "XAUUSD_op", "USOUSD_op"):
            self.assertFalse(demo.lane(symbol).collect_only)
        for symbol in ("EU50_N", "AXY", "HK33_N"):
            self.assertTrue(demo.lane(symbol).collect_only)
        self.assertFalse(any(sym in demo.symbols for sym in ("US30_N", "US100_N", "DXY")))
        for lane in demo.lanes:
            self.assertGreater(float(lane.asset.min_tick_size), 0.0)
            self.assertGreater(float(lane.asset.pip_size), 0.0)
        self.assertEqual(3, demo.execution.max_open_trades)
        self.assertEqual(4, demo.configured_max_open_trades)
        self.assertEqual("demo", demo.mode)
        self.assertEqual("demo", demo.account_name)
        self.assertEqual("demo", demo.account_kind)
        self.assertEqual("manual", demo.signal_set_name)
        self.assertEqual("manual", demo.signal.mode)
        self.assertEqual(8777, demo.bridge.port)
        self.assertEqual(108121381, demo.execution.demo_balance_id)
        self.assertEqual(1.0, demo.execution.stake)
        self.assertEqual("fixed", demo.execution.stake_mode)
        self.assertEqual(1, demo.execution.max_open_trades_per_asset)
        self.assertTrue(demo.execution.demo_only)
        self.assertEqual(86, demo.execution.min_payout)
        self.assertTrue(
            demo.execution.demo_journal_path.as_posix().endswith(
                "data/trade/demo-orders.jsonl"
            )
        )
        demo.validate_for_mode()

        self.assertEqual("live", live.mode)
        self.assertEqual("live", live.account_name)
        self.assertEqual("live", live.account_kind)
        self.assertEqual("manual", live.signal_set_name)
        self.assertEqual(8766, live.bridge.port)
        self.assertEqual(12633665, live.execution.live_balance_id)
        self.assertFalse(live.execution.demo_only)
        self.assertEqual(1, live.execution.max_open_trades)
        self.assertEqual(1, live.execution.max_open_trades_per_asset)
        self.assertFalse(live.execution.martingale.enabled)
        self.assertFalse(live.execution.dynamic_stake.enabled)
        self.assertEqual("fixed", live.execution.stake_mode)
        self.assertEqual(1.0, live.execution.stake)
        self.assertEqual(86, live.execution.min_payout)
        live.validate_for_mode()

        self.assertEqual(8767, tournament1.bridge.port)
        self.assertEqual(1178575504, tournament1.execution.live_balance_id)
        self.assertEqual(1.0, tournament1.execution.stake)
        self.assertEqual("fixed", tournament1.execution.stake_mode)
        tournament1.validate_for_mode()

        self.assertEqual(8768, tournament2.bridge.port)
        self.assertEqual(1178610277, tournament2.execution.live_balance_id)
        self.assertEqual(3.0, tournament2.execution.stake)
        self.assertEqual("martingale", tournament2.execution.stake_mode)
        self.assertEqual(3, tournament2.execution.max_open_trades)
        self.assertEqual(3, tournament2.configured_max_open_trades)
        self.assertFalse(tournament2.execution.dynamic_stake.enabled)
        self.assertTrue(tournament2.execution.martingale.enabled)
        self.assertEqual("account", tournament2.execution.martingale.scope)
        self.assertEqual(4, tournament2.execution.martingale.max_level)
        self.assertEqual((3.0, 7.0, 15.0, 33.0), tournament2.execution.martingale.amounts)
        self.assertEqual("reset", tournament2.execution.martingale.on_bust)
        self.assertEqual(86, tournament2.execution.min_payout)
        tournament2.validate_for_mode()

        self.assertEqual(
            [
                "DOTUSD_OTC",
                "LTCUSD_OTC",
                "SOLUSD_OTC",
                "ETHUSD_OTC",
                "TRON_OTC",
                "XPTUSD_OTC",
                "COFFEE_OTC",
            ],
            [lane.symbol for lane in tournament3.lanes],
        )
        self.assertTrue(all(not lane.collect_only for lane in tournament3.lanes))
        self.assertEqual(8769, tournament3.bridge.port)
        self.assertEqual(1178610290, tournament3.execution.live_balance_id)
        self.assertEqual("signal_v6_otc", tournament3.signal_set_name)
        self.assertEqual("signal_v6", tournament3.signal.engine)
        self.assertEqual("trained", tournament3.signal.mode)
        self.assertEqual(("tournament3",), tournament3.signal.live_pilot_accounts)
        self.assertEqual(5.0, tournament3.execution.stake)
        self.assertEqual("dynamic", tournament3.execution.stake_mode)
        self.assertEqual(7, tournament3.execution.max_open_trades)
        self.assertEqual(7, tournament3.configured_max_open_trades)
        self.assertEqual(1, tournament3.execution.max_open_trades_per_asset)
        self.assertTrue(tournament3.execution.dynamic_stake.enabled)
        self.assertEqual(2.0, tournament3.execution.dynamic_stake.max_multiplier)
        self.assertEqual(10.0, tournament3.execution.dynamic_stake.max_stake)
        self.assertFalse(tournament3.execution.martingale.enabled)
        self.assertEqual(84, tournament3.execution.min_payout)
        tournament3.validate_for_mode()
        lane = build_lane(tournament3.with_lane("DOTUSD_OTC"))
        self.assertEqual("signal_v6", lane.engine)
        self.assertEqual("trained", lane.calibration.mode)
        self.assertTrue(lane.calibration.live_pilot)
        self.assertEqual("insufficient_validation", lane.calibration.evidence_status)
        self.assertFalse(lane.calibration.production_ready)

    def test_per_account_order_journals_and_ledgers_are_separate(self) -> None:
        demo = load_settings(
            "settings.json", account="demo", repo_root=ROOT, lane_set="non_otc"
        )
        live = load_settings(
            "settings.json", account="live", repo_root=ROOT, lane_set="non_otc"
        )
        tournament1 = load_settings(
            "settings.json", account="tournament1", repo_root=ROOT, lane_set="non_otc"
        )
        tournament2 = load_settings(
            "settings.json", account="tournament2", repo_root=ROOT, lane_set="non_otc"
        )
        tournament3 = load_settings(
            "settings.json", account="tournament3", repo_root=ROOT, lane_set="otc"
        )
        journal_names = {
            broker_journal_path(account).name
            for account in (demo, live, tournament1, tournament2, tournament3)
        }
        self.assertEqual(
            {
                "demo-orders.jsonl",
                "live-orders.jsonl",
                "tournament1-orders.jsonl",
                "tournament2-orders.jsonl",
                "tournament3-orders.jsonl",
            },
            journal_names,
        )
        ledger_roots = {
            account.execution.live_ledger_root
            for account in (live, tournament1, tournament2, tournament3)
        }
        self.assertEqual(4, len(ledger_roots))
        self.assertEqual(
            ledger_roots,
            {
                (ROOT / "data/trade/live-ledger").resolve(),
                (ROOT / "data/trade/tournament1-ledger").resolve(),
                (ROOT / "data/trade/tournament2-ledger").resolve(),
                (ROOT / "data/trade/tournament3-ledger").resolve(),
            },
        )
        # Market data roots remain shared across accounts.
        self.assertEqual(demo.storage.tick_root, live.storage.tick_root)
        self.assertEqual(demo.storage.decision_root, live.storage.decision_root)
        self.assertEqual(
            demo.storage.data_root, live.storage.data_root
        )

    def test_paper_and_signal_only_modifiers_use_account_risk(self) -> None:
        live = load_settings("settings.json", account="live", repo_root=ROOT)
        paper = load_settings(
            "settings.json",
            account="live",
            repo_root=ROOT,
            lane_set="non_otc",
            paper=True,
        )
        signal_only = load_settings(
            "settings.json", account="live", repo_root=ROOT, signal_only=True
        )
        self.assertEqual("paper", paper.mode)
        self.assertEqual("live", paper.account_kind)
        self.assertEqual(live.execution.stake, paper.execution.stake)
        self.assertEqual(live.execution.max_open_trades, paper.execution.max_open_trades)
        self.assertEqual("live", signal_only.mode)
        self.assertEqual("live", signal_only.account_kind)
        self.assertTrue(signal_only.execution.signal_only)
        with self.assertRaises(SettingsError):
            load_settings(
                "settings.json",
                account="live",
                repo_root=ROOT,
                paper=True,
                signal_only=True,
            )

    def test_unknown_account_lists_known_accounts(self) -> None:
        with self.assertRaises(SettingsError) as caught:
            load_settings("settings.json", account="ghost", repo_root=ROOT)
        self.assertIn("demo", str(caught.exception))
        self.assertIn("live", str(caught.exception))
        self.assertIn("tournament2", str(caught.exception))

    def test_test_sandbox_file_is_selected_explicitly(self) -> None:
        path = ROOT / "settings.test.json"
        if not path.is_file():
            self.skipTest("local settings.test.json sandbox is not present")
        sandbox = load_settings(
            "settings.test.json", account="live", repo_root=ROOT
        )
        self.assertEqual("settings.test.json", sandbox.source_path.name)

    def test_live_paper_uses_manual_profile_calibration(self) -> None:
        paper = load_settings(
            "settings.json",
            account="live",
            repo_root=ROOT,
            lane_set="non_otc",
            paper=True,
        )
        lane = build_lane(paper.with_lane("US2000_N"))
        self.assertIsNone(lane.package)
        self.assertEqual("manual", lane.calibration.mode)
        self.assertEqual("aggressive", lane.calibration.profile_id)
        self.assertEqual("paper", paper.mode)

    def test_manual_signal_set_is_selectable_per_account(self) -> None:
        raw = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
        fixture = str((ROOT / "tests" / "fixtures" / "v2_manual_profile.json").resolve())
        raw["signal_sets"]["manual"]["profiles"]["XAUUSD_op"] = fixture
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            settings = load_settings(
                path, account="demo", repo_root=ROOT, lane_set="non_otc"
            )
        self.assertEqual("manual", settings.signal_set_name)
        self.assertEqual("manual", settings.signal.mode)
        self.assertEqual(
            fixture,
            raw["signal_sets"]["manual"]["profiles"]["XAUUSD_op"],
        )
        self.assertIn("XAUUSD_op", raw["signal_sets"]["manual"]["profiles"])
        settings.validate_for_mode()
        lane = build_lane(settings.with_lane("XAUUSD_op"))
        self.assertEqual("manual", lane.calibration.mode)
        self.assertEqual("balanced", lane.calibration.profile_id)
        self.assertTrue(lane.calibration.profile_calibration)
        self.assertEqual(16, len(lane.calibration.profile_calibration["probabilities_by_total"]))
        self.assertTrue(lane.calibration.condition_risk.get("conditions"))
        self.assertAlmostEqual(0.005, lane.calibration.min_tick_size("XAUUSD_op"))
        self.assertAlmostEqual(0.1, lane.calibration.pip_size("XAUUSD_op"))


class ProbabilityBandPolicyTest(unittest.TestCase):
    def test_policy_file_has_eight_canonical_bands(self) -> None:
        policy = load_matcher_policy(
            ROOT / "config" / "playbooks" / "matcher-policy.json", repo_root=ROOT
        )
        bands = policy.payload["probability_bands"]
        self.assertEqual(
            [
                "below_breakeven",
                "edge_low_1",
                "edge_low_2",
                "edge_low_3",
                "edge_moderate_1",
                "edge_moderate_2",
                "edge_high_1",
                "edge_high_2",
            ],
            [band["id"] for band in bands],
        )
        caps = {band["id"]: band["cap"] for band in bands}
        admissions = {band["id"]: band["admission"] for band in bands}
        self.assertEqual(1.0, caps["below_breakeven"])
        self.assertEqual(1.0, caps["edge_low_1"])
        self.assertEqual(1.0, caps["edge_low_3"])
        self.assertEqual(1.25, caps["edge_moderate_1"])
        self.assertEqual(1.5, caps["edge_moderate_2"])
        self.assertEqual(1.75, caps["edge_high_1"])
        self.assertEqual(2.0, caps["edge_high_2"])
        self.assertEqual("deny", admissions["below_breakeven"])
        for band_id in ("edge_low_1", "edge_low_2", "edge_low_3"):
            self.assertEqual("allow_fixed", admissions[band_id])
        for band_id in (
            "edge_moderate_1",
            "edge_moderate_2",
            "edge_high_1",
            "edge_high_2",
        ):
            self.assertEqual("allow", admissions[band_id])
        self.assertEqual(8, len(FALLBACK_PROBABILITY_BANDS))

    def test_classification_and_unknown_denial(self) -> None:
        bands = load_matcher_policy(
            ROOT / "config" / "playbooks" / "matcher-policy.json", repo_root=ROOT
        ).payload["probability_bands"]
        self.assertEqual(("unknown", "deny"), probability_admission(None, bands))
        self.assertEqual(("unknown", "deny"), probability_admission("bad", bands))
        self.assertEqual(("below_breakeven", "deny"), probability_admission(0.50, bands))
        self.assertEqual(("edge_low_1", "allow_fixed"), probability_admission(0.537634, bands))
        self.assertEqual(("edge_low_2", "allow_fixed"), probability_admission(0.555, bands))
        self.assertEqual(("edge_low_3", "allow_fixed"), probability_admission(0.57, bands))
        self.assertEqual(("edge_moderate_1", "allow"), probability_admission(0.585, bands))
        self.assertEqual(("edge_moderate_2", "allow"), probability_admission(0.60, bands))
        self.assertEqual(("edge_high_1", "allow"), probability_admission(0.62, bands))
        self.assertEqual(("edge_high_2", "allow"), probability_admission(0.65, bands))
        self.assertEqual("below_breakeven", classify_probability_band(0.2, bands)["id"])
        self.assertIsNone(classify_probability_band(-0.1, bands))

    def test_journal_records_probability_band_not_legacy_bucket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = DecisionJournal(
                source="paper", run_id="r1", root=Path(tmp), assets=("US2000_N",)
            )
            decision_id = journal.record(
                timestamp=100.0,
                asset="US2000_N",
                entry_price=100.0,
                direction="CALL",
                action="take",
                primary_reason="signal_selected",
                manual_probability=0.59,
                probability_band="edge_moderate_1",
                schedule_label=False,
            )
            self.assertIsNotNone(decision_id)
            journal.close()
            rows = [
                json.loads(line)
                for line in (
                    Path(tmp)
                    / "paper"
                    / "r1"
                    / "lanes"
                    / "US2000_N"
                    / "decisions.jsonl"
                ).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        self.assertEqual("edge_moderate_1", rows[0]["probability_band"])
        self.assertNotIn("manual_probability_bucket", rows[0])

    def test_manual_mode_denies_unknown_probability(self) -> None:
        snapshot, event = snapshot_and_event()
        calibration = EventDrivenCalibration.load(
            str(ROOT / "tests" / "fixtures" / "legacy_calibration.json")
        ).with_overrides({"decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}}})
        trigger = TriggerEngine(settings=None, calibration=calibration)
        decisions = []
        state = SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: None,
            decision_sink=lambda **row: decisions.append(row),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("probability_unknown", trigger.last_rejection["gate"])
        self.assertTrue(decisions)
        self.assertTrue(
            all(row["probability_band"] == "unknown" for row in decisions)
        )
        self.assertTrue(all("unscored" in row["reason_codes"] or "manual_skip" in row["reason_codes"] or "probability_unknown" in row["reason_codes"] for row in decisions))

    def test_manual_mode_denies_below_breakeven_probability(self) -> None:
        snapshot, event = snapshot_and_event()
        calibration = EventDrivenCalibration.load(
            str(ROOT / "tests" / "fixtures" / "legacy_calibration.json")
        ).with_overrides({"decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}}})
        calibration = replace(
            calibration,
            calibration=CalibrationCurve(fitted=True, slope=1.0, intercept=-2.0),
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        decisions = []
        state = SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: None,
            decision_sink=lambda **row: decisions.append(row),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("probability_band", trigger.last_rejection["gate"])
        self.assertTrue(all(row["probability_band"] == "below_breakeven" for row in decisions))

    def test_manual_mode_accepts_edge_low_probability(self) -> None:
        snapshot, event = snapshot_and_event()
        calibration = EventDrivenCalibration.load(
            str(ROOT / "tests" / "fixtures" / "legacy_calibration.json")
        ).with_overrides({"decision": {"min_score_by_level": {1: 0.0, 2: 0.0, 3: 0.0}}})
        calibration = replace(
            calibration,
            calibration=CalibrationCurve(fitted=True, slope=12.0, intercept=-2.44),
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        decisions = []
        state = SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: None,
            decision_sink=lambda **row: decisions.append(row),
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        self.assertTrue(decisions)
        self.assertTrue(
            all(
                row["probability_band"]
                in (
                    "edge_low_1",
                    "edge_low_2",
                    "edge_low_3",
                    "edge_moderate_1",
                    "edge_moderate_2",
                    "edge_high_1",
                    "edge_high_2",
                )
                for row in decisions
            )
        )

    def test_dynamic_edge_low_never_amplifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = write_settings(
                Path(tmp),
                execution={
                    "stake": 1.0,
                    "dynamic_stake": {"enabled": True, "max_multiplier": 2.0},
                },
                playbook={"enabled": True, "version": "v2", "mode": "shadow"},
            )
            engine = RiskEngine(settings, asset="BTCUSD_otc")
            edge_low = {
                "eligible": True,
                "decision": "pass",
                "status": "production",
                "probability_estimate": 0.55,
                "probability_source": "scorecard_v2_table",
                "sizing": {
                    "band_id": "edge_low_1",
                    "probability_band": "edge_low_1",
                    "admission": "allow_fixed",
                    "band_cap": 1.0,
                    "conviction": 1.0,
                    "probability_used": 0.55,
                    "probability_source": "scorecard_v2_table",
                },
            }
            decision = engine.evaluate(
                make_signal(), playbook_decision=edge_low, balance=100.0
            )
            self.assertTrue(decision.allowed)
            self.assertEqual(1.0, decision.stake)
            self.assertEqual(1.0, decision.band_cap)
            moderate = json.loads(json.dumps(edge_low))
            moderate["sizing"].update(
                {
                    "band_id": "edge_moderate_1",
                    "probability_band": "edge_moderate_1",
                    "band_cap": 1.25,
                }
            )
            sized = engine.evaluate(
                make_signal(), playbook_decision=moderate, balance=100.0
            )
            self.assertGreaterEqual(sized.stake, 1.0)
            self.assertLessEqual(sized.stake, 1.25)


class SignalOnlyHypotheticalTest(unittest.IsolatedAsyncioTestCase):
    async def test_signal_only_settles_hypothetical_trade_for_risk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = write_settings(
                Path(tmp),
                mode="paper",
                payout=0.86,
                execution={"stake": 1.0, "signal_only": True},
            )
            state = SimpleNamespace(session_balance=10.0)
            execution = SignalOnlyExecution(settings, state, run_id="r1")
            await execution.start()
            self.assertIsNone(
                await execution.on_signal(make_signal(), 100.0, 100.0)
            )
            self.assertEqual(1, execution.signal_count)
            # Expiry at 160s; a CALL wins when price is higher.
            self.assertIsNone(await execution.on_tick(161.0, 101.0))
            self.assertEqual(1, execution.hypothetical_trades)
            self.assertEqual(1, execution.hypothetical_wins)
            self.assertAlmostEqual(0.86, execution.hypothetical_net, places=6)
            status = execution.status()
            self.assertEqual(1, status["hypothetical_trades"])
            self.assertEqual(1, status["hypothetical_wins"])
            self.assertIsNotNone(status["last_hypothetical_settlement"])


if __name__ == "__main__":
    unittest.main()
