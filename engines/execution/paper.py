"""Fixed-stake paper execution with local-tick settlement."""

from __future__ import annotations

from dataclasses import replace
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
        coordinator: Optional[Any] = None,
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
        self.coordinator = coordinator
        self._coordinator_token: Optional[str] = None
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

    async def _admit_coordinator(
        self,
        *,
        direction: str,
        stake: float,
        level: int,
        mode: str,
        cautious: bool = False,
        condition_action: str = "",
    ) -> Optional[dict]:
        if self.coordinator is None:
            return {
                "token": "",
                "stake": float(stake),
                "level": int(level),
                "kind": "standard",
                "one_off": False,
                "ladder_eligible": False,
                "reason": "",
                "allowed": True,
            }
        try:
            result = await self.coordinator.admit_order(
                run_id=self.run_id,
                symbol=self.settings.asset.symbol,
                asset=self.settings.asset.symbol,
                stake=float(stake),
                direction=direction,
                mode=str(mode),
                demo=False,
                trade_id="",
                cautious=bool(cautious),
                condition_action=str(condition_action or ""),
            )
        except Exception:
            result = None
        if not isinstance(result, dict):
            return None
        state = result.get("state") or result.get("risk")
        if hasattr(state, "get"):
            self._apply_shared_state(state)
        if not result.get("allowed"):
            return None
        token = str(result.get("token") or "")
        if not token:
            return None
        return dict(result)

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
        await self.refresh_coordinator()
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
        snapshot = signal.context_snapshot or {}
        condition = {}
        if isinstance(snapshot, dict) and isinstance(snapshot.get("condition"), dict):
            condition = dict(snapshot["condition"])
        condition_action = str(condition.get("action") or "").strip().lower()
        cautious = condition_action == "cautious" or (
            str(getattr(risk_decision, "reason", "") or "")
            == "condition_cautious_fixed"
        )
        admission = await self._admit_coordinator(
            direction=direction,
            stake=float(risk_decision.stake),
            level=int(risk_decision.level),
            mode=risk_decision.stake_mode,
            cautious=cautious,
            condition_action=condition_action,
        )
        if admission is None:
            return None
        admission_token = str(admission.get("token") or "")
        stake = float(admission.get("stake") or risk_decision.stake)
        level = int(admission.get("level") or risk_decision.level)
        ladder_kind = str(admission.get("kind") or "standard")
        one_off = bool(admission.get("one_off", False))
        ladder_eligible = bool(admission.get("ladder_eligible", False))
        ladder_generation = int(admission.get("generation", 1) or 1)
        if (
            ladder_kind not in ("", "standard")
            or abs(stake - float(risk_decision.stake)) > 1e-9
            or level != int(risk_decision.level)
        ):
            details = dict(getattr(risk_decision, "details", {}) or {})
            details.update(
                {
                    "ladder_kind": ladder_kind,
                    "one_off": one_off,
                    "ladder_eligible": ladder_eligible,
                    "generation": ladder_generation,
                    "coordinator_quote": {
                        "stake": stake,
                        "level": level,
                        "reason": admission.get("reason"),
                    },
                }
            )
            risk_decision = replace(
                risk_decision,
                stake=stake,
                level=level,
                multiplier=(
                    round(stake / float(risk_decision.base_stake), 6)
                    if float(risk_decision.base_stake or 0) > 0
                    else 1.0
                ),
                stake_mode=("fixed" if one_off else str(risk_decision.stake_mode)),
                reason=(
                    str(admission.get("reason") or risk_decision.reason)
                    if ladder_kind not in ("", "standard")
                    else risk_decision.reason
                ),
                details=details,
            )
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
                "ladder_kind": ladder_kind,
                "one_off": one_off,
                "ladder_eligible": ladder_eligible,
                "ladder_generation": ladder_generation,
                "risk_decision": risk_decision.to_dict(),
                **{
                    key: signal.context_snapshot.get(key)
                    for key in (
                        "event_id",
                        "candidate_id",
                        "trigger_level",
                        "reading",
                        "candidate_policy",
                        "reentry_chain",
                        "engine",
                        "mode",
                        "live_pilot",
                        "model_generation",
                        "feature_schema_version",
                        "model_receipt",
                        "playbook_decision",
                        "v4",
                        "signal_v6",
                    )
                    if key in (signal.context_snapshot or {})
                },
            },
        )
        self._active = trade
        self._coordinator_token = admission_token or None
        self.portfolio.claim(self.settings.asset.symbol, trade)
        self.state.active_trade = trade.to_row()
        self._sync_state()
        if self.coordinator is not None and self._coordinator_token:
            try:
                result = await self.coordinator.confirm_order(
                    self._coordinator_token,
                    run_id=self.run_id,
                    symbol=self.settings.asset.symbol,
                    asset=self.settings.asset.symbol,
                    trade_id=trade.trade_id,
                    direction=trade.direction,
                    stake=trade.stake,
                    entry_price=trade.entry_price,
                    entry_time=trade.entry_time,
                    expiry_time=trade.expiry_time,
                    mode="paper",
                )
            except Exception:
                result = None
            if isinstance(result, dict) and hasattr(result.get("state"), "get"):
                self._apply_shared_state(result.get("state"))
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
        coordinator_handled = False
        if self.coordinator is not None and self._coordinator_token:
            try:
                report = await self.coordinator.settle_order(
                    self._coordinator_token,
                    symbol=self.settings.asset.symbol,
                    asset=trade.asset,
                    trade_id=trade.trade_id,
                    outcome=outcome,
                    profit=float(profit),
                    stake=float(trade.stake),
                    at=float(tick_time),
                    mode="paper",
                )
            except Exception:
                report = None
            if isinstance(report, dict):
                coordinator_handled = True
                state = report.get("state") or report.get("risk")
                if hasattr(state, "get"):
                    self._apply_shared_state(state)
        if not coordinator_handled:
            self.risk_engine.on_settlement(outcome)
        self._sync_state()
        self._coordinator_token = None
        self._clear()
        return Settlement(settled=True, trade=trade, reason=trade.settlement_source)

    async def close(
        self, tick_time: Optional[float] = None
    ) -> Optional[Settlement]:
        trade = self._active
        if trade is None:
            return None
        token = self._coordinator_token
        self._coordinator_token = None
        if self.coordinator is not None and token:
            try:
                await self.coordinator.unresolved_order(
                    token,
                    symbol=self.settings.asset.symbol,
                    asset=trade.asset,
                    trade_id=trade.trade_id,
                    reason="unresolved",
                    halt=False,
                )
            except Exception:
                pass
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
