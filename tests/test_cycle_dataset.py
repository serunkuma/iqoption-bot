"""Bars-only cycle dataset tests."""

from __future__ import annotations

import unittest

from engines.data.candles import CandleSnapshot
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.dataset import CycleSample
from engines.signal.cycle_driven.dataset_bar import build_bar_samples


def make_candles(count: int, *, rising: bool = True) -> list[CandleSnapshot]:
    candles = []
    price = 100.0
    for index in range(count):
        open_ = price
        close = open_ + 1.0 if rising else open_ - 1.0
        candles.append(
            CandleSnapshot(
                start_timestamp=float(index * 60),
                open=open_,
                high=max(open_, close) + 0.2,
                low=min(open_, close) - 0.2,
                close=close,
                tick_count=0,
                ticks=(),
                source="broker_seed",
            )
        )
        price = close
    return candles


class BarDatasetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.calibration = CycleDrivenCalibration.from_mapping(
            {"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}
        )

    def test_builds_samples_without_ticks(self) -> None:
        dataset = build_bar_samples(
            make_candles(14),
            session="test",
            calibration=self.calibration,
            tick_size=0.01,
            payout=0.86,
        )
        self.assertGreater(dataset.candidates, 0)
        self.assertGreater(len(dataset.samples), 0)
        self.assertLessEqual(len(dataset.samples), dataset.candidates)
        for sample in dataset.samples:
            self.assertEqual(sample.trigger_kind, "bar")
            self.assertIn(sample.direction, (-1, 1))
            self.assertGreater(sample.entry_price, 0)
            self.assertGreaterEqual(sample.timestamp, 0)

    def test_non_overlapping_entries(self) -> None:
        dataset = build_bar_samples(
            make_candles(20),
            session="test",
            calibration=self.calibration,
            tick_size=0.01,
            payout=0.86,
        )
        times = [sample.entry_time for sample in dataset.samples]
        self.assertEqual(times, sorted(times))
        for previous, current in zip(times, times[1:]):
            self.assertGreaterEqual(current - previous, 60.0)

    def test_flat_outcome_is_not_a_win(self) -> None:
        base = dict(
            session="test",
            timestamp=0.0,
            decision_time=0.0,
            entry_time=0.0,
            entry_price=100.0,
            streak_length=3,
            streak_direction=1,
            cycle_position=0.5,
            cycle_shape="range",
            trigger_kind="bar",
            trigger_state="accept",
            direction=1,
            features={},
            ret=0.0,
            up=False,
        )
        self.assertFalse(CycleSample(**base).win)
        self.assertFalse(CycleSample(**{**base, "direction": -1}).win)


if __name__ == "__main__":
    unittest.main()
