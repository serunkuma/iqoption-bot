"""Tests for the causal 180s pre-trigger tick walk helper."""

from __future__ import annotations

import unittest

from engines.signal.event_driven.tick_walk import summarize_tick_walk


class TickWalkTest(unittest.TestCase):
    def test_metrics_and_side_orientation(self) -> None:
        # 180 seconds, steadily falling from 100 to 98 then bouncing to 98.4.
        ticks = []
        for index in range(0, 181, 2):
            seconds = 1000.0 + index
            price = 100.0 - (index / 180.0) * 2.0
            if index == 140:
                price = 98.0
            if index > 140:
                price = 98.0 + 0.4 * ((index - 140) / 40.0)
            ticks.append({"timestamp": seconds, "price": price})
        trigger = 1000.0 + 180.0
        put = summarize_tick_walk(ticks, trigger_time=trigger, side=-1, atr3=0.5, atr7=1.0)
        self.assertTrue(put["available"])
        self.assertEqual(180, put["window_seconds"])
        self.assertGreater(put["tick_count"], 50)
        self.assertAlmostEqual(100.0, put["start_price"], places=6)
        self.assertAlmostEqual(98.4, put["end_price"], places=6)
        self.assertLess(put["net_move_points"], 0)
        self.assertLess(put["net_move_atr3"], 0)
        self.assertTrue(put["aligned_with_side"])
        self.assertFalse(put["against_side"])
        self.assertIsNotNone(put["max_favorable_excursion_points"])
        self.assertIsNotNone(put["max_adverse_excursion_points"])
        self.assertGreaterEqual(put["max_favorable_excursion_points"], 0)
        self.assertLessEqual(put["max_adverse_excursion_points"], 0)
        self.assertIsNotNone(put["final_30s_impulse_points"])
        self.assertIsNotNone(put["trend_persistence"])
        self.assertIsNotNone(put["tick_density_per_second"])

        call = summarize_tick_walk(ticks, trigger_time=trigger, side=1, atr3=0.5)
        self.assertFalse(call["aligned_with_side"])
        self.assertTrue(call["against_side"])

    def test_future_ticks_do_not_change_the_walk(self) -> None:
        base = [
            {"timestamp": 1000.0 + index, "price": 100.0 + index * 0.01}
            for index in range(0, 181)
        ]
        trigger = 1180.0
        before = summarize_tick_walk(base, trigger_time=trigger, side=1, atr3=0.1)
        with_future = base + [
            {"timestamp": 1181.0, "price": 500.0},
            {"timestamp": 1300.0, "price": 1.0},
        ]
        after = summarize_tick_walk(with_future, trigger_time=trigger, side=1, atr3=0.1)
        self.assertEqual(before, after)

    def test_missing_or_empty_window_is_unavailable(self) -> None:
        result = summarize_tick_walk([], trigger_time=1000.0, side=1)
        self.assertFalse(result["available"])
        self.assertEqual(180, result["window_seconds"])
        self.assertIn("ticks_in_window", result["missing"])
        stale = summarize_tick_walk(
            [{"timestamp": 700.0, "price": 100.0}], trigger_time=1000.0
        )
        self.assertFalse(stale["available"])

    def test_tick_objects_from_data_layer(self) -> None:
        from engines.data.candles import PriceTick

        ticks = [
            PriceTick(timestamp=900.0 + index, price=50.0 + index * 0.1)
            for index in range(0, 181)
        ]
        result = summarize_tick_walk(ticks, trigger_time=1080.0, side=1, atr3=0.5)
        self.assertTrue(result["available"])
        self.assertGreater(result["net_move_points"], 0)


if __name__ == "__main__":
    unittest.main()
