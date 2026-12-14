"""Event decision engine tests (ported from the donor suite, chain-free)."""

from __future__ import annotations

import unittest

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.decision import (
    DecisionSettings,
    EvidenceCaps,
    WeightedDecisionEngine,
)
from tests.event_helpers import decision_features, make_event


def engine(**settings) -> WeightedDecisionEngine:
    calibration = EventDrivenCalibration.load()
    defaults = {
        "leader_z": calibration.decision.leader_z,
        "min_score_by_level": dict(calibration.decision.min_score_by_level),
        "min_edge_hold": calibration.decision.min_edge_hold,
        "min_edge_visits": calibration.decision.min_edge_visits,
    }
    overrides = dict(settings)
    if "min_score" in overrides:
        floor = overrides.pop("min_score")
        overrides["min_score_by_level"] = {1: floor, 2: floor, 3: floor}
    defaults.update(overrides)
    return WeightedDecisionEngine(
        settings=DecisionSettings(**defaults),
        caps=calibration.evidence_caps,
        weights=calibration.weights,
        curve=calibration.calibration,
        expiry_seconds=calibration.expiry_seconds,
    )


def passing_features(**overrides):
    values = dict(
        outside_value_3_atr=0.60,
        dist_poc_3_atr=0.40,
        roc_8=-0.40,
        roc_8_vs_3=-0.20,
        range_pos_8=0.0,
        edge_hold_above_1h=1.0,
        edge_visits_above_1h=10.0,
        control_z_1h=0.50,
        spell_minutes=2.0,
        time_outside_value_8=0.50,
    )
    values.update(overrides)
    return decision_features(**values)


class EventDecisionTest(unittest.TestCase):
    def test_level_floor_rejects_weaker_candidates(self) -> None:
        floors = {1: 0.60, 2: 0.67, 3: 0.74}
        event = make_event(features=passing_features())
        level_one, _ = engine(min_score_by_level=floors).select([event], level=1)
        level_three, diagnostics = engine(min_score_by_level=floors).select(
            [event], level=3
        )
        self.assertIsNotNone(level_one)
        self.assertIsNone(level_three)
        self.assertIn(
            "below_min_score", {item.get("reason") for item in diagnostics}
        )

    def test_rotation_candidate_returns_put(self) -> None:
        decision, diagnostics = engine().select(
            [make_event(features=passing_features())]
        )
        self.assertIsNotNone(decision, diagnostics)
        assert decision is not None
        self.assertEqual("rotation", decision.reading)
        self.assertEqual(-1, decision.direction)
        self.assertEqual("PUT", decision.direction_label)
        self.assertEqual("mean_reversion", decision.trade_type)
        self.assertFalse(decision.calibrated)

    def test_decision_has_no_chain_fields(self) -> None:
        decision, _ = engine().select([make_event(features=passing_features())])
        assert decision is not None
        payload = decision.to_dict()
        self.assertNotIn("chain_prior", payload)
        self.assertFalse(hasattr(decision, "chain_prior"))

    def test_level_floor_falls_back_to_lower_rung(self) -> None:
        settings = DecisionSettings(min_score_by_level={1: 0.55, 3: 0.75})
        self.assertEqual(0.55, settings.min_score_for(1))
        self.assertEqual(0.55, settings.min_score_for(2))
        self.assertEqual(0.75, settings.min_score_for(3))


if __name__ == "__main__":
    unittest.main()
