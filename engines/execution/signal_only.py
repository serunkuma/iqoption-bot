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
        stake_policy: Optional[Any] = None,
        coordinator: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.state = state
        self.run_id = run_id
        self.journal = trade_journal
        self.portfolio = portfolio or Portfolio(settings)
        self.risk_engine = RiskEngine(
            settings,
            asset=getattr(settings.asset, "symbol", None),
            stake_policy=stake_policy,
        )
        self.stake_policy = self.risk_engine
        self._active: Optional[Any] = None
        self.coordinator = coordinator
        self.signal_count = 0
        self.last_risk_decision: Optional[dict[str, Any]] = None
        self._pending: list[dict[str, Any]] = []
        self.hypothetical_trades = 0
        self.hypothetical_wins = 0
        self.hypothetical_losses = 0
        self.hypothetical_draws = 0
        self.hypothetical_net = 0.0
        self.last_hypothetical_settlement: Optional[dict[str, Any]] = None

    @property
    def active_trade(self) -> Optional[Any]:
        return None

    @property
    def guard(self) -> Any:
        return self.portfolio.guard

    @property
    def balance_amount(self) -> Optional[float]:
        value = float(getattr(self.state, "session_balance", 0.0) or 0.0)
        return value if value > 0 else None

    async def start(self) -> None:
        return None

    def _apply_shared_state(self, state: Optional[Any]) -> None:
        if not isinstance(state, dict) and not hasattr(state, "get"):
            return
        self.risk_engine.apply_shared_state(state)
        if state.get("kill_switch") or state.get("account_halted"):
            reason = str(
                state.get("halt_reason")
                or ("kill_switch" if state.get("kill_switch") else "account_halted")
            )
            self.portfolio.guard.halt(reason)
            self.state.trading_halted = True
            self.state.halt_reason = reason
        elif state.get("lane_halted") or (
            bool(state.get("halted")) and state.get("halt_scope") == "lane"
        ):
            reason = str(state.get("halt_reason") or "lane_halted")
            self.state.trading_halted = True
            self.state.halt_reason = reason

    async def refresh_coordinator(self) -> None:
        if self.coordinator is None:
            return
        try:
            state = await self.coordinator.risk_state(self.settings.asset.symbol)
        except Exception:
            state = None
        if state:
            self._apply_shared_state(state)

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
        *,
        risk_decision: Optional[Any] = None,
    ) -> Optional[Any]:
        await self.refresh_coordinator()
        if risk_decision is None:
            risk_decision = self.risk_engine.evaluate(
                signal,
                playbook_decision=(signal.context_snapshot or {}).get(
                    "playbook_decision"
                ),
            )
        if not getattr(risk_decision, "allowed", True):
            return None
        self.signal_count += 1
        self.last_risk_decision = risk_decision.to_dict()
        direction = str(signal.direction or "").upper()
        if direction not in ("CALL", "PUT"):
            return None
        duration = max(1, int(signal.duration_seconds or 60))
        snapshot = signal.context_snapshot or {}
        condition = snapshot.get("condition") if isinstance(snapshot, dict) else None
        condition_action = (
            str(condition.get("action") or "").strip().lower()
            if isinstance(condition, dict)
            else ""
        )
        cautious = condition_action == "cautious" or (
            str(getattr(risk_decision, "reason", "") or "")
            == "condition_cautious_fixed"
        )
        self._pending.append(
            {
                "cautious": bool(cautious),
                "entry_price": float(price),
                "direction": direction,
                "expiry": float(tick_time) + duration,
                "stake": float(risk_decision.stake),
                "payout": float(
                    getattr(signal, "payout", 0.0)
                    or getattr(self.settings.execution, "payout", 0.0)
                    or 0.86
                ),
                "signal_timestamp": float(signal.timestamp),
                "expires_at": float(signal.signal_expires_at or 0.0),
            }
        )
        return None

    async def on_tick(self, tick_time: float, price: float) -> Optional[Any]:
        if not self._pending:
            return None
        remaining = []
        last: Optional[dict[str, Any]] = None
        for item in self._pending:
            if float(tick_time) < float(item["expiry"]):
                remaining.append(item)
                continue
            entry = float(item["entry_price"])
            delta = float(price) - entry
            if delta == 0:
                outcome, profit = "draw", 0.0
            else:
                won = (
                    delta > 0
                    if item["direction"] == "CALL"
                    else delta < 0
                )
                outcome = "win" if won else "loss"
                profit = (
                    float(item["stake"]) * float(item["payout"])
                    if won
                    else -float(item["stake"])
                )
            self.hypothetical_trades += 1
            if outcome == "win":
                self.hypothetical_wins += 1
            elif outcome == "loss":
                self.hypothetical_losses += 1
            else:
                self.hypothetical_draws += 1
            self.hypothetical_net += profit
            last = {
                "outcome": outcome,
                "profit": round(profit, 6),
                "entry_price": entry,
                "exit_price": float(price),
                "stake": float(item["stake"]),
                "expiry": float(item["expiry"]),
            }
            if bool(item.get("cautious")):
                # Cautious trades are fixed-away one-offs and never mutate the
                # martingale ladder.
                self.risk_engine.on_settlement(outcome)
            elif self.coordinator is not None:
                try:
                    report = await self.coordinator.settle_hypothetical(
                        self.settings.asset.symbol, outcome
                    )
                except Exception:
                    report = None
                if isinstance(report, dict):
                    state = report.get("state") or report.get("risk")
                    if hasattr(state, "get"):
                        self._apply_shared_state(state)
                else:
                    self.risk_engine.on_settlement(outcome)
            else:
                self.risk_engine.on_settlement(outcome)
        self._pending = remaining
        if last is not None:
            self.last_hypothetical_settlement = last
        return None

    async def close(self, tick_time: Optional[float] = None) -> Optional[Any]:
        self._pending.clear()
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
            "hypothetical_trades": int(self.hypothetical_trades),
            "hypothetical_wins": int(self.hypothetical_wins),
            "hypothetical_losses": int(self.hypothetical_losses),
            "hypothetical_draws": int(self.hypothetical_draws),
            "hypothetical_net": round(self.hypothetical_net, 6),
            "last_hypothetical_settlement": self.last_hypothetical_settlement,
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
