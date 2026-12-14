"""Event signal runtime wiring tests."""

from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path

from engines.signal.runtime import SignalRuntime
from engines.contracts import TickData
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.trigger import TriggerEngine
from tests.paper_helpers import make_signal, write_settings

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


class EventRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(
            self.root, signal={"engine": "event_driven"}
        )
        calibration = EventDrivenCalibration.load()
        chain = dataclasses.replace(
            calibration.chain,
            seed_directory=str(self.root / "event_memory"),
        )
        self.calibration = dataclasses.replace(calibration, chain=chain)
        self.runtime = SignalRuntime(
            self.settings,
            self.calibration,
            TriggerEngine(settings=self.settings, calibration=self.calibration),
            run_id="test-run",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_warmup_and_stale_tick(self) -> None:
        sequence = 0
        for second in range(0, 9 * 60):
            sequence += 1
            price = 100.0 + second * 0.001
            self.runtime.on_tick(
                _tick(BASE_TIME + second, price, sequence)
            )
        readiness = self.runtime.readiness
        self.assertIsNotNone(readiness)
        self.assertTrue(readiness["snapshot_ready"])
        self.assertTrue(readiness["tick_profiles_ready"])
        self.assertTrue(readiness["market_ready"])
        self.assertGreaterEqual(len(self.runtime.state.candle_buffer), 2)

        self.runtime.on_tick(_tick(BASE_TIME + 60.0, 100.5, sequence + 1))
        self.assertGreaterEqual(self.runtime.stale_tick_count, 1)

    def test_expired_signal_is_not_returned(self) -> None:
        self.runtime.state.candle_buffer = [
            self.runtime.state.candle_buffer[0] if self.runtime.state.candle_buffer else None
        ] * 2
        tick_time = BASE_TIME + 30.0
        expired = make_signal(signal_expires_at=tick_time - 1.0)
        self.runtime.trigger.generate_signal = lambda **kwargs: expired
        self.assertIsNone(self.runtime.on_tick(_tick(tick_time, 100.0, 1)))


if __name__ == "__main__":
    unittest.main()
