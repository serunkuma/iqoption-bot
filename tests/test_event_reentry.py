"""Named re-entry chains: definitions, state machine, simulation and runtime."""

from __future__ import annotations

import unittest

from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.reentry import (
    CHAIN_NAMES,
    CHAIN_NONE,
    ReentryPolicy,
    canonical_chain_name,
    check_candidate,
    get_chain,
    requirements_at,
)
from engines.signal.event_driven.session_eval import simulate_placements


class ChainDefinitionTest(unittest.TestCase):
    def test_chain_names_are_stable_and_aliases_resolve(self) -> None:
        self.assertEqual(
            ("none", "chainA", "chainB", "chainC", "chainD", "chainE", "chainF", "chainG"),
            CHAIN_NAMES,
        )
        self.assertEqual("chainG", canonical_chain_name("CHAING"))
        self.assertEqual("chainA", canonical_chain_name("chain-a"))
        self.assertEqual(CHAIN_NONE, canonical_chain_name(None))
        self.assertEqual(CHAIN_NONE, canonical_chain_name("off"))
        with self.assertRaises(ValueError) as ctx:
            canonical_chain_name("chainZ")
        self.assertIn("chainA", str(ctx.exception))

    def test_chain_g_requirements_are_cumulative(self) -> None:
        self.assertFalse(requirements_at("chainG", 0).different_event)
        one = requirements_at("chainG", 1)
        self.assertTrue(one.different_event)
        self.assertIsNone(one.min_probability)
        self.assertEqual(0, one.shadow_wins)
        two = requirements_at("chainG", 2)
        self.assertTrue(two.different_event)
        self.assertAlmostEqual(0.5610, two.min_probability)
        self.assertEqual(0, two.shadow_wins)
        three = requirements_at("chainG", 3)
        self.assertTrue(three.different_event)
        self.assertAlmostEqual(0.5610, three.min_probability)
        self.assertEqual(1, three.shadow_wins)

    def test_chain_a_to_g_all_exist(self) -> None:
        for name in CHAIN_NAMES:
            self.assertEqual(name, get_chain(name).name)

    def test_check_candidate_reports_failed_condition(self) -> None:
        req = requirements_at("chainG", 1)
        failure = check_candidate(
            req,
            side=-1,
            event_id=1,
            trigger_level="vah_3",
            probability=0.5617,
            raw_score=0.6,
            last_side=-1,
            last_event_id=1,
            last_trigger_level="vah_3",
        )
        self.assertEqual("different_event", failure)
        ok = check_candidate(
            req,
            side=-1,
            event_id=4,
            trigger_level="high_3",
            probability=0.5617,
            raw_score=0.6,
            last_side=-1,
            last_event_id=1,
            last_trigger_level="vah_3",
        )
        self.assertIsNone(ok)
        top_req = requirements_at("chainG", 2)
        self.assertEqual(
            "min_probability",
            check_candidate(
                top_req,
                side=-1,
                event_id=4,
                trigger_level="high_3",
                probability=0.5605,
                raw_score=0.6,
                last_side=-1,
                last_event_id=1,
                last_trigger_level="vah_3",
            ),
        )


class ReentryPolicyStateTest(unittest.TestCase):
    def test_losses_enter_shadow_and_a_shadow_win_confirms(self) -> None:
        policy = ReentryPolicy("chainG")
        policy.record_placed("loss", side=-1, event_id=1, trigger_level="vah_3")
        self.assertEqual(1, policy.consecutive_losses)
        self.assertFalse(policy.shadow_active)
        self.assertEqual(
            "different_event",
            policy.check_candidate(
                side=-1,
                event_id=1,
                trigger_level="vah_3",
                probability=0.5617,
                raw_score=0.6,
            ),
        )
        policy.record_placed("loss", side=-1, event_id=4, trigger_level="high_3")
        policy.record_placed("loss", side=-1, event_id=1, trigger_level="vah_3")
        self.assertEqual(3, policy.consecutive_losses)
        self.assertTrue(policy.shadow_active)
        self.assertEqual(1, policy.shadow_required)
        self.assertFalse(policy.record_shadow(False))
        self.assertTrue(policy.shadow_active)
        self.assertTrue(policy.record_shadow(True))
        self.assertFalse(policy.shadow_active)
        self.assertEqual(0, policy.shadow_wins)
        # Requirements stay active after contrary confirmation; the streak ends
        # only on a placed win.
        self.assertEqual(
            "different_event",
            policy.check_candidate(
                side=-1,
                event_id=1,
                trigger_level="vah_3",
                probability=0.5617,
                raw_score=0.6,
            ),
        )
        policy.record_placed("win", side=-1, event_id=4, trigger_level="high_3")
        self.assertEqual(0, policy.consecutive_losses)

    def test_chain_a_opposite_side_and_shadow_requirement(self) -> None:
        policy = ReentryPolicy("chainA")
        policy.record_placed("loss", side=1, event_id=1, trigger_level="vah_3")
        self.assertEqual(
            "opposite_side",
            policy.check_candidate(
                side=1,
                event_id=4,
                trigger_level="high_3",
                probability=0.5617,
                raw_score=0.6,
            ),
        )
        self.assertIsNone(
            policy.check_candidate(
                side=-1,
                event_id=4,
                trigger_level="high_3",
                probability=0.5617,
                raw_score=0.6,
            )
        )

    def test_draw_resets_loss_streak(self) -> None:
        policy = ReentryPolicy("chainG")
        policy.record_placed("loss", side=1, event_id=1, trigger_level="vah_3")
        policy.record_placed("loss", side=1, event_id=4, trigger_level="high_3")
        self.assertEqual(2, policy.consecutive_losses)
        policy.record_placed("draw", side=1, event_id=5, trigger_level="high_7")
        self.assertEqual(0, policy.consecutive_losses)


class CalibrationChainTest(unittest.TestCase):
    def test_reentry_chain_is_a_calibration_key(self) -> None:
        calibration = EventDrivenCalibration.from_mapping(
            {
                "mode": "trained",
                "trained_manifest": "unused.json",
                "reentry_chain": "chainG",
            }
        )
        self.assertEqual("chainG", calibration.reentry_chain)
        self.assertEqual("chainG", calibration.to_mapping()["reentry_chain"])
        default = EventDrivenCalibration.from_mapping(
            {"mode": "trained", "trained_manifest": "unused.json"}
        )
        self.assertEqual(CHAIN_NONE, default.reentry_chain)
        with self.assertRaises(ValueError):
            EventDrivenCalibration.from_mapping(
                {
                    "mode": "trained",
                    "trained_manifest": "unused.json",
                    "reentry_chain": "chainZ",
                }
            )


def _row(ts, event_id, side, win, probability=0.5617, trigger="t"):
    return {
        "timestamp": float(ts),
        "day": "2026-12-11",
        "hour_bucket": "asia",
        "event_id": event_id,
        "trigger_level": trigger,
        "reading": "rotation",
        "side": side,
        "win": win,
        "passed": True,
        "probability": probability,
        "raw_score": 0.6,
    }


class SimulateChainTest(unittest.TestCase):
    def test_chain_g_shadow_and_reentry_placement(self) -> None:
        rows = [
            _row(0, 1, -1, False),              # placed, loss 1 -> next event must differ
            _row(100, 1, -1, True),             # skipped_reentry (same event)
            _row(200, 4, -1, False),            # placed, loss 2 -> need top bucket
            _row(300, 1, -1, True, 0.5605),     # skipped_reentry (probability)
            _row(400, 1, -1, False),            # placed, loss 3 -> shadow confirmation
            _row(500, 4, -1, False),            # shadow, loses
            _row(600, 4, -1, True),             # shadow, wins -> confirmed
            _row(700, 1, -1, True),             # skipped_reentry (same event as last placed 1)
            _row(800, 4, -1, True),             # placed, wins -> streak resets
        ]
        result = simulate_placements(
            rows, payout=0.86, cooldown_seconds=0.0, reentry_chain="chainG"
        )
        placements = [row["placement"] for row in rows]
        self.assertEqual(
            [
                "placed",
                "skipped_reentry",
                "placed",
                "skipped_reentry",
                "placed",
                "shadow",
                "shadow",
                "skipped_reentry",
                "placed",
            ],
            placements,
        )
        self.assertEqual(4, result["placed"])
        self.assertEqual(3, result["skipped_reentry"])
        self.assertEqual(2, result["shadow_trades"])
        self.assertEqual("chainG", result["reentry_chain"])
        self.assertEqual(
            [False, False, False, True],
            [r["win"] for r in rows if r["placement"] == "placed"],
        )

    def test_chain_none_matches_legacy(self) -> None:
        rows = [
            _row(0, 1, -1, False),
            _row(100, 1, -1, True),
            _row(200, 4, -1, True),
        ]
        result = simulate_placements(
            rows, payout=0.86, cooldown_seconds=0.0, reentry_chain=None
        )
        self.assertEqual("none", result["reentry_chain"])
        self.assertEqual(3, result["placed"])
        self.assertEqual(0, result["skipped_reentry"])
        self.assertEqual(0, result["shadow_trades"])


if __name__ == "__main__":
    unittest.main()
