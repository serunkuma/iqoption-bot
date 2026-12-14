"""End-to-end: ticks -> signal -> demo order -> broker settlement."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engines.contracts import TickData
from engines.execution.blitz import BlitzExecutionEngine
from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.trigger import TriggerEngine
from engines.signal.runtime import SignalRuntime
from tests.paper_helpers import write_settings
from tests.test_execution_blitz import (
    FakeBrokerClient,
    make_order,
    make_settlement,
)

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


class FullFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
        )
        self.calibration = CycleDrivenCalibration.from_mapping(
            {"mode": "rule", "trigger_mode": "bar", "payout_floor": 0.86}
        )
        self.runtime = SignalRuntime(
            self.settings,
            self.calibration,
            TriggerEngine(settings=self.settings, calibration=self.calibration),
            run_id="flow-test",
        )
        self.client = FakeBrokerClient(
            order=make_order(), settlement=make_settlement()
        )
        self.events: list[str] = []
        self.engine = BlitzExecutionEngine(
            self.settings,
            self.client,
            self.runtime.state,
            active_id=2148,
            run_id="flow-test",
            event_sink=lambda kind, fields: self.events.append(kind),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_tick_to_signal_to_order_to_settlement(self) -> None:
        await self.engine.start()
        signal = None
        trade = None
        sequence = 0
        for second in range(0, 10 * 60):
            sequence += 1
            price = 100.0 + second * 0.001
            tick = _tick(BASE_TIME + second, price, sequence)
            await self.engine.on_tick(BASE_TIME + second, price)
            candidate = self.runtime.on_tick(tick)
            if candidate is None:
                continue
            signal = candidate
            trade = await self.engine.on_signal(
                candidate, BASE_TIME + second, price
            )
            if trade is not None:
                break
        self.assertIsNotNone(signal, "the cycle engine produced no signal")
        self.assertIsNotNone(trade, "the signal produced no demo order")
        assert trade is not None
        self.assertEqual("demo", trade.mode)
        self.assertEqual(1, len(self.client.buy_calls))

        await self.engine._settle_task
        settlement = await self.engine.on_tick(BASE_TIME + 700.0, 101.0)
        self.assertIsNotNone(settlement)
        assert settlement is not None
        self.assertTrue(settlement.settled)
        self.assertEqual("win", settlement.trade.outcome)
        self.assertAlmostEqual(0.86, settlement.trade.profit)
        self.assertIsNone(self.engine.active_trade)
        self.assertIsNone(self.runtime.state.active_trade)
        self.assertAlmostEqual(0.86, self.engine.guard.net_pnl)
        for expected in ("order_intent", "order_confirmed", "settlement"):
            self.assertIn(expected, self.events)


if __name__ == "__main__":
    unittest.main()
