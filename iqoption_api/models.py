"""Wire-level models returned by the API."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class Balance:
    """One account balance, as reported by ``balance-changed``."""

    id: int
    amount: float
    currency: str = ""
    type: Optional[int] = None

    @property
    def is_demo(self) -> bool:
        """Balance type 4 is the demo account on IQ Option."""

        return self.type == 4

    def describe(self) -> str:
        kind = "demo" if self.is_demo else f"type={self.type}"
        return f"{self.id}  {self.amount:.2f} {self.currency}  ({kind})"


@dataclass(frozen=True)
class Order:
    """A confirmed order, built from the broker's ``option`` frame."""

    option_id: int
    active_id: int
    direction: str
    stake: float
    open_price: float
    expiry: int
    created: int
    expiration_size: int
    payout_percent: Optional[int] = None
    option_type: str = ""
    request_id: Optional[int] = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        payout = (
            f"  payout={self.payout_percent}%" if self.payout_percent is not None else ""
        )
        return (
            f"option {self.option_id}  {self.direction}  {self.active_id}  "
            f"stake={self.stake:g}  open={self.open_price:g}  "
            f"expires={self.expiry}  size={self.expiration_size}s{payout}"
        )


@dataclass(frozen=True)
class Settlement:
    """A closed order, built from ``position-changed``."""

    option_id: int
    result: str
    profit: float
    amount: float
    open_price: float
    expiration_value: Optional[float]
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def won(self) -> bool:
        return self.result.strip().lower() == "win"

    @property
    def lost(self) -> bool:
        # The broker spells it "loose"; accept the common aliases too.
        return self.result.strip().lower() in ("loose", "lose", "lost")

    @property
    def net(self) -> float:
        """Net profit: winnings minus the stake, or the stake lost."""

        if self.won:
            return self.profit - self.amount
        if self.lost:
            return -self.amount
        return 0.0

    def describe(self) -> str:
        return (
            f"option {self.option_id}  {self.result}  "
            f"profit={self.profit:g}  net={self.net:+g}  "
            f"exit={self.expiration_value}"
        )


@dataclass(frozen=True)
class Position:
    """One open position from ``positions-state``."""

    id: str
    active_id: Optional[int]
    direction: str
    open_price: float
    current_price: float
    pnl: float
    expected_profit: float
    expires_in: Optional[int]
    option_id: Optional[int] = None
    instrument_type: str = ""
    user_id: Optional[int] = None

    def describe(self) -> str:
        remaining = f"{self.expires_in}s" if self.expires_in is not None else "?"
        option = f"option={self.option_id}  " if self.option_id is not None else ""
        return (
            f"{option}{self.id[:12]}  {self.direction}  {self.active_id}  "
            f"open={self.open_price:g}  now={self.current_price:g}  "
            f"pnl={self.pnl:+g}  expires_in={remaining}"
        )
