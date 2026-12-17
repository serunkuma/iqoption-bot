"""Daemon-hosted account coordinator.

One coordinator lives in each account's bridge daemon.  Every runner process
sharing that account/port asks it before placing an order and reports broker
confirmations/settlements back.  The coordinator therefore owns the account's
shared exposure slots, halt/kill state, account/lane martingale ladder, atomic
day ledger, and serialized broker order journal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

from engines.execution.live_ledger import LiveDayLedger
from engines.execution.portfolio import build_guard
from engines.risk.stake import (
    build_stake_policy,
    martingale_state_key,
)
from engines.runtime.session import broker_journal_path
from iqoption_api.journal import OrderJournal

LOGGER = logging.getLogger("iqoption_bot.coordinator")

MAX_SETTLED_MEMORY = 2048


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_outcome(value: Any) -> str:
    label = str(value or "").strip().lower()
    if label == "win":
        return "win"
    if label in ("loose", "lose", "lost", "loss"):
        return "loss"
    if label in ("draw", "equal", "tie"):
        return "draw"
    return "unknown"


class AccountCoordinator:
    """Serialized account state shared by every runner on one bridge port."""

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.account = str(getattr(settings, "account_name", "") or "")
        self.mode = str(getattr(settings, "mode", "paper") or "paper")
        self.account_kind = str(getattr(settings, "account_kind", "") or "")
        self.lock = asyncio.Lock()
        guard_settings = settings
        if int(getattr(settings.execution, "max_open_trades", 0) or 0) < 1:
            guard_settings = replace(
                settings,
                execution=replace(settings.execution, max_open_trades=1),
            )
        self.guard = build_guard(guard_settings)
        configured = getattr(settings, "configured_max_open_trades", None)
        if configured is None:
            configured = getattr(settings.execution, "max_open_trades", 1)
        self.max_open_trades = int(configured)
        self.max_open_per_asset = max(
            1, int(getattr(settings.execution, "max_open_trades_per_asset", 1) or 1)
        )
        self.open_trades: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.pending_orders: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.settled_tokens: "OrderedDict[str, float]" = OrderedDict()
        self.lane_halts: Dict[str, str] = {}
        self.policies: Dict[str, Any] = {}
        self._sequence = 0
        self.ledger = (
            LiveDayLedger(
                settings.execution.live_ledger_root,
                stake=float(settings.execution.stake),
            )
            if self.mode == "live"
            else None
        )
        self.journal_path = broker_journal_path(settings)
        self.on_change: Optional[Callable[[], None]] = None
        self.kill_paths: list[Path] = []
        kill = getattr(settings.execution, "kill_switch_path", None)
        if kill:
            self.kill_paths.append(Path(kill))
        global_kill = getattr(settings, "global_kill_switch_path", None)
        if global_kill and Path(global_kill) not in self.kill_paths:
            self.kill_paths.append(Path(global_kill))

    # -- helpers -----------------------------------------------------------

    def _notify(self) -> None:
        callback = self.on_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            LOGGER.exception("coordinator change callback failed")

    def _lane_view(self, symbol: str) -> Any:
        try:
            return self.settings.with_lane(symbol)
        except Exception:
            return self.settings

    def _policy_key(self, symbol: str) -> str:
        try:
            return martingale_state_key(self._lane_view(symbol), symbol)
        except Exception:
            return f"lane:{symbol}"

    def _policy(self, symbol: str) -> Any:
        view = self._lane_view(symbol)
        key = self._policy_key(symbol)
        cached = self.policies.get(key)
        if cached is not None:
            return cached
        policy = build_stake_policy(view, asset=symbol)
        self.policies[key] = policy
        return policy

    def _kill_switch_present(self) -> Optional[Path]:
        for path in self.kill_paths:
            try:
                if path.exists():
                    return path
            except OSError:
                continue
        return None

    def _check_kill_locked(self) -> Optional[str]:
        path = self._kill_switch_present()
        if path is not None:
            self.guard.halt("kill_switch")
            return str(path)
        return None

    def _risk_state_locked(self, symbol: str) -> Dict[str, Any]:
        policy = self._policy(symbol)
        lane_halt = self.lane_halts.get(symbol)
        account_halted = bool(self.guard.halted)
        kill_path = self.kill_paths and any(p.exists() for p in self.kill_paths)
        if kill_path:
            account_halted = True
        halted = bool(
            getattr(policy, "halted", False)
            or lane_halt
            or account_halted
        )
        if account_halted:
            reason = self.guard.halt_reason or ("kill_switch" if kill_path else "halted")
            scope = "account"
        elif lane_halt:
            reason = lane_halt
            scope = "lane"
        elif bool(getattr(policy, "halted", False)):
            reason = getattr(policy, "halt_reason", None) or "martingale_bust_halted"
            scope = str(getattr(policy, "halt_scope", "lane") or "lane")
        else:
            reason = None
            scope = None
        snapshot_fn = getattr(policy, "snapshot", None)
        try:
            snapshot = dict(snapshot_fn()) if callable(snapshot_fn) else {}
        except Exception:
            snapshot = {}
        level = int(getattr(policy, "current_level", 1) or 1)
        try:
            current_amount = float(policy.current_amount())
        except Exception:
            current_amount = float(getattr(self.settings.execution, "stake", 0.0) or 0.0)
        return {
            **snapshot,
            "symbol": symbol,
            "stake_mode": str(
                getattr(self.settings.execution, "stake_mode", "fixed") or "fixed"
            ),
            "base_stake": float(self.settings.execution.stake),
            "level": level,
            "current_level": level,
            "current_amount": current_amount,
            "current_stake": current_amount,
            "consecutive_losses": int(
                getattr(policy, "consecutive_losses", 0) or 0
            ),
            "busts": int(getattr(policy, "busts", 0) or 0),
            "last_outcome": getattr(policy, "last_outcome", None),
            "halted": halted,
            "account_halted": account_halted,
            "lane_halted": bool(lane_halt),
            "halt_reason": reason,
            "halt_scope": scope,
            "kill_switch": bool(kill_path),
            "state_key": self._policy_key(symbol),
        }

    def snapshot_locked(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        open_by_symbol: Dict[str, int] = {}
        for item in self.open_trades.values():
            name = str(item.get("symbol") or "")
            open_by_symbol[name] = open_by_symbol.get(name, 0) + 1
        pending_by_symbol: Dict[str, int] = {}
        for item in self.pending_orders.values():
            name = str(item.get("symbol") or "")
            pending_by_symbol[name] = pending_by_symbol.get(name, 0) + 1
        payload: Dict[str, Any] = {
            "account": self.account,
            "mode": self.mode,
            "account_kind": self.account_kind,
            "max_open_trades": self.max_open_trades,
            "max_open_trades_per_asset": self.max_open_per_asset,
            "open_trades": len(self.open_trades),
            "pending_orders": len(self.pending_orders),
            "open_by_symbol": open_by_symbol,
            "pending_by_symbol": pending_by_symbol,
            "lane_halts": dict(self.lane_halts),
            "halts": self.guard.to_dict(),
            "halted": bool(self.guard.halted),
            "halt_reason": self.guard.halt_reason,
            "updated_at": _now_iso(),
        }
        if self.ledger is not None:
            try:
                payload["live_day"] = self.ledger.snapshot()
            except Exception:
                LOGGER.exception("coordinator day ledger snapshot failed")
        symbols = [symbol] if symbol else list(
            {str(item.get("symbol")) for item in (*self.open_trades.values(), *self.pending_orders.values()) if item.get("symbol")}
        )
        payload["risk"] = {
            name: self._risk_state_locked(name) for name in symbols
        }
        return payload

    # -- operations (call under lock helpers) ------------------------------

    def _admit_locked(
        self,
        *,
        run_id: str,
        symbol: str,
        asset: str = "",
        stake: float = 0.0,
        direction: str = "",
        mode: str = "",
        demo: bool = False,
        trade_id: str = "",
    ) -> Dict[str, Any]:
        kill_path = self._check_kill_locked()
        if kill_path is not None:
            return {
                "ok": True,
                "allowed": False,
                "reason": "kill_switch",
                "state": self._risk_state_locked(symbol),
            }
        if self.guard.halted:
            return {
                "ok": True,
                "allowed": False,
                "reason": f"halted:{self.guard.halt_reason or 'unknown'}",
                "state": self._risk_state_locked(symbol),
            }
        if symbol in self.lane_halts:
            return {
                "ok": True,
                "allowed": False,
                "reason": f"halted:{self.lane_halts[symbol]}",
                "state": self._risk_state_locked(symbol),
            }
        symbol_open = sum(
            1
            for item in (*self.pending_orders.values(), *self.open_trades.values())
            if str(item.get("symbol") or "") == symbol
        )
        if symbol_open >= self.max_open_per_asset:
            return {
                "ok": True,
                "allowed": False,
                "reason": "open_trade",
                "state": self._risk_state_locked(symbol),
            }
        total_open = len(self.pending_orders) + len(self.open_trades)
        if total_open >= self.max_open_trades:
            return {
                "ok": True,
                "allowed": False,
                "reason": "account_open_trade",
                "state": self._risk_state_locked(symbol),
            }
        self._sequence += 1
        token = f"{run_id or 'runner'}:{symbol}:{self._sequence}"
        self.pending_orders[token] = {
            "token": token,
            "run_id": str(run_id or ""),
            "symbol": symbol,
            "asset": str(asset or symbol),
            "stake": float(stake or 0.0),
            "direction": str(direction or ""),
            "mode": str(mode or self.mode),
            "demo": bool(demo),
            "trade_id": str(trade_id or ""),
            "admitted_at": time.time(),
        }
        return {
            "ok": True,
            "allowed": True,
            "token": token,
            "reason": "ok",
            "risk": self._risk_state_locked(symbol),
            "state": self._risk_state_locked(symbol),
        }

    def _find_token_locked(
        self,
        *,
        token: Optional[str] = None,
        option_id: Optional[Any] = None,
        trade_id: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> Optional[str]:
        if token and (token in self.pending_orders or token in self.open_trades):
            return str(token)
        if option_id is not None:
            for key, item in self.open_trades.items():
                if item.get("option_id") is not None and str(item.get("option_id")) == str(option_id):
                    return key
        if trade_id:
            for key, item in self.open_trades.items():
                if str(item.get("trade_id") or "") == str(trade_id):
                    return key
        if symbol:
            for key, item in reversed(list(self.open_trades.items())):
                if str(item.get("symbol") or "") == str(symbol):
                    return key
        return None

    def _confirm_locked(
        self, token: str, fields: Mapping[str, Any]
    ) -> Dict[str, Any]:
        pending = self.pending_orders.pop(token, None)
        symbol = str(
            fields.get("symbol")
            or (pending or {}).get("symbol")
            or ""
        )
        info = dict(pending or {})
        info.update(
            {
                "token": token,
                "symbol": symbol,
                "run_id": fields.get("run_id") or info.get("run_id") or "",
                "trade_id": fields.get("trade_id") or info.get("trade_id") or "",
                "option_id": fields.get("option_id"),
                "direction": fields.get("direction") or info.get("direction") or "",
                "stake": float(fields.get("stake") or info.get("stake") or 0.0),
                "entry_price": fields.get("entry_price"),
                "entry_time": fields.get("entry_time"),
                "expiry_time": fields.get("expiry_time"),
                "payout": fields.get("payout"),
                "mode": fields.get("mode") or info.get("mode") or self.mode,
                "confirmed_at": time.time(),
            }
        )
        if symbol:
            self.open_trades[token] = info
        return {
            "ok": True,
            "token": token,
            "open_trades": len(self.open_trades),
            "risk": self._risk_state_locked(symbol),
            "state": self._risk_state_locked(symbol),
        }

    def _register_open_locked(
        self, fields: Mapping[str, Any]
    ) -> Dict[str, Any]:
        symbol = str(fields.get("symbol") or fields.get("asset") or "")
        for existing in self.open_trades.values():
            if str(existing.get("symbol") or "") == symbol:
                return {
                    "ok": True,
                    "reused": True,
                    "token": None,
                    "risk": self._risk_state_locked(symbol),
                    "state": self._risk_state_locked(symbol),
                }
        self._sequence += 1
        token = f"adopted:{fields.get('run_id') or 'runner'}:{symbol}:{self._sequence}"
        info = {
            "token": token,
            "run_id": str(fields.get("run_id") or ""),
            "symbol": symbol,
            "asset": str(fields.get("asset") or symbol),
            "trade_id": str(fields.get("trade_id") or ""),
            "option_id": fields.get("option_id"),
            "direction": str(fields.get("direction") or ""),
            "stake": float(fields.get("stake") or 0.0),
            "entry_price": fields.get("entry_price"),
            "entry_time": fields.get("entry_time"),
            "expiry_time": fields.get("expiry_time"),
            "payout": fields.get("payout"),
            "mode": str(fields.get("mode") or self.mode),
            "adopted": True,
            "confirmed_at": time.time(),
        }
        if symbol:
            self.open_trades[token] = info
        return {
            "ok": True,
            "token": token,
            "open_trades": len(self.open_trades),
            "risk": self._risk_state_locked(symbol),
            "state": self._risk_state_locked(symbol),
        }

    def _cancel_locked(self, token: str) -> Dict[str, Any]:
        pending = self.pending_orders.pop(str(token), None)
        symbol = str((pending or {}).get("symbol") or "")
        return {
            "ok": True,
            "cancelled": bool(pending),
            "token": str(token),
            "state": self._risk_state_locked(symbol) if symbol else None,
        }

    def _settle_locked(
        self,
        token: str,
        fields: Mapping[str, Any],
        *,
        record_ledger: bool = True,
    ) -> Dict[str, Any]:
        token_text = str(token)
        if token_text in self.settled_tokens:
            symbol = str(fields.get("symbol") or "")
            return {
                "ok": True,
                "duplicate": True,
                "state": self._risk_state_locked(symbol) if symbol else None,
                "risk": self._risk_state_locked(symbol) if symbol else None,
            }
        open_info = self.open_trades.pop(token_text, None)
        self.pending_orders.pop(token_text, None)
        info = dict(open_info or {})
        symbol = str(fields.get("symbol") or info.get("symbol") or "")
        if not symbol:
            symbol = str(getattr(getattr(self.settings, "asset", None), "symbol", "") or "")
        asset_name = str(info.get("asset") or symbol)
        outcome_raw = fields.get("outcome")
        outcome = normalize_outcome(outcome_raw)
        try:
            profit = float(fields.get("profit") or 0.0)
        except (TypeError, ValueError):
            profit = 0.0
        try:
            stake = float(fields.get("stake") or info.get("stake") or self.settings.execution.stake)
        except (TypeError, ValueError):
            stake = float(self.settings.execution.stake)
        trade_id = str(fields.get("trade_id") or info.get("trade_id") or token_text)
        option_id = fields.get("option_id") if fields.get("option_id") is not None else info.get("option_id")
        try:
            at = float(fields.get("at") or time.time())
        except (TypeError, ValueError):
            at = time.time()
        policy_outcome = "unchanged"
        policy = self._policy(symbol)
        try:
            if outcome in ("win", "loss", "draw"):
                policy_outcome = str(policy.on_settlement(outcome))
        except Exception:
            LOGGER.exception("coordinator martingale settlement failed for %s", symbol)
        self.guard.on_settlement(profit, at=at)
        if policy_outcome == "bust_halt":
            scope = str(getattr(policy, "halt_scope", "lane") or "lane")
            reason = str(
                getattr(policy, "halt_reason", None)
                or ("martingale_bust" if scope == "account" else "martingale_bust_halted")
            )
            if scope == "account":
                self.guard.halt(reason)
            else:
                self.lane_halts[symbol] = reason
        if record_ledger and self.ledger is not None:
            try:
                self.ledger.record(
                    trade_id=trade_id,
                    outcome=outcome_raw or outcome,
                    profit=profit,
                    stake=stake,
                    at=at,
                    asset=asset_name,
                )
            except Exception:
                LOGGER.exception("coordinator day ledger update failed")
        self.settled_tokens[token_text] = at
        while len(self.settled_tokens) > MAX_SETTLED_MEMORY:
            self.settled_tokens.popitem(last=False)
        return {
            "ok": True,
            "token": token_text,
            "symbol": symbol,
            "option_id": option_id,
            "trade_id": trade_id,
            "outcome": outcome,
            "profit": profit,
            "stake": stake,
            "policy_outcome": policy_outcome,
            "halt_scope": str(getattr(policy, "halt_scope", "lane") or "lane"),
            "risk": self._risk_state_locked(symbol),
            "state": self._risk_state_locked(symbol),
            "account_halted": bool(self.guard.halted),
            "account_halt_reason": self.guard.halt_reason,
            "open_trades": len(self.open_trades),
        }

    def _halt_locked(self, reason: str, scope: str = "account", symbol: Optional[str] = None) -> Dict[str, Any]:
        label = str(reason or "halted")
        scope_label = str(scope or "account").lower()
        if scope_label == "lane" and symbol:
            self.lane_halts[str(symbol)] = label
        else:
            self.guard.halt(label)
        return {
            "ok": True,
            "halted": bool(self.guard.halted),
            "halt_reason": self.guard.halt_reason,
            "lane_halts": dict(self.lane_halts),
            "state": self._risk_state_locked(symbol) if symbol else None,
        }

    # -- public async API --------------------------------------------------

    async def admit_order(
        self,
        *,
        run_id: str,
        symbol: str,
        asset: str = "",
        stake: float = 0.0,
        direction: str = "",
        mode: str = "",
        demo: bool = False,
        trade_id: str = "",
    ) -> Dict[str, Any]:
        async with self.lock:
            result = self._admit_locked(
                run_id=run_id,
                symbol=symbol,
                asset=asset,
                stake=stake,
                direction=direction,
                mode=mode,
                demo=demo,
                trade_id=trade_id,
            )
            self._notify()
            return result

    async def cancel_order(self, token: str) -> Dict[str, Any]:
        async with self.lock:
            result = self._cancel_locked(str(token))
            self._notify()
            return result

    async def register_open(
        self,
        fields: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        merged: Dict[str, Any] = dict(fields or {})
        merged.update(kwargs)
        async with self.lock:
            result = self._register_open_locked(merged)
            self._notify()
            return result

    async def confirm_order(
        self,
        token: str,
        fields: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        merged: Dict[str, Any] = dict(fields or {})
        merged.update(kwargs)
        async with self.lock:
            result = self._confirm_locked(str(token), merged)
            self._notify()
            return result

    async def settle_order(
        self,
        token: str,
        fields: Optional[Mapping[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        merged: Dict[str, Any] = dict(fields or {})
        merged.update(kwargs)
        async with self.lock:
            result = self._settle_locked(str(token), merged)
            self._notify()
            return result

    async def unresolved_order(
        self,
        token: Optional[str],
        *,
        fields: Mapping[str, Any],
    ) -> Dict[str, Any]:
        async with self.lock:
            found = self._find_token_locked(
                token=token,
                option_id=fields.get("option_id"),
                trade_id=fields.get("trade_id"),
                symbol=fields.get("symbol"),
            )
            removed = None
            if found is not None:
                removed = self.open_trades.pop(found, None) or self.pending_orders.pop(found, None)
            symbol = str(fields.get("symbol") or (removed or {}).get("symbol") or "")
            if fields.get("halt"):
                self.guard.halt(str(fields.get("reason") or "unresolved"))
            result = {
                "ok": True,
                "token": found,
                "released": removed is not None,
                "risk": self._risk_state_locked(symbol) if symbol else None,
                "state": self._risk_state_locked(symbol) if symbol else None,
            }
            self._notify()
            return result

    async def halt(
        self,
        reason: str,
        *,
        scope: str = "account",
        symbol: Optional[str] = None,
    ) -> Dict[str, Any]:
        async with self.lock:
            result = self._halt_locked(reason, scope=scope, symbol=symbol)
            self._notify()
            return result

    async def state(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        async with self.lock:
            kill_path = self._check_kill_locked()
            if kill_path:
                self._notify()
            return {
                "ok": True,
                "risk": self._risk_state_locked(symbol) if symbol else None,
                "snapshot": self.snapshot_locked(symbol),
                "state": self._risk_state_locked(symbol) if symbol else None,
            }

    async def risk_state(self, symbol: str) -> Dict[str, Any]:
        async with self.lock:
            kill_path = self._check_kill_locked()
            if kill_path:
                self._notify()
            return self._risk_state_locked(str(symbol))

    async def journal(self, event: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        async with self.lock:
            try:
                OrderJournal(self.journal_path).record(str(event), dict(payload))
                return {"ok": True, "path": str(self.journal_path)}
            except Exception as exc:
                LOGGER.error("coordinator journal append failed: %s", exc)
                return {"ok": False, "error": str(exc)}

    async def snapshot(self, symbol: Optional[str] = None) -> Dict[str, Any]:
        async with self.lock:
            return self.snapshot_locked(symbol)

    async def settle_hypothetical(
        self, symbol: str, outcome: Any
    ) -> Dict[str, Any]:
        """Advance the shared ladder for signal-only hypothetical outcomes."""

        async with self.lock:
            name = str(symbol or "")
            label = normalize_outcome(outcome)
            policy_outcome = "unchanged"
            policy = self._policy(name)
            try:
                if label in ("win", "loss", "draw"):
                    policy_outcome = str(policy.on_settlement(label))
            except Exception:
                LOGGER.exception("coordinator hypothetical settlement failed")
            if policy_outcome == "bust_halt":
                scope = str(getattr(policy, "halt_scope", "lane") or "lane")
                reason = str(
                    getattr(policy, "halt_reason", None)
                    or (
                        "martingale_bust"
                        if scope == "account"
                        else "martingale_bust_halted"
                    )
                )
                if scope == "account":
                    self.guard.halt(reason)
                else:
                    self.lane_halts[name] = reason
            result = {
                "ok": True,
                "policy_outcome": policy_outcome,
                "risk": self._risk_state_locked(name),
                "state": self._risk_state_locked(name),
            }
            self._notify()
            return result

    async def handle(
        self,
        op: str,
        fields: Mapping[str, Any],
        runner: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        action = str(op or "").strip().lower()
        data = dict(fields or {})
        if action in ("admit", "admit_order"):
            return await self.admit_order(
                run_id=str(data.get("run_id") or (runner or {}).get("run_id") or ""),
                symbol=str(data.get("symbol") or data.get("asset") or ""),
                asset=str(data.get("asset") or data.get("symbol") or ""),
                stake=float(data.get("stake") or 0.0),
                direction=str(data.get("direction") or ""),
                mode=str(data.get("mode") or ""),
                demo=bool(data.get("demo", False)),
                trade_id=str(data.get("trade_id") or ""),
            )
        if action in ("cancel", "cancel_order"):
            return await self.cancel_order(str(data.get("token") or ""))
        if action in ("confirm", "confirm_order"):
            token = str(data.get("token") or "")
            return await self.confirm_order(token, fields=data)
        if action in ("register_open", "adopt_order", "adopt"):
            return await self.register_open(fields=data)
        if action in ("settle", "settle_order"):
            token = self._coerce_token(data)
            return await self.settle_order(token, fields=data)
        if action in ("unresolved", "unresolved_order"):
            token = data.get("token")
            return await self.unresolved_order(
                str(token) if token is not None else None, fields=data
            )
        if action == "halt":
            return await self.halt(
                str(data.get("reason") or "halted"),
                scope=str(data.get("scope") or "account"),
                symbol=data.get("symbol"),
            )
        if action in ("state", "status"):
            symbol = data.get("symbol")
            return await self.state(str(symbol) if symbol else None)
        if action == "snapshot":
            symbol = data.get("symbol")
            return {
                "ok": True,
                "snapshot": await self.snapshot(str(symbol) if symbol else None),
            }
        if action == "journal":
            return await self.journal(
                str(data.get("event") or "event"),
                dict(data.get("payload") or {}),
            )
        if action in ("settle_hypothetical", "hypothetical_settle"):
            return await self.settle_hypothetical(
                str(data.get("symbol") or data.get("asset") or ""),
                data.get("outcome"),
            )
        return {"ok": False, "error": f"unknown coordinator op {op!r}"}

    def _coerce_token(self, data: Mapping[str, Any]) -> str:
        token = data.get("token")
        if token is None:
            # find settles by option_id/trade_id/symbol while holding lock
            # (caller is already in handle before settle_order acquires lock;
            # use a tiny search under lock)
            return self._sync_find_token(data)
        return str(token)

    def _sync_find_token(self, data: Mapping[str, Any]) -> str:
        # The async lock is not held here; search snapshots read-only. This is
        # only a fallback when a caller did not pass the admission token.
        token = data.get("token")
        if token:
            return str(token)
        if data.get("option_id") is not None:
            for key, item in list(self.open_trades.items()):
                if item.get("option_id") is not None and str(item.get("option_id")) == str(data.get("option_id")):
                    return key
        if data.get("trade_id"):
            for key, item in list(self.open_trades.items()):
                if str(item.get("trade_id") or "") == str(data.get("trade_id")):
                    return key
        if data.get("symbol"):
            for key, item in reversed(list(self.open_trades.items())):
                if str(item.get("symbol") or "") == str(data.get("symbol")):
                    return key
        # Fall back to a synthetic token: _settle_locked still updates the
        # martingale/ladder even when no matching open row exists.
        return f"{data.get('run_id') or 'runner'}:{data.get('symbol') or 'unknown'}:unmatched"

    def ingest_legacy_state(self) -> None:
        """Touch persisted policies so existing state files are loaded."""

        try:
            symbols = [
                str(lane.symbol)
                for lane in getattr(self.settings, "lanes", [])
                if not bool(getattr(lane, "collect_only", False))
            ]
            for symbol in symbols:
                self._policy(symbol)
        except Exception:
            LOGGER.exception("coordinator legacy state load failed")


__all__ = ["AccountCoordinator", "normalize_outcome"]
