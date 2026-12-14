"""Event package trigger tests: serving, veto, dead band (chain-free)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.hour_auction import HourAuctionBuilder
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import WeightedDecisionEngine
from engines.signal.event_driven.trigger import TriggerEngine
from tests.event_helpers import (
    build_context,
    decision_features,
    decision_levels,
    make_candles,
    make_event,
    make_window,
)


class FakePackage:
    version = "pkg-1"
    filter_threshold = 0.50
    payout_rate = 0.86

    def __init__(
        self,
        *,
        filter_score: float = 0.7,
        margin: float = 0.2,
        candidate_policy: str = "full",
    ) -> None:
        self.filter_score = filter_score
        self.margin = margin
        self.candidate_policy = candidate_policy

    def predict_direction(self, features, asset, **kwargs):
        side = int(kwargs.get("side", 1))
        return SimpleNamespace(side=side, up_score=self.filter_score, margin=self.margin)

    def predict_filter(self, features, **kwargs):
        return self.filter_score

    def calibrate_filter(self, raw_score: float) -> float:
        return float(raw_score)

    def location_adjustment(self, features, reading):
        return 0.0


def snapshot_and_event():
    candles = make_candles(30, ticks_per_candle=20)
    window = make_window(
        candles, forming_prices=[1.10010, 1.10012, 1.10015, 1.10016]
    )
    context = build_context(candles)
    quarter = HourAuctionBuilder(min_control_minutes=15, edge_minutes=15).build(
        tuple(candles)[-15:], context.atr_7, window.min_tick_size
    )
    snapshot = MarketSnapshotBuilder().build(
        window, context=context, quarter_auction=quarter
    )
    event = make_event(
        features=decision_features(),
        levels=decision_levels(),
        price=float(window.current_price),
        timestamp=float(window.event_timestamp),
    )
    return snapshot, event


class EventPackageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _trigger(
        self,
        package: FakePackage,
        *,
        scope: str = "paper",
        reentry_chain: str | None = None,
    ):
        manifest = self.root / "manifest.json"
        manifest.write_text(
            '{"asset": "EURUSD_otc", "artifact_path": "unused", '
            f'"promotion_scope": "{scope}"}}',
            encoding="utf-8",
        )
        mapping = {"mode": "trained", "trained_manifest": str(manifest)}
        if reentry_chain is not None:
            mapping["reentry_chain"] = reentry_chain
        calibration = EventDrivenCalibration.from_mapping(mapping)
        trigger = TriggerEngine(settings=None, calibration=calibration)
        trigger._package_engine = package
        trigger._manifest_scope = scope
        trigger.decision_engine = WeightedDecisionEngine(
            settings=calibration.decision,
            caps=calibration.evidence_caps,
            weights={},
            curve=calibration.calibration,
            expiry_seconds=60,
        )
        return trigger

    def _state(self, snapshot):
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

    def test_package_emits_signal_and_ledger_row(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage())
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(60, signal.duration_seconds)
        self.assertAlmostEqual(0.7, signal.context_snapshot["filter_calibrated_probability"])
        self.assertTrue(signal.context_snapshot["trained_package"])
        self.assertTrue(state.rows and state.rows[0]["admitted"] is True)

    def test_filter_veto_is_ledgered(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage(filter_score=0.10))
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("below_threshold", trigger.last_rejection["gate"])
        self.assertTrue(state.rows and state.rows[0]["admitted"] is False)
        self.assertEqual("below_threshold", state.rows[0]["reason"])

    def test_cooldown_suppresses_a_repeated_signal(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage())
        state = self._state(snapshot)
        first = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(first)
        second = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(second)
        self.assertEqual("cooldown", trigger.last_rejection["gate"])

    def test_edge_rotation_policy_skips_non_edge_events(self) -> None:
        snapshot, event = snapshot_and_event()
        event2 = make_event(
            event_id=2,
            features=decision_features(),
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        trigger = self._trigger(FakePackage(candidate_policy="edge_rotation"))
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event2], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual([], state.rows)

    def test_edge_rotation_policy_trades_event_4_rotation_only(self) -> None:
        snapshot, _ = snapshot_and_event()
        event4 = make_event(
            event_id=4,
            features=decision_features(),
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        trigger = self._trigger(FakePackage(candidate_policy="edge_rotation"))
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event4], snapshot, state)
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual("rotation", signal.context_snapshot["reading"])
        self.assertEqual("edge_rotation", signal.context_snapshot["candidate_policy"])
        self.assertEqual(1, len(state.rows))
        self.assertEqual("rotation", state.rows[0]["reading"])

    def test_chain_g_blocks_same_event_after_loss_and_ledgers_sequence(self) -> None:
        snapshot, _ = snapshot_and_event()
        event1 = make_event(
            event_id=1,
            features=decision_features(),
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        event4 = make_event(
            event_id=4,
            features=decision_features(),
            levels=decision_levels(),
            price=float(snapshot.source.current_price),
            timestamp=float(snapshot.source.event_timestamp),
        )
        trigger = self._trigger(
            FakePackage(candidate_policy="edge_rotation"), reentry_chain="chainG"
        )
        state = self._state(snapshot)
        trade = SimpleNamespace(
            outcome="loss",
            direction="CALL",
            signal_context={"event_id": 1, "trigger_level": "vah_3"},
        )
        trigger.on_trade_settled(trade)
        self.assertEqual(1, trigger._reentry_policy.consecutive_losses)
        blocked = trigger._generate_package_signal([event1], snapshot, state)
        self.assertIsNone(blocked)
        self.assertEqual("reentry_chain", trigger.last_rejection["gate"])
        self.assertTrue(state.rows)
        self.assertEqual("reentry_chain_different_event", state.rows[-1]["reason"])
        self.assertEqual("chainG", state.rows[-1]["sequence"]["chain"])
        self.assertEqual(1, state.rows[-1]["sequence"]["consecutive_losses"])
        allowed = trigger._generate_package_signal([event4], snapshot, state)
        self.assertIsNotNone(allowed)
        assert allowed is not None
        self.assertEqual("chainG", allowed.context_snapshot["reentry_chain"])

    def test_shadow_confirmation_waits_for_a_shadow_win(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(
            FakePackage(candidate_policy="edge_rotation"), reentry_chain="chainG"
        )
        state = self._state(snapshot)
        for event_id in (1, 4, 5):
            trigger.on_trade_settled(
                SimpleNamespace(
                    outcome="loss",
                    direction="PUT",
                    signal_context={
                        "event_id": event_id,
                        "trigger_level": "vah_3",
                    },
                )
            )
        self.assertTrue(trigger._reentry_policy.shadow_active)
        shadow = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(shadow)
        self.assertEqual("shadow_probation", trigger.last_rejection["gate"])
        self.assertTrue(state.rows and state.rows[-1]["reason"] == "shadow_probation")
        position = trigger._shadow_position
        self.assertIsNotNone(position)
        assert position is not None
        price = (
            float(position["entry_price"]) * 1.01
            if int(position["side"]) > 0
            else float(position["entry_price"]) * 0.99
        )
        tick = SimpleNamespace(
            timestamp_ms=int(float(position["expiry"]) * 1000),
            current_price=price,
        )
        trigger.update_from_context(tick, state)
        self.assertFalse(trigger._reentry_policy.shadow_active)
        self.assertIsNone(trigger._shadow_position)


if __name__ == "__main__":
    unittest.main()
