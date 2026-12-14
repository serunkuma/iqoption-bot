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
    dead_band = 0.05
    filter_threshold = 0.50

    def __init__(self, *, filter_score: float = 0.9, margin: float = 0.2) -> None:
        self.filter_score = filter_score
        self.margin = margin

    def predict_direction(self, features, asset, **kwargs):
        return SimpleNamespace(side=1, up_score=0.7, margin=self.margin)

    def predict_filter(self, features, **kwargs):
        return self.filter_score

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

    def _trigger(self, package: FakePackage, *, scope: str = "paper"):
        manifest = self.root / "manifest.json"
        manifest.write_text(
            '{"asset": "EURUSD_otc", "artifact_path": "unused", '
            f'"promotion_scope": "{scope}"}}',
            encoding="utf-8",
        )
        calibration = EventDrivenCalibration.from_mapping(
            {"mode": "trained", "trained_manifest": str(manifest)}
        )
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
        )

    def test_package_emits_signal_and_ledger_row(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage())
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertEqual(60, signal.duration_seconds)
        self.assertAlmostEqual(0.9, signal.context_snapshot["filter_score"])
        self.assertTrue(signal.context_snapshot["trained_package"])
        self.assertTrue(state.rows and state.rows[0]["admitted"] is True)

    def test_filter_veto_is_ledgered(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage(filter_score=0.10))
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertEqual("filter_veto", trigger.last_rejection["gate"])
        self.assertTrue(state.rows and state.rows[0]["admitted"] is False)
        self.assertEqual("filter_veto", state.rows[0]["reason"])

    def test_dead_band_abstains(self) -> None:
        snapshot, event = snapshot_and_event()
        trigger = self._trigger(FakePackage(margin=0.0))
        state = self._state(snapshot)
        signal = trigger._generate_package_signal([event], snapshot, state)
        self.assertIsNone(signal)
        self.assertTrue(state.rows)
        self.assertEqual(
            "below_directional_dead_band", state.rows[0]["reason"]
        )


if __name__ == "__main__":
    unittest.main()
