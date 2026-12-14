"""Paper execution and settlement tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engines.execution.paper import PaperExecutionEngine
from engines.contracts import RuntimeState
from tests.paper_helpers import make_signal, write_settings


class FakeJournal:
    def __init__(self) -> None:
        self.rows = []

    def write(self, row) -> None:
        self.rows.append(dict(row))


class PaperExecutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(self.root)
        self.state = RuntimeState(
            asset="BTCUSD_otc",
            is_running=True,
            run_id="test-run",
            run_source="paper",
        )
        self.journal = FakeJournal()
        self.engine = PaperExecutionEngine(
            self.settings,
            self.state,
            run_id="test-run",
            trade_journal=self.journal,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_call_win_and_one_open_trade(self) -> None:
        signal = make_signal(signal_expires_at=100.0)
        trade = await self.engine.on_signal(signal, 50.0, 100.0)
        self.assertIsNotNone(trade)
        self.assertEqual("paper", trade.mode)
        self.assertIsNotNone(self.state.active_trade)
        self.assertIsNone(await self.engine.on_signal(signal, 51.0, 100.0))

        settlement = await self.engine.on_tick(110.0, 101.0)
        self.assertIsNotNone(settlement)
        self.assertTrue(settlement.settled)
        self.assertEqual("win", settlement.trade.outcome)
        self.assertAlmostEqual(0.87, settlement.trade.profit)
        self.assertEqual("settled", settlement.trade.status)
        self.assertEqual("paper_tick", settlement.trade.settlement_source)
        self.assertIsNone(self.state.active_trade)
        self.assertEqual(2, len(self.journal.rows))

    async def test_put_loss(self) -> None:
        signal = make_signal(direction="PUT", signal_expires_at=100.0)
        await self.engine.on_signal(signal, 50.0, 100.0)
        settlement = await self.engine.on_tick(110.0, 101.0)
        self.assertEqual("loss", settlement.trade.outcome)
        self.assertAlmostEqual(-1.0, settlement.trade.profit)

    async def test_draw(self) -> None:
        signal = make_signal(signal_expires_at=100.0)
        await self.engine.on_signal(signal, 50.0, 100.0)
        settlement = await self.engine.on_tick(110.0, 100.0)
        self.assertEqual("draw", settlement.trade.outcome)
        self.assertEqual(0.0, settlement.trade.profit)

    async def test_late_estimate(self) -> None:
        signal = make_signal(signal_expires_at=100.0)
        await self.engine.on_signal(signal, 50.0, 100.0)
        settlement = await self.engine.on_tick(116.0, 101.0)
        self.assertEqual("late_estimate", settlement.trade.status)
        self.assertEqual("paper_tick_late", settlement.trade.settlement_source)
        self.assertAlmostEqual(6.0, settlement.trade.late_seconds)

    async def test_unresolved_on_close(self) -> None:
        signal = make_signal(signal_expires_at=100.0)
        await self.engine.on_signal(signal, 50.0, 100.0)
        settlement = await self.engine.close(200.0)
        self.assertFalse(settlement.settled)
        self.assertEqual("unresolved", settlement.trade.status)
        self.assertIsNone(self.state.active_trade)

    async def test_expired_signal_is_ignored(self) -> None:
        signal = make_signal(signal_expires_at=49.0)
        self.assertIsNone(await self.engine.on_signal(signal, 50.0, 100.0))


if __name__ == "__main__":
    unittest.main()
