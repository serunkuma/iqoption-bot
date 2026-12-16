"""Execution adapter that journals signals and hypothetical risk but sends no orders."""

from __future__ import annotations

from typing import Any, Mapping, Optional

from engines.execution.portfolio import Portfolio
from engines.risk.engine import RiskEngine
from engines.contracts import Signal
from settings import Settings


class SignalOnlyExecution:
    def __init__(
        self,
        settings: Settings,
        state: Any,
        *,
        run_id: str = "",
        trade_journal: Optional[Any] = None,
        portfolio: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.state = state
        self.run_id = run_id
        self.journal = trade_journal
        self.portfolio = portfolio or Portfolio(settings)
        self.risk_engine = RiskEngine(
            settings, asset=getattr(settings.asset, "symbol", None)
        )
        self.stake_policy = self.risk_engine
        self._active: Optional[Any] = None
        self.signal_count = 0
        self.last_risk_decision: Optional[dict[str, Any]] = None

    @property
    def active_trade(self) -> Optional[Any]:
        return None

    @property
    def guard(self) -> Any:
        return self.portfolio.guard

    @property
    def balance_amount(self) -> Optional[float]:
        return None

    async def start(self) -> None:
        return None

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
        *,
        risk_decision: Optional[Any] = None,
    ) -> Optional[Any]:
        if risk_decision is None:
            risk_decision = self.risk_engine.evaluate(
                signal,
                playbook_decision=(signal.context_snapshot or {}).get(
                    "playbook_decision"
                ),
            )
        self.signal_count += 1
        self.last_risk_decision = risk_decision.to_dict()
        return None

    async def on_tick(self, tick_time: float, price: float) -> Optional[Any]:
        return None

    async def close(self, tick_time: Optional[float] = None) -> Optional[Any]:
        return None

    def status(self) -> dict[str, Any]:
        return {
            "asset": self.settings.asset.symbol,
            "adapter": "signal_only",
            "execution_policy": "signal_only",
            "signal_only": True,
            "open_trade": False,
            "active_trade": None,
            "trade": None,
            "signals_recorded": int(self.signal_count),
            "last_risk_decision": self.last_risk_decision,
            "guard": self.guard.to_dict(),
            "portfolio": self.portfolio.status(),
            "stake_policy": self.risk_engine.snapshot(),
            "risk_engine": {
                "stake_mode": self.risk_engine.stake_mode,
                "base_stake": self.risk_engine.base_stake,
                "policy_hash": self.risk_engine.policy_hash,
            },
        }


__all__ = ["SignalOnlyExecution"]
