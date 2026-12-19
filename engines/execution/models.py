"""Trade and settlement records shared by the paper and broker lanes."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class TradeRecord:
    """One trade, whether locally simulated or placed on the demo account."""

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
    # Broker-lane fields. ``mode`` is "paper" or "demo".
    mode: str = "paper"
    broker_request_id: Optional[int] = None
    broker_option_id: Optional[int] = None
    broker_created: Optional[int] = None
    broker_expiry: Optional[int] = None
    payout_percent: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict)
    martingale_level: int = 1
    signal_timestamp: Optional[float] = None
    broker_created_ms: Optional[int] = None
    broker_accepted_at: Optional[float] = None
    fill_latency_seconds: Optional[float] = None

    def to_row(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "mode": self.mode,
            "asset": self.asset,
            "direction": self.direction,
            "signal_entry_price": self.signal_entry_price,
            "entry_price": self.entry_price,
            "entry_time": self.entry_time,
            "signal_timestamp": self.signal_timestamp,
            "broker_created_ms": self.broker_created_ms,
            "broker_accepted_at": self.broker_accepted_at,
            "fill_latency_seconds": self.fill_latency_seconds,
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
            "broker_request_id": self.broker_request_id,
            "broker_option_id": self.broker_option_id,
            "broker_created": self.broker_created,
            "broker_expiry": self.broker_expiry,
            "payout_percent": self.payout_percent,
            "raw": self.raw,
            "martingale_level": int(self.martingale_level),
        }


#: Backwards-compatible name for the paper lane and its tests.
PaperTrade = TradeRecord


@dataclass(frozen=True)
class Settlement:
    settled: bool
    trade: Optional[TradeRecord] = None
    reason: str = ""
