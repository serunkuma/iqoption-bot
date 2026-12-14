"""Runner wiring: raw ticks become 5s observations before the engine."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from engines.contracts import Signal, TickData
from runner import _consume


class FakeFeed:
    def __init__(self, ticks: list[TickData]) -> None:
        self._ticks = list(ticks)

    async def next_tick(self):
        if not self._ticks:
            raise RuntimeError("feed drained")
        return self._ticks.pop(0)


class FakeRuntime:
    def __init__(self) -> None:
        self.seen: list[TickData] = []
        self.state = SimpleNamespace(trading_halted=False, halt_reason=None)

    def on_tick(self, tick: TickData):
        self.seen.append(tick)
        return None


class FakeExecution:
    def __init__(self) -> None:
        self.ticks: list[float] = []

    async def on_tick(self, tick_time: float, price: float):
        self.ticks.append(tick_time)
        return None

    async def on_signal(self, signal: Signal, tick_time: float, price: float):
        return None


class FakeJournal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def write(self, row: dict) -> None:
        self.rows.append(dict(row))


class FakeStatus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def event(self, kind: str, **fields) -> None:
        self.events.append((kind, dict(fields)))


def raw_tick(seconds: float, price: float, sequence: int) -> TickData:
    return TickData(
        current_price=price,
        previous_price=price,
        timestamp_ms=int(seconds * 1000),
        asset="US2000_N",
        bid=price,
        ask=price,
        sequence=sequence,
    )


class BarGridWiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_raw_ticks_are_aggregated_before_the_engine(self) -> None:
        # Two complete 5s bars; the last tick opens a third, forming bar.
        feed = FakeFeed(
            [
                raw_tick(100.0, 10.0, 1),
                raw_tick(101.0, 11.0, 2),
                raw_tick(103.0, 9.0, 3),
                raw_tick(104.5, 10.5, 4),
                raw_tick(105.0, 12.0, 5),
                raw_tick(106.0, 13.0, 6),
                raw_tick(107.0, 12.5, 7),
                raw_tick(109.0, 12.8, 8),
                raw_tick(110.0, 14.0, 9),
            ]
        )
        runtime = FakeRuntime()
        execution = FakeExecution()
        journals = SimpleNamespace(ticks=FakeJournal(), signals=FakeJournal())
        status = FakeStatus()
        counters: dict[str, int] = __import__("collections").Counter()

        with self.assertRaises(RuntimeError):
            await _consume(
                None,
                runtime,
                execution,
                feed,
                journals,
                status,
                counters,
                bar_size=5,
            )

        self.assertEqual(9, counters["ticks"])
        self.assertEqual(2, counters["bars"])
        self.assertEqual(2, counters["grid_ticks"])
        self.assertEqual(
            [10.5, 12.8],
            [tick.current_price for tick in runtime.seen],
        )
        self.assertEqual(
            [105000, 110000],
            [tick.timestamp_ms for tick in runtime.seen],
        )
        self.assertEqual(9, len(journals.ticks.rows))
        self.assertEqual([], journals.signals.rows)


if __name__ == "__main__":
    unittest.main()
