"""Blitz execution through the IQ Option bridge.

The engine turns one admitted ``Signal`` into at most one broker order, then
settles it from the broker's ``position-changed`` event. It never retries a
``buy`` frame, never trades outside the configured balance, and blocks new
orders while a position is open or adopted.

Paper settles locally; demo and live use this engine. Live is pinned to
the account's pinned ``balance_id`` from ``settings.json`` schema 5; ``runner.py
<account>`` trades normally and ``--paper``/``--signal-only`` are the local
modifiers.

The tick loop keeps running: settlement arrives on a background task and is
handed back through ``on_tick`` so the runner stays tick-driven.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import replace
from typing import Any, Callable, Deque, Mapping, Optional

from engines.contracts import RuntimeState, Signal
from engines.execution.payout_log import PayoutLogger, PayoutReading
from engines.execution.portfolio import Portfolio
from engines.execution.models import Settlement, TradeRecord
from iqoption_api import (
    CapExceeded,
    IQClient,
    IQOptionError,
    KillSwitch,
    NotConnected,
    NotDemo,
    PayoutBelowFloor,
    PositionUnreadable,
    Rejected,
    Timeout,
)
from engines.risk.engine import RiskEngine
from iqoption_api.models import Order
from settings import Settings

LOGGER = logging.getLogger("iqoption_bot.execution")

MIN_BLITZ_EXPIRATION = 30

#: After expiry, wait this long for the pushed ``position-changed`` frame before
#: asking the broker's closed-position history.  This recovers a settlement
#: whose push was lost during a short page/network feed gap without waiting the
#: full ``settlement_timeout_seconds``.
SETTLEMENT_RECONCILE_GRACE_SECONDS = 15.0


class PositionUnmanaged(IQOptionError):
    """A live position exists but its broker option id could not be resolved."""


class BlitzExecutionEngine:
    def __init__(
        self,
        settings: Settings,
        client: IQClient,
        state: RuntimeState,
        *,
        active_id: int,
        run_id: str,
        trade_journal: Optional[Any] = None,
        event_sink: Optional[Callable[[str, Mapping[str, Any]], None]] = None,
        min_payout: Optional[int] = None,
        payout_logger: Optional[PayoutLogger] = None,
        demo: bool = True,
        balance_id: Optional[int] = None,
        live_ledger: Optional[Any] = None,
        portfolio: Optional[Portfolio] = None,
        stake_policy: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.state = state
        self.active_id = int(active_id)
        self.run_id = run_id
        self.journal = trade_journal
        self._event_sink = event_sink
        self._payout_logger = payout_logger
        self.execution = settings.execution
        self.demo = bool(demo)
        self.balance_id = int(balance_id) if balance_id is not None else None
        # One portfolio per process; a lone engine (tests, tools) gets its own.
        self.portfolio = portfolio or Portfolio(settings, live_ledger=live_ledger)
        self._live_ledger = live_ledger or self.portfolio.live_ledger
        self.risk_engine = RiskEngine(
            settings,
            asset=getattr(settings.asset, "symbol", None),
            stake_policy=stake_policy,
        )
        # Backwards-compatible name: the risk engine exposes the stake policy surface.
        self.stake_policy = self.risk_engine
        self.min_payout = int(
            min_payout if min_payout is not None else settings.execution.min_payout
        )
        self._guard = self.portfolio.guard
        self.coordinator = getattr(client, "coordinator", None)
        self._coordinator_token: Optional[str] = None
        self._coordinator_tasks: set[asyncio.Task] = set()
        self._active: Optional[TradeRecord] = None
        self._completed: Deque[Settlement] = deque()
        self._halt_event_reason: Optional[str] = None
        self.halt_scope: Optional[str] = None
        self.halt_source: Optional[str] = None
        self.halt_run_id: Optional[str] = None
        self.halted_at: Optional[float] = None
        self._settle_task: Optional[asyncio.Task] = None
        self._payout_task: Optional[asyncio.Task] = None
        self._payout_percent: Optional[int] = None
        self._payout_seen_at: Optional[float] = None
        self._balance: Optional[Any] = None
        self._sequence = 0
        self.state.active_trade = None
        self._sync_state()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        await self.client.sync_time()
        await self.refresh_coordinator()
        self._balance = await self.client.balance(
            demo=self.demo, balance_id=self.balance_id
        )
        if self.demo and not self._balance.is_demo:
            raise NotDemo(
                f"balance {self._balance.id} is not a demo balance; refusing to trade"
            )
        if not self.demo and self._balance.is_demo:
            raise NotDemo(
                f"balance {self._balance.id} is a demo balance; the live lane "
                "requires a real account"
            )
        required_stake = float(self.risk_engine.current_amount())
        if float(self._balance.amount) < required_stake:
            level = int(getattr(self.stake_policy, "current_level", 1))
            raise IQOptionError(
                f"balance {self._balance.id} holds {self._balance.amount:g}, "
                f"below the required {self.risk_engine.stake_mode} level {level} stake "
                f"{required_stake:g}; refusing to start"
                if getattr(self.settings.execution, "martingale", None)
                and self.settings.execution.martingale.enabled
                else f"balance {self._balance.id} holds "
                f"{self._balance.amount:g}, below the {required_stake:g} "
                "stake; refusing to start"
            )
        schedule = getattr(self.settings.asset, "schedule", None)
        market_open = schedule is None or schedule.is_open(time.time())
        payout = await self.client.payout(self.active_id)
        if not market_open:
            if payout is not None and int(payout) >= int(self.min_payout):
                self._set_payout(payout)
            else:
                # Startup outside market hours waits for the scheduled open.
                # The refresh task retries and no order can pass the guard
                # until a fresh quote at or above the floor exists.
                payout = None
                self._payout_percent = None
                self._payout_seen_at = None
                self._event(
                    "payout_deferred",
                    active_id=self.active_id,
                    reason="market_closed",
                )
        else:
            if payout is None:
                raise IQOptionError(
                    f"the broker quoted no payout for active_id {self.active_id}"
                )
            if int(payout) < int(self.min_payout):
                raise PayoutBelowFloor(
                    f"quoted payout {int(payout)}% is below the floor "
                    f"{int(self.min_payout)}%; refusing to start"
                )
            self._set_payout(payout)
        policy_snapshot = self.stake_policy.snapshot()
        if policy_snapshot.get("enabled") and float(
            policy_snapshot.get("full_bust_exposure") or 0.0
        ) > float(self._balance.amount):
            LOGGER.warning(
                "[MARTINGALE] full ladder exposure %s exceeds balance %s; "
                "higher rungs may be refused",
                policy_snapshot.get("full_bust_exposure"),
                self._balance.amount,
            )
            self._event(
                "martingale_warning",
                reason="balance_below_full_exposure",
                balance=float(self._balance.amount),
                full_bust_exposure=float(
                    policy_snapshot.get("full_bust_exposure") or 0.0
                ),
                max_level=policy_snapshot.get("max_level"),
            )
        self._event(
            "broker_ready",
            balance=self._balance.amount,
            balance_id=self._balance.id,
            payout=payout,
        )
        await self._adopt_open_position()
        self._payout_task = asyncio.create_task(self._refresh_payout())

    async def _adopt_open_position(self) -> None:
        positions = [
            position
            for position in await self.client.positions(
                balance_id=self.balance_id, timeout=3.0
            )
            if position.active_id == self.active_id
        ]
        if not positions:
            return
        position = positions[0]
        if position.option_id is None:
            self._halt("position_unmanaged")
            self._event(
                "position_unmanaged",
                position_id=position.id,
                direction=position.direction,
                detail="open position has no resolvable option id; no new orders",
            )
            raise PositionUnmanaged(
                "an open position exists but its option id could not be resolved; "
                "settle it with `tools trade positions` before starting the lane"
            )
        if position.open_price <= 0 or str(position.direction).lower() not in (
            "call",
            "put",
        ):
            self._halt("position_unreadable")
            self._event(
                "position_unreadable",
                position_id=position.id,
                option_id=position.option_id,
                open_price=position.open_price,
                direction=position.direction,
            )
            raise PositionUnreadable(
                "an open position has no usable fill price or direction; "
                "settle it with `tools trade positions` before starting the lane"
            )
        now = time.time()
        duration = (
            float(position.expires_in)
            if position.expires_in is not None
            else 60.0
        )
        self._sequence += 1
        adopted_level = int(getattr(self.stake_policy, "current_level", 1))
        trade = TradeRecord(
            trade_id=f"{self.run_id}-demo-adopted-{position.option_id}",
            mode="demo",
            asset=self.settings.asset.symbol,
            direction=str(position.direction).upper(),
            signal_entry_price=float(position.open_price),
            entry_price=float(position.open_price),
            entry_time=now,
            expiry_time=now + duration,
            stake=float(self.stake_policy.current_amount()),
            payout=float(self.state.payout_rate or 0.0),
            status="adopted",
            settlement_source="broker",
            broker_option_id=int(position.option_id),
            broker_created=int(now),
            broker_expiry=int(now + duration),
            payout_percent=self._payout_percent,
            martingale_level=adopted_level,
            raw=(
                {"user_id": int(position.user_id)}
                if getattr(position, "user_id", None) is not None
                else {}
            ),
            signal_context={
                "adopted": True,
                "position_id": position.id,
                "martingale_level": adopted_level,
            },
        )
        self._active = trade
        self.state.active_trade = trade.to_row()
        self.portfolio.claim(self.settings.asset.symbol, trade)
        if self.coordinator is not None:
            try:
                adopted = await self.coordinator.register_open(
                    run_id=self.run_id,
                    symbol=self.settings.asset.symbol,
                    asset=self.settings.asset.symbol,
                    trade_id=trade.trade_id,
                    option_id=trade.broker_option_id,
                    direction=trade.direction,
                    stake=trade.stake,
                    entry_price=trade.entry_price,
                    entry_time=trade.entry_time,
                    expiry_time=trade.expiry_time,
                    payout=trade.payout,
                    mode=trade.mode,
                )
            except Exception:
                adopted = None
            if isinstance(adopted, Mapping) and adopted.get("token"):
                self._coordinator_token = str(adopted["token"])
        self._write(trade, event="adopted")
        self._event(
            "position_adopted",
            option_id=position.option_id,
            direction=trade.direction,
            expiry=trade.expiry_time,
        )
        self._settle_task = asyncio.create_task(
            self._settle(trade, timeout=duration + float(self.execution.settlement_timeout_seconds))
        )

    async def _refresh_payout(self) -> None:
        interval = float(self.execution.payout_refresh_seconds)
        if interval <= 0:
            return
        while True:
            await asyncio.sleep(interval)
            try:
                payout = await self.client.payout(self.active_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("payout refresh failed")
                continue
            if payout is not None:
                self._set_payout(payout)

    def _set_payout(self, payout: int) -> None:
        self._payout_percent = int(payout)
        self._payout_seen_at = time.time()
        self.state.payout_rate = float(payout) / 100.0
        if self._payout_logger is not None:
            try:
                self._payout_logger.record(
                    PayoutReading(
                        timestamp=self._payout_seen_at,
                        asset=self.settings.asset.symbol,
                        payout_rate=self.state.payout_rate,
                        source=self.settings.mode,
                    )
                )
            except Exception:
                LOGGER.exception("payout logger failed")

    # -- shared account coordinator ---------------------------------------

    def _apply_shared_state(self, state: Optional[Mapping[str, Any]]) -> None:
        if not isinstance(state, Mapping):
            return
        self.risk_engine.apply_shared_state(state)
        if state.get("kill_switch") or state.get("account_halted"):
            reason = str(
                state.get("halt_reason")
                or ("kill_switch" if state.get("kill_switch") else "account_halted")
            )
            source = state.get("halt_source")
            if state.get("kill_switch") and not source:
                source = "kill_switch"
            self._halt(
                reason,
                notify=False,
                scope=str(state.get("halt_scope") or "account"),
                source=str(source or "coordinator"),
                run_id=state.get("halted_by_run_id") or state.get("halt_run_id"),
                halted_at=state.get("halted_at"),
            )
        elif state.get("lane_halted"):
            reason = str(state.get("halt_reason") or "lane_halted")
            self.state.trading_halted = True
            self.state.halt_reason = reason
            self.halt_scope = str(state.get("halt_scope") or "lane")
            self.halt_source = str(state.get("halt_source") or "coordinator")
            if state.get("halted_by_run_id") is not None:
                self.halt_run_id = str(state.get("halted_by_run_id"))
            if state.get("halted_at") is not None:
                self.halted_at = float(state.get("halted_at"))
        elif bool(state.get("halted")) and state.get("halt_scope") == "lane":
            reason = str(state.get("halt_reason") or "lane_halted")
            self.state.trading_halted = True
            self.state.halt_reason = reason
            self.halt_scope = "lane"
            self.halt_source = str(state.get("halt_source") or "coordinator")
            if state.get("halted_by_run_id") is not None:
                self.halt_run_id = str(state.get("halted_by_run_id"))
            if state.get("halted_at") is not None:
                self.halted_at = float(state.get("halted_at"))

    async def refresh_coordinator(self) -> None:
        if self.coordinator is None:
            return
        try:
            state = await self.coordinator.risk_state(self.settings.asset.symbol)
        except Exception:
            LOGGER.exception("coordinator state refresh failed")
            return
        if state:
            self._apply_shared_state(state)

    async def _coordinator_halt_async(self, reason: str) -> None:
        if self.coordinator is None:
            return
        try:
            result = await self.coordinator.halt(
                str(reason),
                scope="account",
                symbol=self.settings.asset.symbol,
                source="runner_guard",
                run_id=self.run_id,
            )
            if isinstance(result, Mapping) and isinstance(result.get("state"), Mapping):
                self._apply_shared_state(result["state"])
        except Exception:
            LOGGER.exception("coordinator halt failed")

    def _spawn_coordinator_task(self, coro: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._coordinator_tasks.add(task)
        task.add_done_callback(self._coordinator_tasks.discard)

    async def _cancel_coordinator(self, token: Optional[str]) -> None:
        if self.coordinator is None or not token:
            return
        try:
            await self.coordinator.cancel_order(str(token))
        except Exception:
            LOGGER.exception("coordinator cancel failed")

    async def _admit_coordinator(
        self,
        *,
        direction: str,
        stake: float,
        level: int,
        mode: str,
        cautious: bool = False,
        condition_action: str = "",
    ) -> Optional[Mapping[str, Any]]:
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
                demo=bool(self.demo),
                trade_id="",
                cautious=bool(cautious),
                condition_action=str(condition_action or ""),
            )
        except Exception:
            LOGGER.exception("coordinator admission failed")
            result = None
        if not isinstance(result, Mapping):
            self._event("order_skipped", reason="coordinator_unavailable")
            return None
        state = result.get("state") or result.get("risk")
        self._apply_shared_state(state if isinstance(state, Mapping) else None)
        if not result.get("allowed"):
            self._event(
                "order_skipped",
                reason=str(result.get("reason") or "coordinator_denied"),
                risk_decision=dict(result),
            )
            return None
        token = str(result.get("token") or "")
        if not token:
            self._event("order_skipped", reason="coordinator_missing_token")
            return None
        return dict(result)

    async def _finish_coordinator(
        self,
        token: Optional[str],
        *,
        confirmed: bool,
        fields: Mapping[str, Any],
    ) -> None:
        if self.coordinator is None or not token:
            return
        try:
            if confirmed:
                result = await self.coordinator.confirm_order(str(token), **dict(fields))
            else:
                result = await self.coordinator.cancel_order(str(token))
        except Exception:
            LOGGER.exception("coordinator order update failed")
            return
        state = (result or {}).get("state") if isinstance(result, Mapping) else None
        if isinstance(state, Mapping):
            self._apply_shared_state(state)

    # -- signal / settlement ----------------------------------------------

    async def on_signal(
        self,
        signal: Signal,
        tick_time: float,
        price: float,
        *,
        risk_decision: Optional[Any] = None,
    ) -> Optional[TradeRecord]:
        if self._active is not None:
            self._event("order_skipped", reason="open_trade")
            return None
        await self.refresh_coordinator()
        allowed = self.portfolio.can_open(self.settings.asset.symbol)
        if not allowed.allowed:
            self._event(
                "order_skipped",
                reason=allowed.reason,
                open_trades=self.portfolio.count(),
            )
            return None
        if self.state.trading_halted:
            self._event(
                "order_skipped",
                reason=f"halted:{self.state.halt_reason or 'state'}",
            )
            return None
        if self._guard.halted:
            self._event("order_skipped", reason=f"halted:{self._guard.halt_reason}")
            return None
        expires_at = float(signal.signal_expires_at or 0.0)
        if expires_at > 0 and float(tick_time) > expires_at:
            self._event("order_skipped", reason="signal_expired")
            return None
        duration = int(signal.duration_seconds or 0)
        if duration < MIN_BLITZ_EXPIRATION:
            self._event(
                "order_skipped",
                reason="duration_below_floor",
                duration=duration,
                floor=MIN_BLITZ_EXPIRATION,
            )
            return None

        payout_percent = self._payout_percent
        payout_age = (
            time.time() - self._payout_seen_at
            if self._payout_seen_at is not None
            else None
        )
        if (
            payout_percent is None
            or payout_age is None
            or payout_age > float(self.execution.payout_max_age_seconds)
        ):
            refreshed = await self.client.payout(self.active_id)
            if refreshed is not None:
                self._set_payout(refreshed)
                payout_percent = refreshed
            elif payout_percent is None:
                self._event("order_skipped", reason="payout_unavailable")
                return None
            else:
                self._event(
                    "order_skipped",
                    reason="payout_stale",
                    age=round(float(payout_age or 0.0), 1),
                )
                return None
        if risk_decision is None:
            risk_decision = self.risk_engine.evaluate(
                signal,
                playbook_decision=(signal.context_snapshot or {}).get(
                    "playbook_decision"
                ),
                balance=(
                    float(self._balance.amount) if self._balance is not None else None
                ),
                payout=float(payout_percent) / 100.0,
            )
        if not risk_decision.allowed:
            self._event(
                "order_skipped",
                reason=risk_decision.reason,
                risk_decision=risk_decision.to_dict(),
            )
            return None
        direction = str(signal.direction).upper()
        if direction not in ("CALL", "PUT"):
            self._event("order_skipped", reason="invalid_direction")
            return None
        condition = {}
        snapshot = signal.context_snapshot or {}
        if isinstance(snapshot, Mapping):
            raw_condition = snapshot.get("condition")
            if isinstance(raw_condition, Mapping):
                condition = dict(raw_condition)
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
            decision_stake_mode = (
                "fixed"
                if one_off
                else str(risk_decision.stake_mode)
            )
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
                stake_mode=decision_stake_mode,
                reason=(
                    str(admission.get("reason") or risk_decision.reason)
                    if ladder_kind not in ("", "standard")
                    else risk_decision.reason
                ),
                details=details,
            )
        decision = self._guard.check(
            now=float(tick_time),
            stake=stake,
            payout_percent=payout_percent,
            has_open_trade=self.portfolio.has_open(self.settings.asset.symbol),
            balance=self._balance.amount if self._balance is not None else None,
            demo=bool(self._balance is not None and self._balance.is_demo),
        )
        if not decision.allowed:
            await self._cancel_coordinator(admission_token)
            self._event("order_skipped", reason=decision.reason)
            if decision.reason in ("kill_switch", "not_demo"):
                self._halt(decision.reason)
            return None
        self._event(
            "order_intent",
            direction=direction,
            stake=stake,
            martingale_level=level,
            stake_mode=risk_decision.stake_mode,
            ladder_kind=ladder_kind,
            one_off=one_off,
            ladder_eligible=ladder_eligible,
            ladder_generation=ladder_generation,
            risk_decision=risk_decision.to_dict(),
            payout=payout_percent,
            duration=duration,
            signal_entry=float(signal.entry_price),
        )

        try:
            order = await self.client.buy(
                active_id=self.active_id,
                direction=direction.lower(),
                stake=stake,
                expiration_size=duration,
                payout=payout_percent,
                demo=self.demo,
                balance_id=self.balance_id,
                min_payout=int(self.min_payout),
            )
        except (PayoutBelowFloor, Rejected, CapExceeded, KillSwitch) as exc:
            await self._cancel_coordinator(admission_token)
            self._event("order_rejected", reason=type(exc).__name__, detail=str(exc))
            if isinstance(exc, KillSwitch):
                self._halt("kill_switch")
                await self._coordinator_halt_async("kill_switch")
            return None
        except (Timeout, NotConnected) as exc:
            # The order may or may not be live. Never resend; stop the lane.
            reason = type(exc).__name__.lower()
            self._event("order_unconfirmed", reason=type(exc).__name__, detail=str(exc))
            self._halt(reason)
            await self._coordinator_halt_async(reason)
            return None
        except IQOptionError as exc:
            await self._cancel_coordinator(admission_token)
            self._event("order_rejected", reason=type(exc).__name__, detail=str(exc))
            return None

        self._sequence += 1
        raw_order = dict(order.raw)
        created_ms_raw = raw_order.get("created_millisecond")
        created_ms = (
            int(created_ms_raw)
            if isinstance(created_ms_raw, (int, float))
            and not isinstance(created_ms_raw, bool)
            else None
        )
        broker_accepted_at = (
            float(created_ms) / 1000.0
            if created_ms is not None
            else float(order.created)
        )
        signal_timestamp = float(signal.timestamp)
        trade = TradeRecord(
            trade_id=f"{self.run_id}-{'demo' if self.demo else 'live'}-{order.option_id}",
            mode="demo" if self.demo else "live",
            asset=signal.asset,
            direction=direction,
            signal_entry_price=float(signal.entry_price),
            entry_price=float(order.open_price),
            entry_time=float(tick_time),
            signal_timestamp=signal_timestamp,
            broker_created_ms=created_ms,
            broker_accepted_at=broker_accepted_at,
            fill_latency_seconds=broker_accepted_at - signal_timestamp,
            expiry_time=float(order.expiry),
            stake=float(order.stake),
            payout=float(payout_percent) / 100.0,
            status="open",
            settlement_source="broker",
            broker_request_id=order.request_id,
            broker_option_id=int(order.option_id),
            broker_created=int(order.created),
            broker_expiry=int(order.expiry),
            payout_percent=int(payout_percent),
            raw=raw_order,
            martingale_level=level,
            signal_context=_signal_context(
                signal,
                duration,
                martingale_level=level,
                risk_decision=risk_decision.to_dict(),
            ),
        )
        trade.signal_context.update(
            {
                "ladder_kind": ladder_kind,
                "one_off": one_off,
                "ladder_eligible": ladder_eligible,
                "ladder_generation": ladder_generation,
            }
        )
        self._active = trade
        self._coordinator_token = admission_token or None
        self.state.active_trade = trade.to_row()
        self.portfolio.claim(self.settings.asset.symbol, trade)
        await self._finish_coordinator(
            self._coordinator_token,
            confirmed=True,
            fields={
                "run_id": self.run_id,
                "symbol": self.settings.asset.symbol,
                "asset": self.settings.asset.symbol,
                "trade_id": trade.trade_id,
                "option_id": trade.broker_option_id,
                "direction": trade.direction,
                "stake": trade.stake,
                "entry_price": trade.entry_price,
                "entry_time": trade.entry_time,
                "expiry_time": trade.expiry_time,
                "payout": trade.payout,
                "mode": trade.mode,
            },
        )
        self._write(trade, event="open")
        self._event(
            "order_confirmed",
            option_id=trade.broker_option_id,
            request_id=trade.broker_request_id,
            direction=trade.direction,
            fill=trade.entry_price,
            expiry=trade.broker_expiry,
            payout=trade.payout_percent,
        )
        self._settle_task = asyncio.create_task(self._settle(trade))
        return trade

    async def _settle(self, trade: TradeRecord, *, timeout: Optional[float] = None) -> None:
        option_id = trade.broker_option_id
        if option_id is None:
            await self._finish_unresolved(trade, "missing_option_id")
            return
        if timeout is None:
            if trade.broker_expiry is not None and trade.broker_created is not None:
                contract = max(1.0, float(trade.broker_expiry - trade.broker_created))
            else:
                contract = max(1.0, float(trade.expiry_time) - float(trade.entry_time))
            timeout = contract + float(self.execution.settlement_timeout_seconds)
        else:
            contract = max(1.0, float(trade.expiry_time) - float(trade.entry_time))
        reconciled = False
        try:
            settlement, reconciled = await self._await_settlement(
                trade,
                int(option_id),
                contract=contract,
                timeout=float(timeout),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.exception("broker settlement failed")
            self._event("settlement_error", option_id=option_id, detail=str(exc))
            self._halt("settlement_error")
            await self._coordinator_halt_async("settlement_error")
            await self._finish_unresolved(trade, "settlement_error")
            return
        if settlement is None:
            self._event("settlement_timeout", option_id=option_id)
            self._halt("settlement_timeout")
            await self._coordinator_halt_async("settlement_timeout")
            await self._finish_unresolved(trade, "broker_settlement_timeout")
            return

        result = str(settlement.result).lower()
        if result == "win":
            outcome = "win"
        elif result in ("loose", "lose", "lost"):
            outcome = "loss"
        elif result in ("draw", "equal", "tie"):
            outcome = "draw"
        else:
            outcome = "unknown"

        now = time.time()
        trade.exit_price = settlement.expiration_value
        trade.settlement_time = now
        trade.outcome = outcome
        trade.profit = float(settlement.net)
        trade.status = "settled" if outcome != "unknown" else "settled_unknown"
        trade.settlement_source = "broker_reconcile" if reconciled else "broker"
        trade.raw = dict(settlement.raw)
        self._write(trade, event="settlement")
        self._event(
            "settlement",
            option_id=option_id,
            outcome=outcome,
            profit=trade.profit,
            exit_price=trade.exit_price,
            source=trade.settlement_source,
            reconciled=bool(reconciled),
        )
        if reconciled:
            self._event(
                "settlement_reconciled",
                option_id=option_id,
                outcome=outcome,
                profit=trade.profit,
                exit_price=trade.exit_price,
                source=trade.settlement_source,
            )
        coordinator_handled = False
        coordinator_token = self._coordinator_token
        if self.coordinator is not None and coordinator_token:
            try:
                outcome_report = await self.coordinator.settle_order(
                    str(coordinator_token),
                    symbol=self.settings.asset.symbol,
                    asset=trade.asset,
                    option_id=option_id,
                    trade_id=trade.trade_id,
                    outcome=outcome,
                    profit=float(trade.profit or 0.0),
                    stake=float(trade.stake),
                    at=now,
                    mode=trade.mode,
                )
            except Exception:
                LOGGER.exception("coordinator settlement update failed")
                outcome_report = None
            if isinstance(outcome_report, Mapping):
                coordinator_handled = True
                state = outcome_report.get("state") or outcome_report.get("risk")
                if isinstance(state, Mapping):
                    self._apply_shared_state(state)
                self._event(
                    "ladder_settlement",
                    option_id=option_id,
                    ladder_kind=outcome_report.get("ladder_kind"),
                    ladder_effect=outcome_report.get("ladder_effect"),
                    level_before=outcome_report.get("level_before"),
                    level_after=outcome_report.get("level_after"),
                    policy_outcome=outcome_report.get("policy_outcome"),
                )
                policy_label = str(outcome_report.get("policy_outcome") or "")
                if policy_label == "bust_halt":
                    scope = str(outcome_report.get("halt_scope") or "lane")
                    reason = str(
                        getattr(self.stake_policy, "halt_reason", None)
                        or ("martingale_bust" if scope == "account" else "martingale_bust_halted")
                    )
                    self._event(
                        "martingale_bust",
                        option_id=option_id,
                        action="halt_account" if scope == "account" else "halt_lane",
                        scope=scope,
                        reason=reason,
                        level=int(getattr(self.stake_policy, "max_level", 1)),
                    )
                elif outcome_report.get("account_halted"):
                    self._apply_shared_state(
                        {
                            "account_halted": True,
                            "halt_reason": outcome_report.get("account_halt_reason")
                            or "halted",
                        }
                    )
        if not coordinator_handled:
            self._guard.on_settlement(trade.profit or 0.0, at=now)
            if outcome in ("win", "loss", "draw"):
                policy_outcome = self.stake_policy.on_settlement(outcome)
                if policy_outcome == "bust_halt":
                    scope = str(getattr(self.stake_policy, "halt_scope", "lane"))
                    reason = str(
                        getattr(self.stake_policy, "halt_reason", None)
                        or ("martingale_bust" if scope == "account" else "martingale_bust_halted")
                    )
                    self._event(
                        "martingale_bust",
                        option_id=option_id,
                        action="halt_account" if scope == "account" else "halt_lane",
                        scope=scope,
                        reason=reason,
                        level=int(getattr(self.stake_policy, "max_level", 1)),
                    )
                    if scope == "account":
                        self._halt(reason)
                    else:
                        self.state.trading_halted = True
                        self.state.halt_reason = reason
                self._sync_state()
            if not self.demo and self._live_ledger is not None:
                try:
                    self._live_ledger.record(
                        trade_id=trade.trade_id,
                        outcome=trade.outcome or "unknown",
                        profit=float(trade.profit or 0.0),
                        stake=float(trade.stake),
                        at=now,
                        asset=trade.asset,
                    )
                except Exception:
                    LOGGER.exception("live day ledger failed")
        else:
            self._sync_state()
        await self._refresh_balance()
        self._active = None
        self._coordinator_token = None
        self.portfolio.release(self.settings.asset.symbol)
        self.state.active_trade = None
        self._sync_state()
        self._completed.append(
            Settlement(settled=True, trade=trade, reason="broker")
        )

    def _broker_now(self) -> float:
        try:
            return float(self.client.server_now())
        except Exception:
            return time.time()

    async def _await_settlement(
        self,
        trade: TradeRecord,
        option_id: int,
        *,
        contract: float,
        timeout: float,
    ) -> tuple[Optional[Any], bool]:
        """Wait for the push, then reconcile history near expiry and at timeout."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        expiry = (
            trade.broker_expiry
            if trade.broker_expiry is not None
            else trade.expiry_time
        )
        try:
            expiry_at = float(expiry)
        except (TypeError, ValueError):
            expiry_at = self._broker_now()
        max_grace = max(0.0, float(timeout) - float(contract))
        grace = min(float(SETTLEMENT_RECONCILE_GRACE_SECONDS), max_grace)
        first_wait = max(0.0, expiry_at + grace - self._broker_now())
        first_wait = min(first_wait, max(0.0, deadline - loop.time()))
        settlement = await self.client.wait_settlement(option_id, timeout=first_wait)
        if settlement is not None:
            return settlement, False

        settlement = await self._reconcile_settlement(trade, option_id)
        if settlement is not None:
            return settlement, True

        remaining = max(0.0, deadline - loop.time())
        if remaining > 0.0:
            settlement = await self.client.wait_settlement(
                option_id, timeout=remaining
            )
            if settlement is not None:
                return settlement, False

        settlement = await self._reconcile_settlement(trade, option_id)
        if settlement is not None:
            return settlement, True
        return None, False

    async def _reconcile_settlement(
        self, trade: TradeRecord, option_id: int
    ) -> Optional[Any]:
        reconcile = getattr(self.client, "reconcile_settlement", None)
        if not callable(reconcile):
            return None
        balance_id = self.balance_id
        if balance_id is None and self._balance is not None:
            balance_id = getattr(self._balance, "id", None)
        if balance_id is None:
            self._event(
                "settlement_reconcile_miss",
                option_id=option_id,
                reason="missing_balance_id",
            )
            return None
        raw = trade.raw if isinstance(trade.raw, Mapping) else {}
        raw_user = raw.get("user_id")
        user_id = (
            int(raw_user)
            if isinstance(raw_user, int) and not isinstance(raw_user, bool)
            else None
        )
        created = trade.broker_created
        self._event("settlement_reconcile_attempt", option_id=option_id)
        try:
            settlement = await reconcile(
                int(option_id),
                balance_id=int(balance_id),
                user_id=user_id,
                created=int(created) if created is not None else None,
                timeout=3.0,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.exception("broker settlement reconciliation failed")
            self._event(
                "settlement_reconcile_error",
                option_id=option_id,
                detail=str(exc),
            )
            return None
        if settlement is None:
            self._event("settlement_reconcile_miss", option_id=option_id)
            return None
        return settlement

    async def _finish_unresolved(self, trade: TradeRecord, reason: str) -> None:
        if trade.status == "unresolved_broker":
            return
        token = self._coordinator_token
        self._coordinator_token = None
        if self.coordinator is not None and token:
            try:
                await self.coordinator.unresolved_order(
                    str(token),
                    symbol=self.settings.asset.symbol,
                    asset=trade.asset,
                    option_id=trade.broker_option_id,
                    trade_id=trade.trade_id,
                    reason=str(reason),
                    halt=False,
                )
            except Exception:
                LOGGER.exception("coordinator unresolved update failed")
        trade.status = "unresolved_broker"
        trade.settlement_source = "unresolved_broker"
        trade.settlement_time = time.time()
        self._write(trade, event="unresolved")
        self._event(
            "settlement_unresolved",
            option_id=trade.broker_option_id,
            reason=reason,
            status=trade.status,
        )
        self._active = None
        self.portfolio.release(self.settings.asset.symbol)
        self.state.active_trade = None
        self._sync_state()
        self._completed.append(
            Settlement(settled=False, trade=trade, reason=reason)
        )

    async def on_tick(
        self, tick_time: float, price: float
    ) -> Optional[Settlement]:
        if self._completed:
            return self._completed.popleft()
        return None

    def pop_settlement(self) -> Optional[Settlement]:
        """Return a completed settlement without waiting for a tick.

        The heartbeat uses this so a broker result is surfaced even when the
        chart has stopped streaming prices.
        """

        if self._completed:
            return self._completed.popleft()
        return None

    async def close(
        self, tick_time: Optional[float] = None
    ) -> Optional[Settlement]:
        if self._payout_task is not None:
            self._payout_task.cancel()
            try:
                await self._payout_task
            except (asyncio.CancelledError, Exception):
                pass
            self._payout_task = None

        if self._completed:
            return self._completed.popleft()

        trade = self._active
        if trade is None:
            await self._drain_settle_task()
            return None

        # Block until the broker settles, bounded by the contract plus grace.
        now = time.time()
        try:
            broker_now = float(self.client.server_now())
        except Exception:
            broker_now = now
        remaining = max(
            0.0,
            float(trade.expiry_time) - broker_now
            + float(self.execution.shutdown_settle_seconds),
        )
        self._event(
            "shutdown_wait",
            option_id=trade.broker_option_id,
            remaining=remaining,
        )
        if self._settle_task is not None and not self._settle_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._settle_task), timeout=remaining
                )
            except asyncio.TimeoutError:
                self._event(
                    "shutdown_unresolved",
                    option_id=trade.broker_option_id,
                )
                self._settle_task.cancel()
                await self._finish_unresolved(trade, "shutdown_timeout")
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("settlement wait failed during shutdown")
                await self._finish_unresolved(trade, "shutdown_settlement_error")
        elif self._settle_task is not None and self._settle_task.done():
            try:
                self._settle_task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                LOGGER.exception("settlement task failed")

        if self._completed:
            return self._completed.popleft()
        if self._active is not None:
            await self._finish_unresolved(self._active, "shutdown_unresolved")
            return self._completed.popleft() if self._completed else None
        return None

    async def _drain_settle_task(self) -> None:
        if self._settle_task is None or self._settle_task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._settle_task), timeout=1.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    # -- helpers -----------------------------------------------------------

    @property
    def active_trade(self) -> Optional[TradeRecord]:
        return self._active

    @property
    def payout_percent(self) -> Optional[int]:
        return self._payout_percent

    @property
    def balance_amount(self) -> Optional[float]:
        return self._balance.amount if self._balance is not None else None

    @property
    def guard(self) -> ExecutionGuard:
        return self._guard

    def status(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "asset": self.settings.asset.symbol,
            "payout_percent": self._payout_percent,
            "balance": self.balance_amount,
            "open_trade": self._active is not None,
            "guard": self._guard.to_dict(),
            "portfolio": self.portfolio.status(),
            "stake_policy": self.stake_policy.snapshot(),
            "risk_engine": {
                "stake_mode": self.risk_engine.stake_mode,
                "base_stake": self.risk_engine.base_stake,
                "policy_hash": self.risk_engine.policy_hash,
            },
            "halt_scope": self.halt_scope,
            "halt_source": self.halt_source,
            "halt_run_id": self.halt_run_id,
            "halted_at": self.halted_at,
            "account": {
                "id": self._balance.id if self._balance is not None else self.balance_id,
                "type": self._balance.type if self._balance is not None else None,
                "demo": self.demo,
            },
        }
        if self._live_ledger is not None and not self.demo:
            try:
                payload["live_day"] = self._live_ledger.snapshot()
            except Exception:
                LOGGER.exception("live day ledger snapshot failed")
        return payload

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
            if scope == "account" and not self._guard.halted:
                self._guard.halt(reason)
            self.state.trading_halted = True
            self.state.halt_reason = reason

    def _halt(
        self,
        reason: str,
        *,
        notify: bool = True,
        scope: Optional[str] = None,
        source: Optional[str] = None,
        run_id: Optional[str] = None,
        halted_at: Optional[float] = None,
    ) -> None:
        reason = str(reason)
        self._guard.halt(reason)
        self.state.trading_halted = True
        self.state.halt_reason = reason
        if scope is not None:
            self.halt_scope = str(scope)
        elif self.halt_scope is None:
            self.halt_scope = "account"
        if source is not None:
            self.halt_source = str(source)
        elif self.halt_source is None:
            self.halt_source = "runner_guard"
        if run_id is not None:
            self.halt_run_id = str(run_id) if str(run_id) else None
        elif self.halt_run_id is None:
            self.halt_run_id = self.run_id
        if halted_at is not None:
            try:
                self.halted_at = float(halted_at)
            except (TypeError, ValueError):
                self.halted_at = time.time()
        elif self.halted_at is None:
            self.halted_at = time.time()
        if self._halt_event_reason != reason:
            self._halt_event_reason = reason
            self._event(
                "halt",
                reason=reason,
                scope=self.halt_scope,
                source=self.halt_source,
                run_id=self.halt_run_id,
                halted_at=self.halted_at,
            )
        if notify and self.coordinator is not None:
            self._spawn_coordinator_task(self._coordinator_halt_async(reason))

    async def _refresh_balance(self) -> None:
        try:
            self._balance = await self.client.balance(
                demo=self.demo, balance_id=self.balance_id
            )
        except Exception:
            LOGGER.exception("balance refresh failed")

    def _write(self, trade: TradeRecord, *, event: str) -> None:
        if self.journal is None:
            return
        row = trade.to_row()
        row["event"] = event
        self.journal.write(row)

    def _event(self, kind: str, **fields: Any) -> None:
        if self._event_sink is None:
            return
        try:
            self._event_sink(kind, fields)
        except Exception:
            LOGGER.exception("execution event sink failed")


def _signal_context(
    signal: Signal,
    duration: int,
    *,
    martingale_level: int = 1,
    risk_decision: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    context = {
        "martingale_level": int(martingale_level),
        "risk_decision": dict(risk_decision) if risk_decision is not None else None,
        "signal_timestamp": float(signal.timestamp),
        "signal_expires_at": float(signal.signal_expires_at or 0.0),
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
    }
    snapshot = signal.context_snapshot or {}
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
    ):
        if key in snapshot:
            context[key] = snapshot[key]
    return context


__all__ = ["BlitzExecutionEngine", "PositionUnmanaged"]
