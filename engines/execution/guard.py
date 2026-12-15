"""Execution guard: exposure, payout floor, kill switch, and halt state.

This is the only layer allowed to stop a trade for a safety reason. It does not
judge signal quality, and it does not size. The first demo lane uses one open
trade, a fixed stake, and no session or loss caps unless they are configured.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = "ok"
    details: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "details": {
                name: round(float(value), 6)
                for name, value in self.details.items()
            },
        }


@dataclass(frozen=True)
class ExecutionGuardConfig:
    max_open_trades: int = 1
    demo_only: bool = True
    kill_switch_path: Optional[Path] = None
    cooldown_seconds: float = 0.0
    min_payout_percent: int = 0
    # Disabled by default: the first demo lane has no session or loss caps.
    max_trades_per_session: Optional[int] = None
    max_daily_loss: Optional[float] = None
    min_balance: Optional[float] = None

    def __post_init__(self) -> None:
        if self.max_open_trades < 1:
            raise ValueError("max_open_trades must be at least 1")
        if self.cooldown_seconds < 0:
            raise ValueError("cooldown_seconds must be non-negative")
        if not 0 <= int(self.min_payout_percent) < 100:
            raise ValueError("min_payout_percent must be in [0, 100)")
        if self.max_trades_per_session is not None and self.max_trades_per_session < 1:
            raise ValueError("max_trades_per_session must be positive")
        if self.max_daily_loss is not None and self.max_daily_loss <= 0:
            raise ValueError("max_daily_loss must be positive")
        if self.min_balance is not None and self.min_balance < 0:
            raise ValueError("min_balance must be non-negative")


class ExecutionGuard:
    def __init__(self, config: ExecutionGuardConfig) -> None:
        self.config = config
        self.halted = False
        self.halt_reason: Optional[str] = None
        self.net_pnl = 0.0
        self.settled_trades = 0
        self.consecutive_losses = 0
        self.last_settlement_time: Optional[float] = None

    def halt(self, reason: str) -> None:
        if not self.halted:
            self.halted = True
            self.halt_reason = reason

    def check(
        self,
        *,
        now: float,
        stake: float,
        payout_percent: Optional[int],
        has_open_trade: bool,
        balance: Optional[float] = None,
        demo: bool = True,
    ) -> GuardDecision:
        if self.halted:
            return GuardDecision(False, f"halted:{self.halt_reason or 'unknown'}")
        path = self.config.kill_switch_path
        if path is not None and Path(path).exists():
            return GuardDecision(False, "kill_switch")
        if self.config.demo_only and not demo:
            return GuardDecision(False, "not_demo")
        if has_open_trade:
            return GuardDecision(False, "open_trade")
        if not math.isfinite(float(stake)) or float(stake) <= 0:
            return GuardDecision(False, "invalid_stake")
        if (
            balance is not None
            and math.isfinite(float(balance))
            and float(balance) + 1e-9 < float(stake)
        ):
            return GuardDecision(
                False,
                "balance_below_stake",
                {"balance": float(balance), "stake": float(stake)},
            )
        if (
            payout_percent is None
            or int(payout_percent) < int(self.config.min_payout_percent)
        ):
            return GuardDecision(
                False,
                "payout_below_floor",
                {"payout": float(payout_percent or 0)},
            )
        if (
            self.last_settlement_time is not None
            and float(now) - self.last_settlement_time
            < float(self.config.cooldown_seconds)
        ):
            return GuardDecision(
                False,
                "cooldown",
                {
                    "remaining": float(self.config.cooldown_seconds)
                    - (float(now) - self.last_settlement_time)
                },
            )
        if (
            self.config.max_trades_per_session is not None
            and self.settled_trades >= self.config.max_trades_per_session
        ):
            return GuardDecision(False, "session_trade_cap")
        if (
            self.config.max_daily_loss is not None
            and self.net_pnl <= -float(self.config.max_daily_loss)
        ):
            return GuardDecision(False, "daily_loss_limit")
        if (
            self.config.min_balance is not None
            and balance is not None
            and float(balance) < float(self.config.min_balance)
        ):
            return GuardDecision(False, "balance_floor")
        return GuardDecision(True, "ok")

    def on_order_accepted(self) -> None:
        return None

    def on_settlement(self, profit: float, *, at: float) -> None:
        try:
            value = float(profit)
        except (TypeError, ValueError):
            value = 0.0
        self.net_pnl += value
        self.settled_trades += 1
        self.last_settlement_time = float(at)
        if value < 0:
            self.consecutive_losses += 1
        elif value > 0:
            self.consecutive_losses = 0
        # A draw (0) is neither a win nor a loss; keep the streak unchanged.

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "max_open_trades": self.config.max_open_trades,
            "demo_only": self.config.demo_only,
            "kill_switch_path": (
                str(self.config.kill_switch_path)
                if self.config.kill_switch_path is not None
                else None
            ),
            "cooldown_seconds": self.config.cooldown_seconds,
            "min_payout_percent": int(self.config.min_payout_percent),
            "max_trades_per_session": self.config.max_trades_per_session,
            "max_daily_loss": self.config.max_daily_loss,
            "min_balance": self.config.min_balance,
            "net_pnl": round(self.net_pnl, 6),
            "settled_trades": self.settled_trades,
            "consecutive_losses": self.consecutive_losses,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
        }


__all__ = [
    "ExecutionGuard",
    "ExecutionGuardConfig",
    "GuardDecision",
]
