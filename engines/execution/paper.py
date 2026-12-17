"""Fixed-stake paper execution with local-tick settlement."""

from __future__ import annotations

from typing import Any, Optional

from engines.contracts import RuntimeState, Signal

from engines.execution.models import Settlement, TradeRecord
from engines.execution.portfolio import Portfolio
from engines.risk.engine import RiskEngine
from settings import Settings


class PaperExecutionEngine:
    def __init__(
        self,
        settings: Settings,
        state: RuntimeState,
        *,
        run_id: str,
        trade_journal: Optional[Any] = None,
        portfolio: Optional[Portfolio] = None,
        stake_policy: Optional[Any] = None,
    ) -> None:
        if settings.execution.payout is None:
            raise ValueError("Paper execution requires execution.payout")
        self.settings = settings
        self.state = state
        self.run_id = run_id
        self.journal = trade_journal
        self.portfolio = portfolio or Portfolio(settings)
        self.risk_engine = RiskEngine(
            settings, asset=settings.asset.symbol, stake_policy=stake_policy
        )
        # Backwards-compatible name: the risk engine exposes the stake policy surface.
        self.stake_policy = self.risk_engine
        self._active: Optional[TradeRecord] = None
        self._sequence = 0
        self.state.active_trade = None
        self._sync_state()

    @property
    def active_trade(self) -> Optional[TradeRecord]:
        return self._active

    @property
    def guard(self) -> Any:
        return self.portfolio.guard

    @property
    def balance_amount(self) -> Optional[float]:
        value = float(getattr(self.state, "session_balance", 0.0) or 0.0)
        return value if value > 0 else None

    async def start(self) -> None:
        return None

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
        *,
        risk_decision: Optional[Any] = None,
    ) -> Optional[TradeRecord]:
        if self._active is not None:
            return None
        if self.portfolio.guard.halted or self.state.trading_halted:
            return None
        allowed = self.portfolio.can_open(self.settings.asset.symbol)
        if not allowed.allowed:
            return None
        direction = str(signal.direction).upper()
        if direction not in ("CALL", "PUT"):
            return None
        expires_at = float(signal.signal_expires_at or 0.0)
        if expires_at > 0 and tick_time >= expires_at:
            return None
        duration = max(1, int(signal.duration_seconds or 60))
        payout = float(self.settings.execution.payout or 0.0)
        if payout <= 0:
            return None
        if risk_decision is None:
            balance = (
                float(self.state.session_balance)
                if float(getattr(self.state, "session_balance", 0.0) or 0.0) > 0
                else None
            )
            risk_decision = self.risk_engine.evaluate(
                signal,
                playbook_decision=(signal.context_snapshot or {}).get(
                    "playbook_decision"
                ),
                balance=balance,
                payout=payout,
            )
        if not risk_decision.allowed:
            return None
        stake = float(risk_decision.stake)
        level = int(risk_decision.level)
        self._sequence += 1
        trade = TradeRecord(
            # The lane is part of the id: five lanes share one run, so a
            # per-engine sequence alone would give two trades the same id and
            # the report (which de-duplicates by id) would lose one.
            trade_id=(
                f"{self.run_id}-{self.settings.asset.symbol}-paper-"
                f"{self._sequence:04d}"
            ),
            mode="paper",
            asset=signal.asset,
            direction=direction,
            signal_entry_price=float(signal.entry_price),
            entry_price=float(price),
            entry_time=float(tick_time),
            expiry_time=float(tick_time) + duration,
            stake=stake,
            payout=payout,
            martingale_level=level,
            signal_context={
                "signal_timestamp": float(signal.timestamp),
                "signal_expires_at": expires_at,
                "duration_seconds": duration,
                "setup_type": signal.setup_type,
                "trigger_context": signal.trigger_context,
                "trade_type": signal.trade_type,
                "confidence": float(signal.confidence),
                "probability": float(signal.probability),
                "risk_score": float(signal.risk_score),
                "risk_adjusted_edge": float(signal.risk_adjusted_edge),
                "confidence_is_calibrated_probability": bool(
                    signal.confidence_is_calibrated_probability
                ),
                "martingale_level": level,
                "risk_decision": risk_decision.to_dict(),
                **{
                    key: signal.context_snapshot.get(key)
                    for key in (
                        "event_id",
                        "trigger_level",
                        "reading",
                        "candidate_policy",
                        "reentry_chain",
                        "playbook_decision",
                    )
                    if key in (signal.context_snapshot or {})
                },
            },
        )
        self._active = trade
        self.portfolio.claim(self.settings.asset.symbol, trade)
        self.state.active_trade = trade.to_row()
        self._sync_state()
        self._write(trade, event="open")
        return trade

    async def on_tick(
        self, tick_time: float, price: float
    ) -> Optional[Settlement]:
        trade = self._active
        if trade is None:
            return None
        if float(tick_time) < trade.expiry_time:
            return None
        late_seconds = max(0.0, float(tick_time) - trade.expiry_time)
        late = late_seconds > self.settings.execution.settlement_grace_seconds
        exit_price = float(price)
        if exit_price == trade.entry_price:
            outcome = "draw"
            profit = 0.0
        elif trade.direction == "CALL":
            won = exit_price > trade.entry_price
            outcome = "win" if won else "loss"
            profit = trade.stake * trade.payout if won else -trade.stake
        else:
            won = exit_price < trade.entry_price
            outcome = "win" if won else "loss"
            profit = trade.stake * trade.payout if won else -trade.stake
        trade.exit_price = exit_price
        trade.settlement_time = float(tick_time)
        trade.late_seconds = late_seconds
        trade.outcome = outcome
        trade.profit = profit
        trade.settlement_source = "paper_tick_late" if late else "paper_tick"
        trade.status = "late_estimate" if late else "settled"
        self._write(trade, event="settlement")
        self.risk_engine.on_settlement(outcome)
        self._sync_state()
        self._clear()
        return Settlement(settled=True, trade=trade, reason=trade.settlement_source)

    async def close(
        self, tick_time: Optional[float] = None
    ) -> Optional[Settlement]:
        trade = self._active
        if trade is None:
            return None
        trade.status = "unresolved"
        trade.settlement_source = "unresolved"
        trade.settlement_time = float(tick_time) if tick_time is not None else None
        self._write(trade, event="unresolved")
        self._clear()
        return Settlement(settled=False, trade=trade, reason="unresolved")

    def _clear(self) -> None:
        self._active = None
        self.portfolio.release(self.settings.asset.symbol)
        self.state.active_trade = None
        self._sync_state()

    def _sync_state(self) -> None:
        self.state.martingale_level = int(
            getattr(self.stake_policy, "current_level", 1) or 1
        )
        self.state.consecutive_losses = int(
            getattr(self.stake_policy, "consecutive_losses", 0) or 0
        )
        if bool(getattr(self.stake_policy, "halted", False)):
            scope = str(getattr(self.stake_policy, "halt_scope", "lane"))
            reason = str(
                getattr(self.stake_policy, "halt_reason", None)
                or ("martingale_bust" if scope == "account" else "martingale_bust_halted")
            )
            if scope == "account" and not self.portfolio.guard.halted:
                self.portfolio.guard.halt(reason)
            self.state.trading_halted = True
            self.state.halt_reason = reason

    def status(self) -> dict[str, Any]:
        return {
            "asset": self.settings.asset.symbol,
            "open_trade": self._active is not None,
            "portfolio": self.portfolio.status(),
            "stake_policy": self.risk_engine.snapshot(),
            "risk_engine": {
                "stake_mode": self.risk_engine.stake_mode,
                "base_stake": self.risk_engine.base_stake,
                "policy_hash": self.risk_engine.policy_hash,
            },
        }

    def _write(self, trade: TradeRecord, *, event: str) -> None:
        if self.journal is None:
            return
        row = trade.to_row()
        row["event"] = event
        self.journal.write(row)
