"""Execution engine contract shared by paper and future live adapters."""

from __future__ import annotations

from typing import Optional, Protocol

from pocket_core.contracts import Signal

from iqoption_bot.engines.execution.models import PaperTrade, Settlement


class ExecutionEngine(Protocol):
    @property
    def active_trade(self) -> Optional[PaperTrade]:
        ...

    def on_tick(self, tick_time: float, price: float) -> Optional[Settlement]:
        ...

    def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
    ) -> Optional[PaperTrade]:
        ...

    def close(self, tick_time: Optional[float] = None) -> Optional[Settlement]:
        ...
