"""Fixed-stake paper execution with local-tick settlement."""

from __future__ import annotations

from typing import Any, Optional

from engines.contracts import RuntimeState, Signal

from engines.execution.models import Settlement, TradeRecord
from engines.execution.portfolio import Portfolio
from engines.risk.stake import FixedStakePolicy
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
    ) -> None:
        if settings.execution.payout is None:
            raise ValueError("Paper execution requires execution.payout")
        self.settings = settings
        self.state = state
        self.run_id = run_id
        self.journal = trade_journal
        self.portfolio = portfolio or Portfolio(settings)
        self.stake_policy = FixedStakePolicy(settings.execution.stake)
        self._active: Optional[TradeRecord] = None
        self._sequence = 0
        self.state.active_trade = None
        self.state.martingale_level = 1

    @property
    def active_trade(self) -> Optional[TradeRecord]:
        return self._active

    async def start(self) -> None:
        return None

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
    ) -> Optional[TradeRecord]:
        if self._active is not None:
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
            stake=self.stake_policy.amount(),
            payout=payout,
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
                **{
                    key: signal.context_snapshot.get(key)
                    for key in (
                        "event_id",
                        "trigger_level",
                        "reading",
                        "candidate_policy",
                        "reentry_chain",
                    )
                    if key in (signal.context_snapshot or {})
                },
            },
        )
        self._active = trade
        self.portfolio.claim(self.settings.asset.symbol, trade)
        self.state.active_trade = trade.to_row()
        self.state.martingale_level = 1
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
        self.state.martingale_level = 1

    def _write(self, trade: TradeRecord, *, event: str) -> None:
        if self.journal is None:
            return
        row = trade.to_row()
        row["event"] = event
        self.journal.write(row)
