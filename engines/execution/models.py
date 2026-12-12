"""Paper trade and settlement records."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class PaperTrade:
    trade_id: str
    asset: str
    direction: str
    signal_entry_price: float
    entry_price: float
    entry_time: float
    expiry_time: float
    stake: float
    payout: float
    status: str = "open"
    exit_price: Optional[float] = None
    settlement_time: Optional[float] = None
    late_seconds: float = 0.0
    outcome: Optional[str] = None
    profit: Optional[float] = None
    settlement_source: Optional[str] = None
    signal_context: Dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "asset": self.asset,
            "direction": self.direction,
            "signal_entry_price": self.signal_entry_price,
            "entry_price": self.entry_price,
            "entry_time": self.entry_time,
            "expiry_time": self.expiry_time,
            "stake": self.stake,
            "payout": self.payout,
            "status": self.status,
            "exit_price": self.exit_price,
            "settlement_time": self.settlement_time,
            "late_seconds": self.late_seconds,
            "outcome": self.outcome,
            "profit": self.profit,
            "settlement_source": self.settlement_source,
            "signal_context": self.signal_context,
        }


@dataclass(frozen=True)
class Settlement:
    settled: bool
    trade: Optional[PaperTrade] = None
    reason: str = ""
