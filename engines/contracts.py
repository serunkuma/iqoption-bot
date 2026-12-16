"""Core runtime contracts.

The four shapes every layer shares: a normalized tick, a closed candle, the
mutable run state, and an emitted signal. Everything else was donor machinery
for a model runner and arbiter this repository no longer has, so it is gone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from engines.utils.time_provider import system_now


@dataclass
class TickData:
    """
    Runtime tick data - intra-candle tracking.
    Updated on every incoming tick, reset on candle close.
    Not published to streams - aggregates embedded in Candle.
    """
    # Basic
    current_price: float = 0.0
    previous_price: float = 0.0
    timestamp_ms: int = 0  # millisecond precision
    asset: str = ""
    bid: float = 0.0
    ask: float = 0.0
    sequence: int = 0

    # Tick-level deltas
    tick_delta: float = 0.0
    tick_direction: str = "flat"  # "up" | "down" | "flat"
    tick_rate: float = 0.0  # ticks per second

    # Micro physics (last N ticks)
    micro_velocity: float = 0.0
    micro_acceleration: float = 0.0
    micro_jerk: float = 0.0
    micro_volatility: float = 0.0
    micro_noise: float = 0.0

    # Intra-candle aggregates (reset on candle close)
    intra_candle_high: float = 0.0
    intra_candle_low: float = 0.0
    intra_candle_open: float = 0.0
    intra_candle_close: float = 0.0
    intra_candle_tick_count: int = 0
    intra_candle_rejection_behavior: str = "none"  # "upper", "lower", "none"


@dataclass(frozen=True)
class Candle:
    """
    1-minute aggregated candle with embedded runtime aggregates.
    All data captured during the candle is frozen here on close.
    """
    # Standard OHLC
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume_proxy: float = 0.0
    timestamp: float = field(default_factory=lambda: system_now())

    # Embedded tick aggregates (from TickData at candle close)
    tick_count: int = 0
    bullish_jerk_sum: float = 0.0
    bearish_jerk_sum: float = 0.0
    bullish_jerk_count: int = 0
    bearish_jerk_count: int = 0
    micro_velocity_avg: float = 0.0
    micro_volatility_avg: float = 0.0
    rejection_behavior: str = "none"  # "upper", "lower", "both", "none"

    # Candle structure statistics
    range: float = 0.0
    body: float = 0.0
    wick_size: float = 0.0
    close_position: str = "neutral"  # "bullish" | "bearish" | "neutral"
    body_to_range_ratio: float = 0.0
    inside_bar: bool = False
    outside_bar: bool = False
    consecutive_color_count: int = 0
    range_vs_average_range: float = 1.0


@dataclass
class RuntimeState:
    """
    Central runtime state owned by the runner.

    Only fields the current pipeline reads or writes live here. The donor's
    physics, risk, session-metric, and pre-event history aggregates were
    referenced by a model runner and arbiter this repository does not have.
    """
    asset: str = ""
    is_running: bool = False

    # Run identification for reports
    run_id: str = ""  # timestamp_uuid format
    run_source: str = "live"  # live | paper | signal_only | backtest

    # Runtime data (intra-candle, resets on close)
    current_tick: TickData = field(default_factory=TickData)
    data_feature_snapshot: Optional[Any] = None

    # Completed candle history
    candle_buffer: List[Candle] = field(default_factory=list)
    tick_history: List[TickData] = field(default_factory=list)

    # Signals history for run reports (keep last 100)
    signals_history: List[Signal] = field(default_factory=list)

    # Trading state
    active_trade: Optional[Dict[str, Any]] = None
    last_trade_block_reason: Optional[str] = None
    # Current broker payout for the active asset (0.0 = unknown; no trade).
    payout_rate: float = 0.0

    # Money management state
    consecutive_losses: int = 0
    martingale_level: int = 1  # 1..configured max martingale level
    last_trade_result: Optional[str] = None  # "win" or "loss"

    # Event-model funnel counters for reports (matched/abstain/proposal/selected)
    event_funnel: Dict[str, int] = field(default_factory=dict)

    # Signal pipeline accounting: every candidate is counted at every stage.
    pipeline: Dict[str, int] = field(default_factory=dict)
    # Bounded candidate audit rows for run reports and dataset building.
    signal_audit: List[Any] = field(default_factory=list)
    # Optional sink for the streaming candidate ledger (event model).
    candidate_sink: Optional[Any] = None
    # Optional sink for the streaming decision journal (manual/auto decisions).
    decision_sink: Optional[Any] = None
    # Portfolio guard halt state (set by the runner when a limit is hit).
    trading_halted: bool = False
    halt_reason: Optional[str] = None

    # Market regime classification (updated on every tick by regime detector)
    regime: str = "unknown"

    # Account balance tracking (updated on each settlement; used for balance floor checks)
    session_balance: float = 0.0  # 0 = not initialized; set by runner/backtester on start

    # Runtime configuration provenance for asset switches/reports
    config_source: str = "startup"
    config_bundle_path: Optional[str] = None
    config_bundle_created_at: Optional[str] = None
    config_validation_safe: Optional[bool] = None
    config_hash: Optional[str] = None

    # Timing
    run_started_at: float = field(default_factory=lambda: system_now())
    last_candle_at: float = 0.0

    # Minimum candles required before trading (runtime constant)
    min_candles_required: int = 2

    def get_recent_candles(self, count: int = 5) -> List[Candle]:
        return self.candle_buffer[-count:] if len(self.candle_buffer) >= count else self.candle_buffer

    def can_trade(self) -> bool:
        """Check if system is in trading state."""
        if not self.is_running:
            return False
        if self.active_trade is not None:
            return False
        if len(self.candle_buffer) < self.min_candles_required:
            return False
        return True

    def can_evaluate(self) -> bool:
        """Whether models may evaluate this tick.

        Exposure (an open trade) is enforced at placement by the portfolio
        guard, so models keep evaluating and recording events during a trade.
        """
        if not self.is_running:
            return False
        if len(self.candle_buffer) < self.min_candles_required:
            return False
        return True


@dataclass(frozen=True)
class Signal:
    """
    Trade signal with full context and reasoning.
    Published to signals stream when a trade is generated.
    """
    # Core trade details
    direction: str  # "CALL" or "PUT"
    asset: str
    entry_price: float
    duration_seconds: int

    # Scoring
    confidence: float  # 0-1, overall confidence (rank or calibrated)
    probability: float  # 0-1, calibrated or rank-derived win probability
    risk_score: float  # 0-1, risk assessment
    risk_adjusted_edge: float  # probability - 0.5 floor

    # Context
    setup_type: str  # CALL_CONTINUATION, PUT_CONTINUATION, CALL_MEAN_REVERSION, PUT_MEAN_REVERSION, NO_TRADE
    trigger_context: str  # setup trigger detail, e.g. a broken level or event level

    # Reasoning
    reasons: List[str] = field(default_factory=list)  # Why this signal was generated
    invalidations: List[str] = field(default_factory=list)  # Conditions that would invalidate

    # Metadata
    timestamp: float = field(default_factory=lambda: system_now())
    context_snapshot: Dict[str, Any] = field(default_factory=dict)
    signal_valid_for_seconds: int = 0
    signal_expires_at: float = 0.0

    trade_type: Optional[str] = None  # continuation | mean_reversion for event-driven signals
    confidence_is_calibrated_probability: bool = False
    bb_percent_b: float = 0.5  # Bollinger %B at entry (0 = lower band, 1 = upper band)

    def is_valid(self) -> bool:
        """Check if signal has minimum required fields."""
        return (
            self.direction in ("CALL", "PUT")
            and self.asset
            and self.entry_price > 0
            and self.duration_seconds > 0
            and self.confidence > 0
        )
