"""End-to-end cycle lane through the shared signal runtime."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engines.contracts import TickData
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.trigger import TriggerEngine
from engines.signal.runtime import SignalRuntime
from tests.paper_helpers import write_settings

BASE_TIME = 1_700_000_000.0 - (1_700_000_000.0 % 60.0)


def _tick(seconds: float, price: float, sequence: int) -> TickData:
    return TickData(
        current_price=price,
        previous_price=price,
        timestamp_ms=int(seconds * 1000),
        asset="BTCUSD_otc",
        bid=price,
        ask=price,
        sequence=sequence,
    )


class CycleRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(
            self.root,
            payout=0.85,
            signal={"engine": "cycle_driven"},
        )
        self.calibration = CycleDrivenCalibration.from_mapping(
            {
                "mode": "rule",
                "trigger_mode": "bar",
                "payout_floor": 0.85,
            }
        )
        self.runtime = SignalRuntime(
            self.settings,
            self.calibration,
            TriggerEngine(settings=self.settings, calibration=self.calibration),
            run_id="cycle-test",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_warmup_then_one_bar_entry(self) -> None:
        sequence = 0
        signal = None
        signal_time = None
        for second in range(0, 10 * 60):
            sequence += 1
            price = 100.0 + second * 0.001
            candidate = self.runtime.on_tick(_tick(BASE_TIME + second, price, sequence))
            if candidate is not None and signal is None:
                signal = candidate
                signal_time = BASE_TIME + second
        readiness = self.runtime.readiness
        self.assertIsNotNone(readiness)
        self.assertTrue(readiness["snapshot_ready"])
        self.assertIsNotNone(signal)
        assert signal is not None
        self.assertIn(signal.direction, ("CALL", "PUT"))
        self.assertEqual(signal.duration_seconds, 60)
        self.assertEqual(int(signal_time), int(signal.timestamp))
        # The bar trigger evaluates once per forming candle.
        self.assertIsNotNone(self.runtime.trigger.last_rejection)
        self.assertEqual(
            self.runtime.trigger.last_rejection["gate"], "bar_evaluated"
        )

    def test_payout_below_floor_abstains(self) -> None:
        self.runtime.set_payout(0.5)
        sequence = 0
        signals = []
        for second in range(0, 10 * 60):
            sequence += 1
            price = 100.0 + second * 0.001
            candidate = self.runtime.on_tick(_tick(BASE_TIME + second, price, sequence))
            if candidate is not None:
                signals.append(candidate)
        self.assertEqual(signals, [])


if __name__ == "__main__":
    unittest.main()
