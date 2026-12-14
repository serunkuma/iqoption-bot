"""Safety limits checked immediately before an order is sent."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .errors import CapExceeded, KillSwitch
from .models import Balance

#: Balance type that identifies the demo account.
DEMO_BALANCE_TYPE = 4


@dataclass(frozen=True)
class OrderLimits:
    max_stake: float = 1.0
    max_open_positions: int = 1
    max_trades_per_session: Optional[int] = 10
    kill_switch_path: Optional[Path] = None
    demo_only: bool = True


def check_limits(
    limits: OrderLimits,
    *,
    stake: float,
    open_positions: int,
    trades_this_session: int,
    balance: Balance,
) -> None:
    """Raise when any hard limit is violated."""

    if limits.kill_switch_path is not None and Path(limits.kill_switch_path).exists():
        raise KillSwitch(f"kill switch present: {limits.kill_switch_path}")
    if limits.demo_only and not balance.is_demo:
        raise CapExceeded(
            f"demo_only is set but balance {balance.id} is not demo"
        )
    if stake <= 0:
        raise CapExceeded("stake must be positive")
    if stake > limits.max_stake:
        raise CapExceeded(f"stake {stake:g} exceeds max_stake {limits.max_stake:g}")
    if open_positions >= limits.max_open_positions:
        raise CapExceeded(
            f"{open_positions} open position(s); limit is {limits.max_open_positions}"
        )
    if (
        limits.max_trades_per_session is not None
        and trades_this_session >= limits.max_trades_per_session
    ):
        raise CapExceeded(
            f"{trades_this_session} trades this session; limit is "
            f"{limits.max_trades_per_session}"
        )
