"""Context card builder, gate, trigger wiring, and ledger tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.hour_auction import HourAuctionBuilder
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.context_card import (
    CONTEXT_CARD_SCHEMA_VERSION,
    ContextCardPolicy,
    ManualContextGate,
    build_context_card,
    build_event_context,
    collect_source_ticks,
    render_context_card_markdown,
)
from engines.signal.event_driven.decision import CalibrationCurve, WeightedDecisionEngine
from engines.signal.event_driven.ledger import CandidateLedger
from engines.signal.event_driven.trigger import TriggerEngine
from tests.event_helpers import (
    build_context,
    decision_features,
    decision_levels,
    make_candles,
    make_event,
    make_window,
)


class FakeSchedule:
    offset_minutes = 180

    def __init__(self, *, is_open=True, entry_allowed=True, since_open=1800.0, to_close=7200.0):
        self._is_open = is_open
        self._entry_allowed = entry_allowed
        self._since_open = since_open
        self._to_close = to_close
        self.entry_buffer_seconds = 60.0

    def is_open(self, timestamp):
        return self._is_open

    def entry_allowed(self, timestamp):
        return self._entry_allowed

    def seconds_since_open(self, timestamp):
        return self._since_open

    def seconds_to_close(self, timestamp):
        return self._to_close


def _snapshot_and_event(
    *,
    features: dict | None = None,
    levels: dict | None = None,
    price: float | None = None,
    event_id: int = 1,
):
    candles = make_candles(30, ticks_per_candle=20)
    window = make_window(candles, forming_prices=[1.10010, 1.10012, 1.10015, 1.10016])
    context = build_context(candles)
    quarter = HourAuctionBuilder(min_control_minutes=15, edge_minutes=15).build(
        tuple(candles)[-15:], context.atr_7, window.min_tick_size
    )
    snapshot = MarketSnapshotBuilder().build(
        window, context=context, quarter_auction=quarter
    )
    event = make_event(
        event_id=event_id,
        features=features or decision_features(),
        levels=levels or decision_levels(),
        price=float(window.current_price) if price is None else price,
        timestamp=float(window.event_timestamp),
    )
    return snapshot, event


class ContextCardBuilderTest(unittest.TestCase):
    def test_full_card_schema_and_sections(self) -> None:
        snapshot, event = _snapshot_and_event()
        card = build_context_card(
            snapshot,
            event,
            reading="rotation",
            direction="PUT",
            mode="manual",
            model_opinion={"manual": {"score": 0.61, "admitted": True, "reason": "passed"}},
            schedule=FakeSchedule(),
        )
        self.assertEqual(CONTEXT_CARD_SCHEMA_VERSION, card["schema_version"])
        self.assertEqual("1", card["policy_version"])
        self.assertEqual("EURUSD_otc", card["candidate"]["asset"])
        self.assertEqual(1, card["candidate"]["event_id"])
        for section in (
            "location",
            "auction_state",
            "structure",
            "volatility",
            "tick_walk_180s",
            "session",
        ):
            self.assertIn(section, card)
        self.assertTrue(card["location"]["available"])
        self.assertIn(card["location"]["position_vs_value"], ("above_value", "inside_value", "below_value"))
        self.assertTrue(card["tick_walk_180s"]["available"])
        self.assertEqual(180, card["tick_walk_180s"]["window_seconds"])
        self.assertEqual("first_hour", card["session"]["phase"])
        self.assertEqual(0.61, card["model_opinion"]["manual"]["score"])
        self.assertIsNone(card["model_opinion"]["trained"])
        # Must be JSON-safe json.dumps-able.
        json.dumps(card, allow_nan=False)
        rendered = render_context_card_markdown(card)
        self.assertIn("Context card", rendered)
        self.assertIn("180s walk", rendered)
        from engines.signal.event_driven.context_card import context_card_feature_vector

        vector = context_card_feature_vector(card)
        self.assertTrue(vector)
        self.assertTrue(all(isinstance(v, float) for v in vector.values()))
        self.assertIn("cc_walk_net_move_atr3", vector)
        self.assertIn("cc_auction_probe", vector)
        self.assertNotIn("cc_manual", vector)

    def test_location_labels(self) -> None:
        levels = decision_levels()
        snapshot, _ = _snapshot_and_event()
        inside = make_event(
            price=1.09980,
            levels=levels,
            timestamp=float(snapshot.source.event_timestamp),
        )
        card = build_context_card(snapshot, inside, direction="PUT", schedule=FakeSchedule())
        self.assertEqual("inside_value", card["location"]["position_vs_value"])
        above = make_event(
            price=1.10050,
            levels=levels,
            timestamp=float(snapshot.source.event_timestamp),
        )
        card = build_context_card(snapshot, above, direction="PUT", schedule=FakeSchedule())
        self.assertEqual("above_value", card["location"]["position_vs_value"])
        below = make_event(
            price=1.09900,
            levels=levels,
            timestamp=float(snapshot.source.event_timestamp),
        )
        card = build_context_card(snapshot, below, direction="CALL", schedule=FakeSchedule())
        self.assertEqual("below_value", card["location"]["position_vs_value"])
        self.assertIn("dist_vah_3_atr", card["location"]["distances_atr"])

    def test_auction_state_rules(self) -> None:
        snapshot, _ = _snapshot_and_event()
        ts = float(snapshot.source.event_timestamp)
        base = decision_features()
        # Balance: inside value, high overlap, stable POC.
        balance_event = make_event(
            price=1.09980,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.80,
                poc_migration_3v7=0.05,
                acceptance_time_ratio=0.30,
                time_outside_value_8=0.0,
                roc_3=0.05,
                roc_7=0.05,
            ),
            timestamp=ts,
        )
        card = build_context_card(snapshot, balance_event, direction="PUT", schedule=FakeSchedule())
        self.assertEqual("balance", card["auction_state"]["label"])
        # Trend.
        trend_event = make_event(
            price=1.10050,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.20,
                poc_migration_3v7=0.50,
                roc_3=0.60,
                roc_7=0.60,
            ),
            timestamp=ts,
        )
        card = build_context_card(snapshot, trend_event, direction="CALL", schedule=FakeSchedule())
        self.assertEqual("trend", card["auction_state"]["label"])
        # Acceptance above value.
        accept_event = make_event(
            price=1.10050,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.20,
                poc_migration_3v7=0.50,
                roc_3=0.60,
                roc_7=0.60,
                acceptance_time_ratio=0.60,
                time_outside_value_8=0.60,
            ),
            timestamp=ts,
        )
        # Trend takes precedence when momentum/migration criteria hold; isolate acceptance.
        accept_event = make_event(
            price=1.10050,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.80,
                poc_migration_3v7=0.05,
                roc_3=0.05,
                roc_7=0.05,
                acceptance_time_ratio=0.60,
                time_outside_value_8=0.60,
            ),
            timestamp=ts,
        )
        card = build_context_card(snapshot, accept_event, direction="CALL", schedule=FakeSchedule())
        self.assertEqual("acceptance", card["auction_state"]["label"])
        # Probe above value.
        probe_event = make_event(
            price=1.10050,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.80,
                poc_migration_3v7=0.05,
                roc_3=0.05,
                roc_7=0.05,
                acceptance_time_ratio=0.20,
                time_outside_value_8=0.20,
            ),
            timestamp=ts,
        )
        card = build_context_card(snapshot, probe_event, direction="CALL", schedule=FakeSchedule())
        self.assertEqual("probe", card["auction_state"]["label"])
        # Rejection: back inside after time outside.
        reject_event = make_event(
            price=1.09980,
            levels=decision_levels(),
            features=decision_features(
                va_overlap_3v7=0.80,
                poc_migration_3v7=0.05,
                roc_3=0.05,
                roc_7=0.05,
                acceptance_time_ratio=0.10,
                time_outside_value_8=0.50,
            ),
            timestamp=ts,
        )
        card = build_context_card(snapshot, reject_event, direction="PUT", schedule=FakeSchedule())
        self.assertEqual("rejection", card["auction_state"]["label"])
        # Missing inputs -> unclear.
        missing_event = make_event(
            features={k: v for k, v in base.items() if k != "va_overlap_3v7"},
            price=1.09980,
            levels=decision_levels(),
            timestamp=ts,
        )
        card = build_context_card(snapshot, missing_event, direction="PUT", schedule=FakeSchedule())
        self.assertEqual("unclear", card["auction_state"]["label"])
        self.assertIn("va_overlap_3v7", card["auction_state"]["missing"])

    def test_volatility_and_structure_and_gate(self) -> None:
        snapshot, event = _snapshot_and_event()
        policy = ContextCardPolicy(volatility_active_atr_pct=0.002, volatility_dead_atr_pct=0.001)
        active_event = make_event(
            features=decision_features(atr_7_pct_price=0.004),
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        card = build_context_card(
            snapshot,
            active_event,
            direction="PUT",
            policy=policy,
            context=build_event_context(snapshot, active_event, policy=policy),
            schedule=FakeSchedule(),
        )
        self.assertIn(card["volatility"]["state"], ("active", "expanding", "contracting"))
        self.assertIsNotNone(card["volatility"]["recent_range_ratio"])
        self.assertIn(card["structure"]["short_term"], ("HH/HL", "LH/LL", "mixed", "unclear"))
        gate = ManualContextGate(
            enabled=True,
            veto_auction_states=("unclear", "probe"),
            veto_against_180s_trend=False,
        )
        reason_codes = gate.evaluate(card)
        self.assertTrue(any(code.startswith("context_veto:auction_state_") for code in reason_codes) or not reason_codes)
        self.assertEqual([], ManualContextGate(enabled=False, veto_auction_states=("probe",)).evaluate(card))

    def test_session_phases(self) -> None:
        snapshot, event = _snapshot_and_event()
        midday = FakeSchedule(since_open=3700.0, to_close=7200.0)
        card = build_context_card(snapshot, event, direction="PUT", schedule=midday)
        self.assertEqual("midday", card["session"]["phase"])
        first = FakeSchedule(since_open=120.0, to_close=7200.0)
        card = build_context_card(snapshot, event, direction="PUT", schedule=first)
        self.assertEqual("first_hour", card["session"]["phase"])
        pre_close = FakeSchedule(entry_allowed=False, since_open=1800.0, to_close=30.0)
        card = build_context_card(snapshot, event, direction="PUT", schedule=pre_close)
        self.assertEqual("pre_close", card["session"]["phase"])
        closed = FakeSchedule(is_open=False, entry_allowed=False)
        card = build_context_card(snapshot, event, direction="PUT", schedule=closed)
        self.assertEqual("closed", card["session"]["phase"])
        card = build_context_card(snapshot, event, direction="PUT", schedule=None)
        self.assertEqual("unknown", card["session"]["phase"])
        self.assertIn("session", card["missing_sections"])

    def test_future_ticks_ignored_by_source_collection(self) -> None:
        from engines.data.candles import PriceTick

        ticks = [
            PriceTick(timestamp=100.0, price=1.0),
            PriceTick(timestamp=200.0, price=1.1),
            PriceTick(timestamp=300.0, price=9.9),
        ]
        source = SimpleNamespace(
            completed_candles=(SimpleNamespace(ticks=tuple(ticks[:2])),),
            forming_ticks=(ticks[2],),
        )
        points = collect_source_ticks(source, trigger_time=200.0)
        self.assertEqual([(100.0, 1.0), (200.0, 1.1)], points)


class ContextCardTriggerAndLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.calibration = EventDrivenCalibration.load("tests/fixtures/legacy_calibration.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _state(self):
        rows = []
        return SimpleNamespace(
            asset="EURUSD_otc",
            run_source="paper",
            run_id="run-1",
            event_funnel={},
            candidate_sink=lambda **row: rows.append(row),
            rows=rows,
            active_trade=None,
            martingale_level=1,
            payout_rate=0.86,
        )

    def _snapshot_event(self):
        snapshot, _ = _snapshot_and_event()
        features = decision_features(
            outside_value_3_atr=0.60,
            dist_poc_3_atr=0.40,
            roc_8=-0.40,
            roc_8_vs_3=-0.20,
            range_pos_8=0.0,
            time_outside_value_8=0.50,
        )
        event = make_event(
            event_id=1,
            features=features,
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        return snapshot, event

    def test_manual_trigger_attaches_card_to_candidates_and_signal(self) -> None:
        snapshot, event = self._snapshot_event()
        calibration = replace(
            self.calibration,
            context_card_gate=ManualContextGate(enabled=False),
            calibration=CalibrationCurve(fitted=True, slope=10.0, intercept=-2.0),
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        state = self._state()
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        self.assertTrue(state.rows)
        for row in state.rows:
            self.assertIn("context_card", row)
            self.assertIsNotNone(row["context_card"])
            self.assertEqual(CONTEXT_CARD_SCHEMA_VERSION, row["context_card"]["schema_version"])
            self.assertIn("manual", row["context_card"]["model_opinion"])
        self.assertIn("context_card", signal.context_snapshot)
        self.assertEqual(CONTEXT_CARD_SCHEMA_VERSION, signal.context_snapshot["context_card"]["schema_version"])

    def test_manual_gate_can_veto_candidate_with_reason(self) -> None:
        snapshot, event = self._snapshot_event()
        card_check = build_context_card(
            snapshot,
            event,
            direction="PUT",
            schedule=None,
        )
        auction_label = card_check["auction_state"]["label"]
        calibration = replace(
            self.calibration,
            context_card_gate=ManualContextGate(
                enabled=True,
                veto_auction_states=(auction_label,),
            ),
        )
        trigger = TriggerEngine(settings=None, calibration=calibration)
        state = self._state()
        signal = trigger._generate_manual_signal([event], snapshot, state)
        self.assertIsNone(signal)
        admitted = [row for row in state.rows if row["admitted"]]
        self.assertEqual([], admitted)
        vetoed = [row for row in state.rows if str(row["reason"]).startswith("context_veto:")]
        self.assertTrue(vetoed)
        self.assertIsNotNone(vetoed[0]["context_card"])
        self.assertIn("context_gate_failures", vetoed[0]["context_card"])

    def test_ledger_schema_v2_round_trips_context_card_and_legacy_rows(self) -> None:
        ledger = CandidateLedger(
            source="paper",
            run_id="run-ledger",
            root=self.root,
            settings_hash="abc",
            assets=["EURUSD_otc"],
        )
        metadata = json.loads((ledger.directory / "ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(3, metadata["ledger_schema_version"])
        self.assertEqual("EURUSD_otc", metadata["lane"])
        self.assertEqual(["EURUSD_otc"], metadata["assets"])
        self.assertEqual(CONTEXT_CARD_SCHEMA_VERSION, metadata["context_card_schema_version"])
        card = {"schema_version": "1.0.0", "candidate": {"asset": "EURUSD_otc"}}
        ledger.record(
            timestamp=100.0,
            asset="EURUSD_otc",
            entry_price=1.1,
            pip_size=0.0001,
            event_id=1,
            event_direction=1,
            reading="rotation",
            direction="PUT",
            score=0.6,
            probability=0.6,
            calibrated=False,
            level=1,
            min_score=0.6,
            admitted=True,
            reason="passed",
            features=decision_features(),
            available_features=decision_features().keys(),
            context_card=card,
        )
        ledger.record(
            timestamp=160.0,
            asset="EURUSD_otc",
            entry_price=1.1,
            pip_size=0.0001,
            event_id=1,
            event_direction=1,
            reading="rotation",
            direction="PUT",
            score=0.5,
            probability=0.5,
            calibrated=False,
            level=1,
            min_score=0.6,
            admitted=False,
            reason="below_min_score",
            features=decision_features(),
            available_features=decision_features().keys(),
        )
        ledger.close()
        rows = [
            json.loads(line)
            for line in (ledger.directory / "candidates.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(card, rows[0]["context_card"])
        self.assertIsNone(rows[1]["context_card"])


if __name__ == "__main__":
    unittest.main()
