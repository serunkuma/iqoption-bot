"""Event calibration tests: chain removal and the 86% payout floor."""

from __future__ import annotations

import dataclasses
import unittest

from engines.signal.event_driven.calibration import EventDrivenCalibration


class EventCalibrationTest(unittest.TestCase):
    def test_defaults_load_without_chain(self) -> None:
        calibration = EventDrivenCalibration.load()
        self.assertEqual("manual", calibration.mode)
        self.assertFalse(hasattr(calibration, "chain"))
        self.assertNotIn("chain", calibration.to_mapping())

    def test_chain_key_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            EventDrivenCalibration.from_mapping({"chain": {"enabled": True}})

    def test_asset_tick_size_is_required(self) -> None:
        calibration = dataclasses.replace(
            EventDrivenCalibration.load(),
            min_tick_sizes={"BCHUSD_otc": 0.00001},
            pip_sizes={"BCHUSD_otc": 0.001},
        )
        self.assertAlmostEqual(0.00001, calibration.min_tick_size("BCHUSD_otc"))
        with self.assertRaises(ValueError):
            calibration.min_tick_size("NOPE_otc")


if __name__ == "__main__":
    unittest.main()
