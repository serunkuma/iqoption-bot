"""Account-wide exposure shared by every asset lane.

One ``Portfolio`` per process. Each lane keeps its own open-trade slot, but the
limits that protect the account live here:

* the ``ExecutionGuard`` (kill switch, payout floor, cooldown, halt state) is a
  single object, so a halt caused by one lane stops all of them;
* ``execution.max_open_trades`` is the account-wide cap and
  ``execution.max_open_trades_per_asset`` the per-asset cap, so five lanes can
  each hold one position and nothing can hold two;
* the live day ledger is written once, with a per-asset breakdown.

The portfolio is bookkeeping plus refusal. It never sizes a trade and never
contacts the broker.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from engines.execution.guard import (
    ExecutionGuard,
    ExecutionGuardConfig,
    GuardDecision,
)
from engines.execution.models import TradeRecord
from settings import Settings

LOGGER = logging.getLogger("iqoption_bot.portfolio")


def build_guard(settings: Settings) -> ExecutionGuard:
    """The one guard for the whole account."""

    return ExecutionGuard(
        ExecutionGuardConfig(
            max_open_trades=settings.execution.max_open_trades,
            demo_only=settings.execution.demo_only,
            kill_switch_path=settings.execution.kill_switch_path,
            cooldown_seconds=settings.execution.cooldown_seconds,
            min_payout_percent=int(settings.execution.min_payout),
            # Solvency floor only: never send an order the balance cannot
            # cover. This is not a loss cap.
            min_balance=(
                None if settings.mode != "live" else float(settings.execution.stake)
            ),
        )
    )


class Portfolio:
    """Open trades per asset, plus the guard that refuses new ones."""

    def __init__(
        self,
        settings: Settings,
        *,
        guard: Optional[ExecutionGuard] = None,
        live_ledger: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.guard = guard or build_guard(settings)
        self.live_ledger = live_ledger
        self.max_open_trades = int(settings.execution.max_open_trades)
        self.max_per_asset = int(
            getattr(settings.execution, "max_open_trades_per_asset", 1)
        )
        self._open: Dict[str, list[TradeRecord]] = {}

    # -- exposure ----------------------------------------------------------

    def open_on(self, symbol: str) -> list[TradeRecord]:
        return list(self._open.get(symbol, ()))

    def has_open(self, symbol: str) -> bool:
        return bool(self._open.get(symbol))

    def count(self) -> int:
        return sum(len(trades) for trades in self._open.values())

    def can_open(self, symbol: str) -> GuardDecision:
        """Refuse a trade this lane may not hold, before the broker is asked."""

        on_asset = len(self._open.get(symbol, ()))
        if on_asset >= self.max_per_asset:
            return GuardDecision(
                False,
                "open_trade",
                {"asset_open": float(on_asset)},
            )
        if self.count() >= self.max_open_trades:
            return GuardDecision(
                False,
                "account_open_trade",
                {"open": float(self.count())},
            )
        return GuardDecision(True, "ok")

    def claim(self, symbol: str, trade: TradeRecord) -> None:
        self._open.setdefault(symbol, []).append(trade)

    def release(self, symbol: str) -> None:
        trades = self._open.get(symbol)
        if not trades:
            return
        trades.pop(0)
        if not trades:
            self._open.pop(symbol, None)

    # -- reporting ---------------------------------------------------------

    def status(self) -> dict[str, Any]:
        return {
            "open_trades": self.count(),
            "max_open_trades": self.max_open_trades,
            "max_open_trades_per_asset": self.max_per_asset,
            "open_assets": sorted(
                symbol for symbol, trades in self._open.items() if trades
            ),
            "guard": self.guard.to_dict(),
        }


__all__ = ["Portfolio", "build_guard"]
