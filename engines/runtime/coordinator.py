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
    MartingaleStateStore,
    build_stake_policy,
    martingale_state_account_prefix,
    martingale_state_key,
    martingale_state_path,
)
from engines.runtime.session import broker_journal_path
from iqoption_api.journal import OrderJournal

LOGGER = logging.getLogger("iqoption_bot.coordinator")

MAX_SETTLED_MEMORY = 2048

KIND_LADDER = "ladder"
KIND_CONCURRENT_ONE_OFF = "concurrent_one_off"
KIND_CAUTIOUS_ONE_OFF = "cautious_one_off"
KIND_ADOPTED = "adopted"
KIND_STANDARD = "standard"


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
        self.configured_max_open_trades = int(configured)
        self.martingale = settings.execution.martingale
        self.martingale_enabled = bool(self.martingale.enabled)
        self.martingale_scope = str(getattr(self.martingale, "scope", "lane") or "lane").lower()
        self.max_concurrent_trades = max(
            1, int(getattr(self.martingale, "max_concurrent_trades", 3) or 3)
        )
        account_max_open = int(configured)
        if self.martingale_enabled and self.martingale_scope == "account":
            account_max_open = min(account_max_open, self.max_concurrent_trades)
        self.max_open_trades = account_max_open
        self.max_open_per_asset = max(
            1, int(getattr(settings.execution, "max_open_trades_per_asset", 1) or 1)
        )
        self.open_trades: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.pending_orders: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self.settled_tokens: "OrderedDict[str, float]" = OrderedDict()
        self.lane_halts: Dict[str, str] = {}
        self.lane_halt_info: Dict[str, Dict[str, Any]] = {}
        self.active_run_id: Optional[str] = None
        self.halt_scope: Optional[str] = None
        self.halt_source: Optional[str] = None
        self.halted_by_run_id: Optional[str] = None
        self.halted_at: Optional[float] = None
        self.policies: Dict[str, Any] = {}
        self._sequence = 0
        self.account_anchor: Optional[Dict[str, Any]] = None
        self.lane_anchors: Dict[str, Dict[str, Any]] = {}
        self.account_generation = 1
        self.lane_generations: Dict[str, int] = {}
        self.ledger = (
            LiveDayLedger(
                settings.execution.live_ledger_root,
                stake=float(settings.execution.stake),
            )
            if self.mode == "live"
            else None
        )
        self.journal_path = broker_journal_path(settings)
        account_label = self.account or self.account_kind or self.mode
        self.ladder_journal_path = (
            Path(settings.storage.data_root) / "trade" / f"{account_label}-martingale.jsonl"
        )
        self.on_change: Optional[Callable[[], None]] = None
        self.kill_paths: list[Path] = []
        kill = getattr(settings.execution, "kill_switch_path", None)
        if kill:
            self.kill_paths.append(Path(kill))
        global_kill = getattr(settings, "global_kill_switch_path", None)
        if global_kill and Path(global_kill) not in self.kill_paths:
            self.kill_paths.append(Path(global_kill))
        # Never resume a martingale level from a previous run: clear all
        # persisted account/lane ladder keys on daemon startup.
        self._reset_persisted_ladders("startup_reset")

    # -- helpers -----------------------------------------------------------

    def _ladder_journal(self, event: str, **fields: Any) -> None:
        record = {
            "t": _now_iso(),
            "account": self.account,
            "event": str(event),
            **dict(fields),
        }
        try:
            path = self.ladder_journal_path
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, default=str, sort_keys=True) + "\n")
                handle.flush()
        except Exception:
            LOGGER.exception("ladder journal append failed")

    def _reset_persisted_ladders(self, reason: str) -> list[str]:
        try:
            store = MartingaleStateStore(martingale_state_path(self.settings))
            prefix = martingale_state_account_prefix(self.settings)
            states = store.snapshot()
        except Exception:
            LOGGER.exception("martingale state startup read failed")
            return []
        cleared: list[str] = []
        for key in sorted(states):
            if isinstance(key, str) and key.startswith(prefix):
                try:
                    if store.reset(key):
                        cleared.append(key)
                except Exception:
                    LOGGER.exception("martingale state reset failed for %s", key)
        self.account_anchor = None
        self.lane_anchors.clear()
        self.policies.clear()
        self.lane_halts.clear()
        self.lane_halt_info.clear()
        self.account_generation += 1
        for symbol in list(self.lane_generations):
            self.lane_generations[symbol] = self.lane_generations.get(symbol, 1) + 1
        self._ladder_journal(
            "ladder_reset",
            reason=reason,
            scope=self.martingale_scope,
            cleared_keys=cleared,
            generation=self.account_generation,
        )
        return cleared

    def _account_anchor_locked(self) -> Optional[Dict[str, Any]]:
        anchor = self.account_anchor
        if not anchor:
            return None
        token = str(anchor.get("token") or "")
        if token in self.pending_orders or token in self.open_trades:
            return anchor
        self.account_anchor = None
        return None

    def _lane_anchor_locked(self, symbol: str) -> Optional[Dict[str, Any]]:
        anchor = self.lane_anchors.get(symbol)
        if not anchor:
            return None
        token = str(anchor.get("token") or "")
        if token in self.pending_orders or token in self.open_trades:
            return anchor
        self.lane_anchors.pop(symbol, None)
        return None

    def _lane_generation_locked(self, symbol: str) -> int:
        return int(self.lane_generations.get(symbol, 1))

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

    def _mark_account_halt_locked(
        self,
        reason: Any,
        *,
        source: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> None:
        label = str(reason or "halted")
        was_halted = bool(self.guard.halted)
        previous_reason = self.guard.halt_reason
        self.guard.halt(label)
        if (
            not was_halted
            or previous_reason != self.guard.halt_reason
            or self.halt_source is None
        ):
            self.halt_scope = "account"
            self.halt_source = str(source or "coordinator")
            self.halted_by_run_id = (
                str(run_id) if run_id is not None else self.active_run_id
            )
            self.halted_at = time.time()

    def _mark_lane_halt_locked(
        self,
        symbol: Any,
        reason: Any,
        *,
        source: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> None:
        name = str(symbol or "")
        label = str(reason or "halted")
        self.lane_halts[name] = label
        self.lane_halt_info[name] = {
            "scope": "lane",
            "symbol": name,
            "reason": label,
            "source": str(source or "coordinator"),
            "run_id": (
                str(run_id) if run_id is not None else self.active_run_id
            ),
            "at": time.time(),
        }

    def _check_kill_locked(self) -> Optional[str]:
        path = self._kill_switch_present()
        if path is not None:
            self._mark_account_halt_locked(
                "kill_switch",
                source="kill_switch",
                run_id=self.active_run_id,
            )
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
        halt_source: Optional[str] = None
        halted_by_run_id: Optional[str] = None
        halted_at: Optional[float] = None
        if account_halted:
            reason = self.guard.halt_reason or ("kill_switch" if kill_path else "halted")
            scope = "account"
            halt_source = self.halt_source or (
                "kill_switch" if kill_path else "coordinator"
            )
            halted_by_run_id = self.halted_by_run_id
            halted_at = self.halted_at
        elif lane_halt:
            reason = lane_halt
            scope = "lane"
            info = self.lane_halt_info.get(symbol) or {}
            halt_source = info.get("source") or "coordinator"
            halted_by_run_id = info.get("run_id")
            halted_at = info.get("at")
        elif bool(getattr(policy, "halted", False)):
            reason = getattr(policy, "halt_reason", None) or "martingale_bust_halted"
            scope = str(getattr(policy, "halt_scope", "lane") or "lane")
            halt_source = "martingale_policy"
            halted_by_run_id = self.active_run_id
            halted_at = None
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
            "halt_source": halt_source,
            "halted_by_run_id": halted_by_run_id,
            "halted_at": halted_at,
            "kill_switch": bool(kill_path),
            "state_key": self._policy_key(symbol),
            "martingale_scope": self.martingale_scope,
            "max_concurrent_trades": self.max_concurrent_trades,
            "generation": (
                self._lane_generation_locked(symbol)
                if self.martingale_scope == "lane"
                else self.account_generation
            ),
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
            "configured_max_open_trades": self.configured_max_open_trades,
            "max_concurrent_trades": self.max_concurrent_trades,
            "max_open_trades_per_asset": self.max_open_per_asset,
            "martingale_scope": self.martingale_scope,
            "martingale_enabled": self.martingale_enabled,
            "account_generation": self.account_generation,
            "account_anchor": self._account_anchor_locked(),
            "lane_anchors": {
                name: anchor
                for name, anchor in list(self.lane_anchors.items())
                if self._lane_anchor_locked(name) is not None
            },
            "open_trades": len(self.open_trades),
            "pending_orders": len(self.pending_orders),
            "open_by_symbol": open_by_symbol,
            "pending_by_symbol": pending_by_symbol,
            "lane_halts": dict(self.lane_halts),
            "lane_halt_info": {
                name: dict(info) for name, info in self.lane_halt_info.items()
            },
            "halts": self.guard.to_dict(),
            "halted": bool(self.guard.halted),
            "halt_reason": self.guard.halt_reason,
            "halt_scope": self.halt_scope if self.guard.halted else None,
            "halt_source": self.halt_source if self.guard.halted else None,
            "halted_by_run_id": self.halted_by_run_id if self.guard.halted else None,
            "halted_at": self.halted_at if self.guard.halted else None,
            "active_run_id": self.active_run_id,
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
        cautious: bool = False,
        condition_action: str = "",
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
        cautious_flag = bool(cautious) or (
            str(condition_action or "").strip().lower() == "cautious"
        )
        base_stake = float(self.settings.execution.stake)
        effective_stake = float(stake) if stake else base_stake
        effective_level = 1
        kind = KIND_STANDARD
        one_off = False
        ladder_eligible = False
        reason = "ok"
        generation = 1
        anchor_to_set: Optional[Dict[str, Any]] = None
        if self.martingale_enabled:
            if cautious_flag:
                kind = KIND_CAUTIOUS_ONE_OFF
                one_off = True
                ladder_eligible = False
                effective_stake = base_stake
                effective_level = 1
                generation = (
                    self._lane_generation_locked(symbol)
                    if self.martingale_scope == "lane"
                    else self.account_generation
                )
                reason = "condition_cautious_fixed"
            elif self.martingale_scope == "account":
                anchor = self._account_anchor_locked()
                if anchor is None:
                    kind = KIND_LADDER
                    policy = self._policy(symbol)
                    effective_level = int(getattr(policy, "current_level", 1) or 1)
                    effective_stake = float(policy.current_amount())
                    ladder_eligible = True
                    generation = self.account_generation
                    reason = f"martingale_level_{effective_level}"
                else:
                    kind = KIND_CONCURRENT_ONE_OFF
                    one_off = True
                    ladder_eligible = False
                    effective_stake = base_stake
                    effective_level = 1
                    generation = self.account_generation
                    reason = "concurrent_one_off"
            else:
                anchor = self._lane_anchor_locked(symbol)
                generation = self._lane_generation_locked(symbol)
                if anchor is None:
                    kind = KIND_LADDER
                    policy = self._policy(symbol)
                    effective_level = int(getattr(policy, "current_level", 1) or 1)
                    effective_stake = float(policy.current_amount())
                    ladder_eligible = True
                    reason = f"martingale_level_{effective_level}"
                else:
                    # Per-asset cap normally prevents this, but treat any
                    # unexpected same-lane overlap as a safe one-off.
                    kind = KIND_CONCURRENT_ONE_OFF
                    one_off = True
                    ladder_eligible = False
                    effective_stake = base_stake
                    effective_level = 1
                    reason = "concurrent_one_off"
        self._sequence += 1
        token = f"{run_id or 'runner'}:{symbol}:{self._sequence}"
        info: Dict[str, Any] = {
            "token": token,
            "run_id": str(run_id or ""),
            "symbol": symbol,
            "asset": str(asset or symbol),
            "stake": float(effective_stake),
            "level": int(effective_level),
            "kind": kind,
            "one_off": bool(one_off),
            "ladder_eligible": bool(ladder_eligible),
            "generation": int(generation),
            "cautious": bool(cautious_flag),
            "condition_action": str(condition_action or ""),
            "direction": str(direction or ""),
            "mode": str(mode or self.mode),
            "demo": bool(demo),
            "trade_id": str(trade_id or ""),
            "admitted_at": time.time(),
        }
        self.pending_orders[token] = info
        if kind == KIND_LADDER:
            anchor_to_set = {
                "token": token,
                "run_id": info["run_id"],
                "symbol": symbol,
                "asset": info["asset"],
                "kind": kind,
                "level": int(effective_level),
                "stake": float(effective_stake),
                "generation": int(generation),
                "direction": info["direction"],
                "admitted_at": info["admitted_at"],
            }
            if self.martingale_scope == "account":
                self.account_anchor = anchor_to_set
            else:
                self.lane_anchors[symbol] = anchor_to_set
        self._ladder_journal(
            "ladder_admit",
            token=token,
            symbol=symbol,
            asset=info["asset"],
            kind=kind,
            one_off=bool(one_off),
            ladder_eligible=bool(ladder_eligible),
            stake=float(effective_stake),
            level=int(effective_level),
            generation=int(generation),
            reason=reason,
            anchor_token=token if kind == KIND_LADDER else None,
            mode=str(mode or self.mode),
        )
        risk = self._risk_state_locked(symbol)
        return {
            "ok": True,
            "allowed": True,
            "token": token,
            "reason": reason,
            "stake": float(effective_stake),
            "level": int(effective_level),
            "kind": kind,
            "one_off": bool(one_off),
            "ladder_eligible": bool(ladder_eligible),
            "generation": int(generation),
            "risk": risk,
            "state": risk,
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
        self._ladder_journal(
            "ladder_confirm",
            token=token,
            symbol=symbol,
            kind=info.get("kind"),
            level=info.get("level"),
            stake=info.get("stake"),
            generation=info.get("generation"),
            trade_id=info.get("trade_id"),
        )
        risk = self._risk_state_locked(symbol)
        return {
            "ok": True,
            "token": token,
            "open_trades": len(self.open_trades),
            "kind": info.get("kind"),
            "level": info.get("level"),
            "stake": info.get("stake"),
            "one_off": info.get("one_off"),
            "ladder_eligible": info.get("ladder_eligible"),
            "generation": info.get("generation"),
            "risk": risk,
            "state": risk,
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
            "kind": KIND_ADOPTED,
            "one_off": True,
            "ladder_eligible": False,
            "generation": self.account_generation,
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
        info = dict(pending or {})
        cleared_anchor = False
        if self.account_anchor and str(self.account_anchor.get("token") or "") == str(token):
            self.account_anchor = None
            cleared_anchor = True
        if symbol and self.lane_anchors.get(symbol) and str(self.lane_anchors[symbol].get("token") or "") == str(token):
            self.lane_anchors.pop(symbol, None)
            cleared_anchor = True
        self._ladder_journal(
            "ladder_cancel",
            token=str(token),
            symbol=symbol,
            kind=info.get("kind"),
            cleared_anchor=cleared_anchor,
        )
        return {
            "ok": True,
            "cancelled": bool(pending),
            "token": str(token),
            "kind": info.get("kind"),
            "cleared_anchor": cleared_anchor,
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
        pending_info = self.pending_orders.pop(token_text, None)
        info = dict(open_info or pending_info or {})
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
            stake = float(
                fields.get("stake")
                or info.get("stake")
                or self.settings.execution.stake
            )
        except (TypeError, ValueError):
            stake = float(self.settings.execution.stake)
        trade_id = str(fields.get("trade_id") or info.get("trade_id") or token_text)
        option_id = (
            fields.get("option_id")
            if fields.get("option_id") is not None
            else info.get("option_id")
        )
        try:
            at = float(fields.get("at") or time.time())
        except (TypeError, ValueError):
            at = time.time()
        kind = str(info.get("kind") or KIND_STANDARD)
        one_off = bool(info.get("one_off", False))
        ladder_eligible = bool(
            info.get("ladder_eligible", kind == KIND_LADDER)
        )
        token_generation = int(info.get("generation", 1) or 1)
        policy_outcome = "unchanged"
        ladder_effect = "ignored_not_ladder"
        applied_to_ladder = False
        anchor_token = None
        if self.martingale_enabled:
            scope_account = self.martingale_scope == "account"
            # The anchor token is popped from open/pending just above; compare
            # against the stored anchor directly instead of pruning it first.
            anchor = (
                self.account_anchor
                if scope_account
                else self.lane_anchors.get(symbol)
            )
            anchor_token = str((anchor or {}).get("token") or "") or None
            matches_anchor = bool(
                anchor
                and anchor_token == token_text
                and int(anchor.get("generation", 1) or 1) == token_generation
            )
            if ladder_eligible and kind == KIND_LADDER and matches_anchor:
                applied_to_ladder = True
            elif kind == KIND_CAUTIOUS_ONE_OFF:
                ladder_effect = "ignored_cautious_one_off"
            elif kind == KIND_CONCURRENT_ONE_OFF:
                ladder_effect = "ignored_concurrent_one_off"
            elif kind == KIND_ADOPTED:
                ladder_effect = "ignored_adopted"
            elif kind == KIND_LADDER and anchor is not None:
                ladder_effect = "ignored_stale_generation"
            elif kind == KIND_LADDER:
                ladder_effect = "ignored_not_anchor"
            if scope_account and self.account_anchor and str(self.account_anchor.get("token") or "") == token_text:
                self.account_anchor = None
            if (not scope_account) and self.lane_anchors.get(symbol) and str(self.lane_anchors[symbol].get("token") or "") == token_text:
                self.lane_anchors.pop(symbol, None)
        policy = self._policy(symbol)
        level_before = int(getattr(policy, "current_level", 1) or 1)
        if applied_to_ladder:
            try:
                if outcome in ("win", "loss", "draw"):
                    policy_outcome = str(policy.on_settlement(outcome))
                else:
                    policy_outcome = "unchanged"
            except Exception:
                LOGGER.exception("coordinator martingale settlement failed for %s", symbol)
            ladder_effect = policy_outcome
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
                    self._mark_account_halt_locked(
                        reason,
                        source="martingale_bust",
                        run_id=self.active_run_id,
                    )
                else:
                    self._mark_lane_halt_locked(
                        symbol,
                        reason,
                        source="martingale_bust",
                        run_id=self.active_run_id,
                    )
        level_after = int(getattr(policy, "current_level", 1) or 1)
        self.guard.on_settlement(profit, at=at)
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
        if self.martingale_enabled:
            self._ladder_journal(
                "ladder_settle_applied" if applied_to_ladder else "ladder_settle_ignored",
                token=token_text,
                symbol=symbol,
                asset=asset_name,
                kind=kind,
                one_off=one_off,
                ladder_eligible=ladder_eligible,
                outcome=outcome,
                profit=profit,
                stake=stake,
                level_before=level_before,
                level_after=level_after,
                policy_outcome=policy_outcome,
                ladder_effect=ladder_effect,
                generation=token_generation,
                anchor_token=anchor_token,
                trade_id=trade_id,
            )
        risk = self._risk_state_locked(symbol)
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
            "ladder_effect": ladder_effect,
            "ladder_kind": kind,
            "one_off": one_off,
            "ladder_eligible": ladder_eligible,
            "level_before": level_before,
            "level_after": level_after,
            "generation": token_generation,
            "halt_scope": str(getattr(policy, "halt_scope", "lane") or "lane"),
            "risk": risk,
            "state": risk,
            "account_halted": bool(self.guard.halted),
            "account_halt_reason": self.guard.halt_reason,
            "open_trades": len(self.open_trades),
        }

    def _halt_locked(
        self,
        reason: str,
        scope: str = "account",
        symbol: Optional[str] = None,
        *,
        source: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        label = str(reason or "halted")
        scope_label = str(scope or "account").lower()
        if scope_label == "lane" and symbol:
            self._mark_lane_halt_locked(
                str(symbol),
                label,
                source=source,
                run_id=run_id,
            )
        else:
            self._mark_account_halt_locked(
                label,
                source=source,
                run_id=run_id,
            )
        return {
            "ok": True,
            "halted": bool(self.guard.halted),
            "halt_reason": self.guard.halt_reason,
            "halt_scope": self.halt_scope if self.guard.halted else None,
            "halt_source": self.halt_source if self.guard.halted else None,
            "halted_by_run_id": self.halted_by_run_id if self.guard.halted else None,
            "halted_at": self.halted_at if self.guard.halted else None,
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
        cautious: bool = False,
        condition_action: str = "",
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
                cautious=cautious,
                condition_action=condition_action,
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
            if found is not None:
                if self.account_anchor and str(self.account_anchor.get("token") or "") == str(found):
                    self.account_anchor = None
                for name, anchor in list(self.lane_anchors.items()):
                    if str(anchor.get("token") or "") == str(found):
                        self.lane_anchors.pop(name, None)
                self._ladder_journal(
                    "ladder_unresolved",
                    token=str(found),
                    symbol=str((removed or {}).get("symbol") or fields.get("symbol") or ""),
                    kind=(removed or {}).get("kind"),
                    reason=str(fields.get("reason") or "unresolved"),
                )
            symbol = str(fields.get("symbol") or (removed or {}).get("symbol") or "")
            if fields.get("halt"):
                self._mark_account_halt_locked(
                    str(fields.get("reason") or "unresolved"),
                    source=str(fields.get("source") or "unresolved_order"),
                    run_id=fields.get("run_id") or self.active_run_id,
                )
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
        source: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        async with self.lock:
            result = self._halt_locked(
                reason,
                scope=scope,
                symbol=symbol,
                source=source,
                run_id=run_id,
            )
            self._notify()
            return result

    async def reset_ladder(
        self, reason: str = "graceful_shutdown"
    ) -> Dict[str, Any]:
        async with self.lock:
            cleared = self._reset_persisted_ladders(str(reason or "graceful_shutdown"))
            result = {
                "ok": True,
                "reason": str(reason or "graceful_shutdown"),
                "reset": cleared,
                "snapshot": self.snapshot_locked(None),
            }
            self._notify()
            return result

    async def start_run(
        self,
        *,
        run_id: str,
        other_active_runs: Optional[Any] = None,
        reason: str = "startup_reset",
    ) -> Dict[str, Any]:
        """Bind a new runner run to the coordinator and clear stale prior halts."""

        async with self.lock:
            incoming = str(run_id or "").strip()
            others = sorted(
                {
                    str(item)
                    for item in (other_active_runs or ())
                    if str(item) and str(item) != incoming
                }
            )
            previous_active = self.active_run_id
            previous_halt = bool(self.guard.halted)
            previous_reason = self.guard.halt_reason
            previous_halt_run = self.halted_by_run_id
            previous_halt_scope = self.halt_scope
            previous_halt_source = self.halt_source
            previous_lane_halts = dict(self.lane_halts)
            refused: Optional[str] = None
            cleared = False
            if incoming and previous_active and previous_active == incoming:
                refused = "run_already_active"
            elif self.open_trades or self.pending_orders:
                refused = "coordinator_has_open_orders"
            elif others:
                refused = "other_active_runners"
            else:
                cleared = bool(
                    previous_halt
                    or previous_lane_halts
                    or previous_reason
                )
                self.guard.halted = False
                self.guard.halt_reason = None
                self.guard.net_pnl = 0.0
                self.guard.settled_trades = 0
                self.guard.consecutive_losses = 0
                self.guard.last_settlement_time = None
                self.lane_halts.clear()
                self.lane_halt_info.clear()
                self.halt_scope = None
                self.halt_source = None
                self.halted_by_run_id = None
                self.halted_at = None
                self.active_run_id = incoming or None
                # A kill switch file is an explicit operator block, not stale
                # run state: re-check it immediately after the new-run reset.
                self._check_kill_locked()
            if cleared:
                LOGGER.info(
                    "coordinator run start cleared prior halt: account=%s "
                    "run_id=%s reason=%s previous_reason=%s previous_run=%s",
                    self.account,
                    incoming,
                    reason,
                    previous_reason,
                    previous_halt_run,
                )
            elif refused:
                LOGGER.info(
                    "coordinator run start did not clear halts: account=%s "
                    "run_id=%s reason=%s refused=%s",
                    self.account,
                    incoming,
                    reason,
                    refused,
                )
            result = {
                "ok": True,
                "run_id": incoming,
                "reason": str(reason or "startup_reset"),
                "cleared": bool(cleared),
                "refused": refused,
                "previous_halt": previous_halt,
                "previous_halt_reason": previous_reason,
                "previous_halt_scope": previous_halt_scope,
                "previous_halt_source": previous_halt_source,
                "previous_halted_by_run_id": previous_halt_run,
                "previous_lane_halts": previous_lane_halts,
                "other_active_runs": others,
                "active_run_id": self.active_run_id,
                "halted": bool(self.guard.halted),
                "halt_reason": self.guard.halt_reason,
                "halt_scope": self.halt_scope if self.guard.halted else None,
                "halt_source": self.halt_source if self.guard.halted else None,
                "halted_by_run_id": (
                    self.halted_by_run_id if self.guard.halted else None
                ),
                "halted_at": self.halted_at if self.guard.halted else None,
            }
            self._notify()
            return result

    async def reconfigure(self, settings: Any) -> Dict[str, Any]:
        """Adopt a newer settings snapshot when the account is flat.

        The bridge daemon is long-lived and can remain running while a runner
        reloads edited settings (for example switching martingale off for
        dynamic sizing).  Without this, the coordinator would keep quoting the
        old ladder stake and can override a runner's local risk decision.
        Refuse to change risk configuration while orders are open or pending.
        """

        async with self.lock:
            if self.open_trades or self.pending_orders:
                return {
                    "ok": False,
                    "error": "coordinator_has_open_orders",
                    "open_trades": len(self.open_trades),
                    "pending_orders": len(self.pending_orders),
                }
            incoming_account = str(getattr(settings, "account_name", "") or "")
            if incoming_account and self.account and incoming_account != self.account:
                return {
                    "ok": False,
                    "error": (
                        f"coordinator_account_mismatch:{incoming_account}!={self.account}"
                    ),
                }
            old_guard = self.guard
            old_gen = self.account_generation
            self.settings = settings
            self.account = incoming_account or self.account
            self.mode = str(getattr(settings, "mode", self.mode) or self.mode)
            self.account_kind = str(
                getattr(settings, "account_kind", self.account_kind)
                or self.account_kind
            )
            guard_settings = settings
            if int(getattr(settings.execution, "max_open_trades", 0) or 0) < 1:
                guard_settings = replace(
                    settings,
                    execution=replace(settings.execution, max_open_trades=1),
                )
            self.guard = build_guard(guard_settings)
            self.guard.halted = old_guard.halted
            self.guard.halt_reason = old_guard.halt_reason
            self.guard.net_pnl = old_guard.net_pnl
            self.guard.settled_trades = old_guard.settled_trades
            self.guard.consecutive_losses = old_guard.consecutive_losses
            self.guard.last_settlement_time = old_guard.last_settlement_time
            configured = getattr(settings, "configured_max_open_trades", None)
            if configured is None:
                configured = getattr(settings.execution, "max_open_trades", 1)
            self.configured_max_open_trades = int(configured)
            self.martingale = settings.execution.martingale
            self.martingale_enabled = bool(self.martingale.enabled)
            self.martingale_scope = str(
                getattr(self.martingale, "scope", "lane") or "lane"
            ).lower()
            self.max_concurrent_trades = max(
                1,
                int(getattr(self.martingale, "max_concurrent_trades", 3) or 3),
            )
            account_max_open = int(self.configured_max_open_trades)
            if self.martingale_enabled and self.martingale_scope == "account":
                account_max_open = min(account_max_open, self.max_concurrent_trades)
            self.max_open_trades = account_max_open
            self.max_open_per_asset = max(
                1,
                int(getattr(settings.execution, "max_open_trades_per_asset", 1) or 1),
            )
            self.kill_paths = []
            kill = getattr(settings.execution, "kill_switch_path", None)
            if kill:
                self.kill_paths.append(Path(kill))
            global_kill = getattr(settings, "global_kill_switch_path", None)
            if global_kill and Path(global_kill) not in self.kill_paths:
                self.kill_paths.append(Path(global_kill))
            self.journal_path = broker_journal_path(settings)
            account_label = self.account or self.account_kind or self.mode
            self.ladder_journal_path = (
                Path(settings.storage.data_root)
                / "trade"
                / f"{account_label}-martingale.jsonl"
            )
            self.policies.clear()
            self.account_anchor = None
            self.lane_anchors.clear()
            self._reset_persisted_ladders("settings_reconfigured")
            if self.account_generation <= old_gen:
                self.account_generation = old_gen + 1
            result = {
                "ok": True,
                "reconfigured": True,
                "account": self.account,
                "settings_hash": (
                    str(settings.settings_hash())
                    if callable(getattr(settings, "settings_hash", None))
                    else ""
                ),
                "account_settings_hash": (
                    str(settings.account_settings_hash())
                    if callable(getattr(settings, "account_settings_hash", None))
                    else ""
                ),
                "stake_mode": str(
                    getattr(settings.execution, "stake_mode", "fixed") or "fixed"
                ),
                "martingale_enabled": self.martingale_enabled,
                "martingale_scope": self.martingale_scope,
                "max_open_trades": self.max_open_trades,
                "snapshot": self.snapshot_locked(None),
            }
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
                    self._mark_account_halt_locked(
                        reason,
                        source="martingale_bust",
                        run_id=self.active_run_id,
                    )
                else:
                    self._mark_lane_halt_locked(
                        name,
                        reason,
                        source="martingale_bust",
                        run_id=self.active_run_id,
                    )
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
                cautious=bool(data.get("cautious", False)),
                condition_action=str(data.get("condition_action") or ""),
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
                source=data.get("source"),
                run_id=data.get("run_id"),
            )
        if action in ("reset_ladder", "reset_martingale"):
            return await self.reset_ladder(
                str(data.get("reason") or "graceful_shutdown")
            )
        if action in ("start_run", "reset_run_state", "run_started"):
            return await self.start_run(
                run_id=str(
                    data.get("run_id") or (runner or {}).get("run_id") or ""
                ),
                other_active_runs=data.get("other_active_runs") or (),
                reason=str(data.get("reason") or "startup_reset"),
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
