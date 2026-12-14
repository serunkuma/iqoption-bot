"""Demo Blitz execution tests against a fake broker client."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from engines.contracts import RuntimeState
from engines.execution.blitz import BlitzExecutionEngine, PositionUnmanaged
from engines.execution.models import TradeRecord
from iqoption_api import (
    KillSwitch,
    NotDemo,
    PayoutBelowFloor,
    Rejected,
    Timeout,
)
from iqoption_api.models import Balance, Order, Position, Settlement
from tests.paper_helpers import make_signal, write_settings


class FakeBrokerClient:
    def __init__(
        self,
        *,
        payout: int = 86,
        positions: list[Position] | None = None,
        order: Order | None = None,
        settlement: Settlement | None = None,
        buy_error: Exception | None = None,
        settlement_delay: float = 0.0,
        balance_type: int = 4,
    ) -> None:
        self.payout_value = payout
        self._positions = list(positions or [])
        self._order = order
        self._settlement = settlement
        self._buy_error = buy_error
        self._settlement_delay = settlement_delay
        self.balance_value = Balance(
            id=108121381, amount=10.0, currency="USD", type=balance_type
        )
        self.buy_calls: list[dict] = []
        self.closed = False

    async def sync_time(self) -> int:
        return 0

    async def connect(self) -> None:
        return None

    async def balance(self, *, demo: bool = True) -> Balance:
        return self.balance_value

    async def payout(self, active_id: int):
        return self.payout_value

    async def positions(self, **kwargs):
        return list(self._positions)

    async def buy(self, **kwargs):
        self.buy_calls.append(dict(kwargs))
        if self._buy_error is not None:
            raise self._buy_error
        assert self._order is not None
        return self._order

    async def wait_settlement(self, option_id: int, *, timeout: float = 120.0):
        if self._settlement_delay:
            await asyncio.sleep(self._settlement_delay)
        return self._settlement

    async def close(self) -> None:
        self.closed = True


def make_order(*, option_id: int = 501, expiry_in: float = 60.0) -> Order:
    now = time.time()
    return Order(
        option_id=option_id,
        active_id=2148,
        direction="call",
        stake=1.0,
        open_price=100.5,
        expiry=int(now + expiry_in),
        created=int(now),
        expiration_size=60,
        payout_percent=86,
        request_id=900123,
        raw={"id": option_id},
    )


def make_settlement(*, option_id: int = 501, result: str = "win") -> Settlement:
    return Settlement(
        option_id=option_id,
        result=result,
        profit=1.86 if result == "win" else 0.0,
        amount=1.0,
        open_price=100.5,
        expiration_value=101.0 if result == "win" else 99.0,
        raw={},
    )


class BlitzExecutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.events: list[tuple[str, dict]] = []

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self, **execution_overrides):
        return write_settings(
            self.root,
            mode="demo",
            payout=None,
            active_id=2148,
            engine="cycle_driven",
            execution=execution_overrides,
        )

    def _engine(self, client, *, settings=None) -> BlitzExecutionEngine:
        settings = settings or self._settings()
        self.state = RuntimeState(
            asset="BTCUSD_otc",
            is_running=True,
            run_id="demo-test",
            run_source="paper",
        )
        return BlitzExecutionEngine(
            settings,
            client,
            self.state,
            active_id=2148,
            run_id="demo-test",
            event_sink=lambda kind, fields: self.events.append((kind, dict(fields))),
        )

    async def test_happy_path_places_and_settles(self) -> None:
        client = FakeBrokerClient(order=make_order(), settlement=make_settlement())
        engine = self._engine(client)
        await engine.start()
        self.assertEqual(86, engine.payout_percent)
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNotNone(trade)
        assert trade is not None
        self.assertEqual("demo", trade.mode)
        self.assertEqual(501, trade.broker_option_id)
        self.assertEqual(900123, trade.broker_request_id)
        self.assertEqual(100.5, trade.entry_price)
        self.assertEqual(1, len(client.buy_calls))
        self.assertEqual(86, client.buy_calls[0]["payout"])
        self.assertEqual(86, client.buy_calls[0]["min_payout"])
        self.assertEqual(60, client.buy_calls[0]["expiration_size"])

        await engine._settle_task
        settlement = await engine.on_tick(160.0, 101.0)
        self.assertIsNotNone(settlement)
        assert settlement is not None
        self.assertTrue(settlement.settled)
        self.assertEqual("win", settlement.trade.outcome)
        self.assertAlmostEqual(0.86, settlement.trade.profit)
        self.assertEqual("broker", settlement.trade.settlement_source)
        self.assertIsNone(self.state.active_trade)
        self.assertIsNone(await engine.on_tick(161.0, 101.0))
        kinds = [kind for kind, _ in self.events]
        for expected in ("order_intent", "order_confirmed", "settlement"):
            self.assertIn(expected, kinds)

    async def test_start_refuses_low_payout(self) -> None:
        client = FakeBrokerClient(payout=80, order=make_order())
        engine = self._engine(client)
        with self.assertRaises(PayoutBelowFloor):
            await engine.start()
        self.assertEqual([], client.buy_calls)

    async def test_guard_blocks_a_lower_quote(self) -> None:
        client = FakeBrokerClient(order=make_order())
        engine = self._engine(client)
        await engine.start()
        engine._set_payout(80)
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNone(trade)
        self.assertEqual([], client.buy_calls)
        self.assertIn("order_skipped", [kind for kind, _ in self.events])

    async def test_stale_payout_quote_is_refused(self) -> None:
        client = FakeBrokerClient(order=make_order())
        engine = self._engine(client)
        await engine.start()
        engine._payout_seen_at = time.time() - 10_000.0
        client.payout_value = None
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNone(trade)
        self.assertEqual([], client.buy_calls)
        reasons = [
            fields.get("reason")
            for kind, fields in self.events
            if kind == "order_skipped"
        ]
        self.assertIn("payout_stale", reasons)

    async def test_rejected_order_is_journalled(self) -> None:
        client = FakeBrokerClient(order=make_order(), buy_error=Rejected("no"))
        engine = self._engine(client)
        await engine.start()
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNone(trade)
        self.assertIsNone(self.state.active_trade)
        self.assertIn("order_rejected", [kind for kind, _ in self.events])

    async def test_timeout_halts_and_does_not_retry(self) -> None:
        client = FakeBrokerClient(order=make_order(), buy_error=Timeout("lost"))
        engine = self._engine(client)
        await engine.start()
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNone(trade)
        self.assertEqual(1, len(client.buy_calls))
        self.assertTrue(engine.guard.halted)
        self.assertTrue(self.state.trading_halted)

    async def test_kill_switch_blocks(self) -> None:
        settings = self._settings()
        settings.execution.kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
        settings.execution.kill_switch_path.write_text("stop", encoding="utf-8")
        client = FakeBrokerClient(order=make_order())
        engine = self._engine(client, settings=settings)
        await engine.start()
        trade = await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        self.assertIsNone(trade)
        self.assertEqual([], client.buy_calls)
        self.assertTrue(engine.guard.halted)

    async def test_non_demo_balance_is_refused(self) -> None:
        client = FakeBrokerClient(balance_type=1, order=make_order())
        engine = self._engine(client)
        with self.assertRaises(NotDemo):
            await engine.start()

    async def test_adopts_an_open_position(self) -> None:
        position = Position(
            id="position-1",
            active_id=2148,
            direction="call",
            open_price=100.0,
            current_price=100.0,
            pnl=0.0,
            expected_profit=0.86,
            expires_in=30,
            option_id=777,
        )
        client = FakeBrokerClient(
            positions=[position],
            order=make_order(),
            settlement=make_settlement(option_id=777),
        )
        engine = self._engine(client)
        await engine.start()
        trade = engine.active_trade
        self.assertIsNotNone(trade)
        assert trade is not None
        self.assertEqual("adopted", trade.status)
        self.assertEqual(777, trade.broker_option_id)
        self.assertEqual([], client.buy_calls)
        await engine._settle_task
        settlement = await engine.on_tick(120.0, 100.0)
        self.assertIsNotNone(settlement)
        self.assertEqual("settled", settlement.trade.status)
        self.assertIsNone(engine.active_trade)

    async def test_unmanaged_position_refuses_to_trade(self) -> None:
        position = Position(
            id="position-1",
            active_id=2148,
            direction="call",
            open_price=100.0,
            current_price=100.0,
            pnl=0.0,
            expected_profit=0.86,
            expires_in=30,
            option_id=None,
        )
        client = FakeBrokerClient(positions=[position], order=make_order())
        engine = self._engine(client)
        with self.assertRaises(PositionUnmanaged):
            await engine.start()
        self.assertTrue(engine.guard.halted)

    async def test_close_waits_for_settlement(self) -> None:
        client = FakeBrokerClient(
            order=make_order(),
            settlement=make_settlement(),
            settlement_delay=0.05,
        )
        engine = self._engine(client)
        await engine.start()
        await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        settlement = await engine.close(110.0)
        self.assertIsNotNone(settlement)
        assert settlement is not None
        self.assertTrue(settlement.settled)
        self.assertEqual("win", settlement.trade.outcome)

    async def test_close_marks_unresolved_on_timeout(self) -> None:
        client = FakeBrokerClient(
            order=make_order(expiry_in=0.0),
            settlement=make_settlement(),
            settlement_delay=10.0,
        )
        settings = self._settings(shutdown_settle_seconds=0.01)
        engine = self._engine(client, settings=settings)
        await engine.start()
        await engine.on_signal(
            make_signal(signal_expires_at=10_000.0), 100.0, 100.0
        )
        settlement = await engine.close(110.0)
        self.assertIsNotNone(settlement)
        assert settlement is not None
        self.assertFalse(settlement.settled)
        self.assertEqual("unresolved_broker", settlement.trade.status)


if __name__ == "__main__":
    unittest.main()
