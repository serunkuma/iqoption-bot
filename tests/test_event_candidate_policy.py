"""v3 candidate-universe policy: edge events 1/4/5, rotation only."""

from __future__ import annotations

import unittest

from engines.signal.event_driven.package_training import _build_candidates
from engines.signal.event_driven.trade_classification import (
    CANDIDATE_POLICY_EDGE_ROTATION,
    CANDIDATE_POLICY_FULL,
    candidate_readings,
)


def _row(event_id: int) -> dict:
    return {
        "timestamp": float(event_id),
        "asset": "US2000_N",
        "event_price": 102.0,
        "event_id": event_id,
        "event_direction": 1,
        "trigger_level": "vah_3",
        "levels": {"poc_3": 100.0},
    }


class CandidatePolicyTest(unittest.TestCase):
    def test_full_policy_keeps_the_legacy_readings(self) -> None:
        self.assertEqual(("rotation", "continuation"), candidate_readings(1, CANDIDATE_POLICY_FULL))
        self.assertEqual(("rotation",), candidate_readings(2, CANDIDATE_POLICY_FULL))
        self.assertEqual(("rotation", "continuation"), candidate_readings(3, CANDIDATE_POLICY_FULL))

    def test_edge_rotation_policy_keeps_only_events_1_4_5_rotation(self) -> None:
        for event_id in (1, 4, 5):
            self.assertEqual(
                ("rotation",),
                candidate_readings(event_id, CANDIDATE_POLICY_EDGE_ROTATION),
            )
        for event_id in (2, 3):
            self.assertEqual(
                (),
                candidate_readings(event_id, CANDIDATE_POLICY_EDGE_ROTATION),
            )

    def test_unknown_event_or_policy_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            candidate_readings(9, CANDIDATE_POLICY_EDGE_ROTATION)
        with self.assertRaises(ValueError):
            candidate_readings(1, "not-a-policy")

    def test_build_candidates_filters_the_edge_rotation_universe(self) -> None:
        rows = [_row(event_id) for event_id in (1, 2, 3, 4, 5)]
        deltas = [1.0] * len(rows)
        full = _build_candidates(rows, deltas, "push", candidate_policy=CANDIDATE_POLICY_FULL)
        edge = _build_candidates(
            rows,
            deltas,
            "push",
            candidate_policy=CANDIDATE_POLICY_EDGE_ROTATION,
        )
        self.assertEqual(9, len(full))
        self.assertEqual(3, len(edge))
        self.assertEqual([0, 3, 4], [c.event_index for c in edge])
        self.assertEqual(["rotation"] * 3, [c.reading for c in edge])
        # price 102 > POC 100: rotation is always PUT (-1).
        self.assertEqual([-1, -1, -1], [c.side for c in edge])
        self.assertTrue(all(c.is_tie is False for c in edge))
        self.assertTrue(all(c.win is False for c in edge))

    def test_build_candidates_rejects_unknown_policy(self) -> None:
        with self.assertRaises(ValueError):
            _build_candidates([_row(1)], [1.0], "push", candidate_policy="bad")


if __name__ == "__main__":
    unittest.main()
