"""Execution engine contract shared by the paper and demo-broker lanes."""

from __future__ import annotations

from typing import Optional, Protocol

from engines.contracts import Signal

from engines.execution.models import Settlement, TradeRecord


class ExecutionEngine(Protocol):
    @property
    def active_trade(self) -> Optional[TradeRecord]:
        ...

    async def start(self) -> None:
        ...

    async def on_tick(
        self, tick_time: float, price: float
    ) -> Optional[Settlement]:
        ...

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
    ) -> Optional[TradeRecord]:
        ...

    async def close(
        self, tick_time: Optional[float] = None
    ) -> Optional[Settlement]:
        ...
