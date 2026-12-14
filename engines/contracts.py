"""
Core Contracts & Data Models for Pocket Auto v3

Frozen dataclasses representing contracts between HFT system components.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from engines.utils.time_provider import system_now, now_utc
from enum import Enum


class OrderDirection(str, Enum):
    CALL = "CALL"
    PUT = "PUT"


class AuctionState(str, Enum):
    """Structural auction notation states."""
    CONSOLIDATION = "consolidation"
    TREND_UP = "trend_up"
    TREND_DOWN = "trend_down"
    EXHAUSTION_UP = "exhaustion_up"
    EXHAUSTION_DOWN = "exhaustion_down"
    BREAKOUT_UP = "breakout_up"
    BREAKOUT_DOWN = "breakout_down"


class RiskStatus(str, Enum):
    """Risk assessment status for a direction."""
    FAVORABLE = "favorable"
    NEUTRAL = "neutral"
    UNFAVORABLE = "unfavorable"
    BLOCKED = "blocked"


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


@dataclass
class PhysicsState:
    """
    Real-time physics calculations on price movement.
    Jerk aggregates track bull/bear price movement totals.
    """
    # Core physics
    velocity: float = 0.0
    acceleration: float = 0.0
    momentum: float = 0.0
    rate_of_change: float = 0.0
    volatility: float = 0.0
    last_price: float = 0.0
    last_timestamp: float = 0.0
    tick_count: int = 0
    
    # Extended physics features
    jerk: float = 0.0
    micro_noise: float = 0.0
    energy_score: float = 0.0
    exhaustion_score: float = 0.0
    momentum_5: float = 0.0
    momentum_slope: float = 0.0
    momentum_flip: bool = False
    momentum_exhaustion: bool = False
    
    # Jerk aggregation (running totals for current candle)
    bullish_jerk_sum: float = 0.0      # Total upward movement
    bearish_jerk_sum: float = 0.0      # Total downward movement
    bullish_jerk_count: int = 0          # Number of up ticks
    bearish_jerk_count: int = 0          # Number of down ticks

    def is_accelerating(self) -> bool:
        """Check if price is accelerating (positive or negative)."""
        return abs(self.acceleration) > 0.01
    
    def reset_jerk_aggregates(self) -> None:
        """Reset jerk counts on candle close."""
        self.bullish_jerk_sum = 0.0
        self.bearish_jerk_sum = 0.0
        self.bullish_jerk_count = 0
        self.bearish_jerk_count = 0


@dataclass
class RiskState:
    """Risk assessment for both directions."""
    call_status: str = RiskStatus.NEUTRAL
    put_status: str = RiskStatus.NEUTRAL
    call_score: float = 0.5
    put_score: float = 0.5
    regime_volatility: float = 0.0
    blocked_until: float = 0.0
    blocking_reason: Optional[str] = None
    # Extended risk features
    volatility_risk: float = 0.0
    noise_score: float = 0.0
    chop_risk: float = 0.0
    fakeout_risk: float = 0.0
    overextension_risk: float = 0.0
    late_entry_risk: float = 0.0
    latency_risk: float = 0.0
    settlement_risk: float = 0.0
    global_risk: float = 0.0
    call_edge: float = 0.0
    put_edge: float = 0.0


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
    


@dataclass(frozen=True)
class ExecutionResult:
    """Result of trade execution."""
    placed: bool
    active_trade: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    mode: str = "live"


@dataclass(frozen=True)
class SettlementResult:
    """Result of trade settlement."""
    settled: bool
    outcome: str = "unknown"
    profit: float = 0.0
    error: Optional[str] = None


@dataclass
class GhostTrade:
    """A rejected signal tracked for hypothetical outcome analysis."""
    gate: str              # rejection gate label, e.g. "martingale_blocked"
    layer: int             # 2 = model-internal, 4 = arbiter/cadence, 5 = cadence post-emit
    direction: str         # "CALL" or "PUT"
    entry_price: float     # price at signal rejection time
    entry_time: float      # unix timestamp of rejection
    expiry_time: float     # entry_time + duration_seconds
    duration_seconds: int
    model: str             # model name that generated the signal
    confidence: float      # signal confidence (0.0 if unknown at Layer 2)
    signal_valid_for_seconds: int = 0
    signal_expires_at: float = 0.0
    gate_details: Dict[str, Any] = field(default_factory=dict)  # raw rejection kwargs
    # Set after hypothetical settlement:
    exit_price: Optional[float] = None
    hypothetical_outcome: Optional[str] = None  # "win" | "loss" | "draw"

    def to_report_row(self) -> Dict[str, Any]:
        """Serialize a ghost trade as one ML-ready report row."""
        return {
            "gate": self.gate,
            "layer": self.layer,
            "direction": self.direction,
            "entry_price": self.entry_price,
            "entry_time": self.entry_time,
            "expiry_time": self.expiry_time,
            "duration_seconds": self.duration_seconds,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "signal_expires_at": self.signal_expires_at,
            "model": self.model,
            "confidence": self.confidence,
            "gate_details": self.gate_details,
            "exit_price": self.exit_price,
            "hypothetical_outcome": self.hypothetical_outcome,
        }


@dataclass
class ExecutedSignalTrade:
    """A real or signal-only accepted opportunity tracked for ML reports."""
    mode: str
    asset: str
    direction: str
    entry_price: float
    entry_time: float
    expiry_time: float
    duration_seconds: int
    model: str
    confidence: float
    probability: float
    risk_score: float
    risk_adjusted_edge: float
    amount: float
    martingale_level: int
    martingale_amount: float
    signal_valid_for_seconds: int = 0
    signal_expires_at: float = 0.0
    context: Dict[str, Any] = field(default_factory=dict)
    exit_price: Optional[float] = None
    outcome: Optional[str] = None
    profit: Optional[float] = None

    def to_report_row(self) -> Dict[str, Any]:
        """Serialize an accepted opportunity as one ML-ready report row."""
        return {
            "mode": self.mode,
            "asset": self.asset,
            "direction": self.direction,
            "entry_price": self.entry_price,
            "entry_time": self.entry_time,
            "expiry_time": self.expiry_time,
            "duration_seconds": self.duration_seconds,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "signal_expires_at": self.signal_expires_at,
            "model": self.model,
            "confidence": self.confidence,
            "probability": self.probability,
            "risk_score": self.risk_score,
            "risk_adjusted_edge": self.risk_adjusted_edge,
            "amount": self.amount,
            "martingale_level": self.martingale_level,
            "martingale_amount": self.martingale_amount,
            "context": self.context,
            "exit_price": self.exit_price,
            "outcome": self.outcome,
            "profit": self.profit,
        }


@dataclass
class SessionMetrics:
    """Runtime session performance metrics."""
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    net_pnl: float = 0.0
    win_rate: float = 0.0
    avg_trade_duration: float = 0.0
    last_trade_at: Optional[float] = None
    
    # Run report tracking (Phase 1)
    signals_generated: int = 0
    signals_executed: int = 0
    signals_by_model: Dict[str, int] = field(default_factory=dict)
    trades_by_model: Dict[str, int] = field(default_factory=dict)
    wins_by_model: Dict[str, int] = field(default_factory=dict)
    trades_by_hour: Dict[int, int] = field(default_factory=dict)
    wins_by_hour: Dict[int, int] = field(default_factory=dict)
    trades_by_duration: Dict[int, int] = field(default_factory=dict)
    wins_by_duration: Dict[int, int] = field(default_factory=dict)
    gate_rejection_counts: Dict[str, int] = field(default_factory=dict)
    # Missed opportunity tracking (ghost trades)
    ghost_trades: List[GhostTrade] = field(default_factory=list)
    executed_signal_trades: List[ExecutedSignalTrade] = field(default_factory=list)
    
    def update(self, result: SettlementResult, duration_seconds: float = 0, model: str = "unknown") -> None:
        if result.settled:
            self.total_trades += 1
            if result.outcome == "win":
                self.wins += 1
            elif result.outcome == "loss":
                self.losses += 1
            else:
                self.draws += 1
            self.net_pnl += result.profit
            if self.total_trades > 0:
                self.win_rate = self.wins / self.total_trades
            self.avg_trade_duration = (
                (self.avg_trade_duration * (self.total_trades - 1) + duration_seconds)
                / self.total_trades
            )
            self.last_trade_at = system_now()
            
            # Track by hour
            hour = now_utc().hour
            self.trades_by_hour[hour] = self.trades_by_hour.get(hour, 0) + 1
            if result.outcome == "win":
                self.wins_by_hour[hour] = self.wins_by_hour.get(hour, 0) + 1

            # Track by trade duration
            duration_key = int(duration_seconds or 0)
            self.trades_by_duration[duration_key] = self.trades_by_duration.get(duration_key, 0) + 1
            if result.outcome == "win":
                self.wins_by_duration[duration_key] = self.wins_by_duration.get(duration_key, 0) + 1
            
            # Track by model
            self.trades_by_model[model] = self.trades_by_model.get(model, 0) + 1
            if result.outcome == "win":
                self.wins_by_model[model] = self.wins_by_model.get(model, 0) + 1
    
    def record_signal_generated(self, model: str = "unknown") -> None:
        """Record that a signal was generated."""
        self.signals_generated += 1
        self.signals_by_model[model] = self.signals_by_model.get(model, 0) + 1
    
    def record_signal_executed(self) -> None:
        """Record that a signal was executed (trade placed)."""
        self.signals_executed += 1

    def record_gate_rejection(self, gate: str) -> None:
        """Increment the rejection counter for the given gate label."""
        self.gate_rejection_counts[gate] = self.gate_rejection_counts.get(gate, 0) + 1

    def record_ghost_trade(self, ghost: GhostTrade) -> None:
        """Add a rejected signal as a pending ghost trade."""
        self.ghost_trades.append(ghost)

    def record_executed_signal_trade(self, trade: ExecutedSignalTrade) -> None:
        """Add an accepted signal/trade for row-level report output."""
        self.executed_signal_trades.append(trade)

    def settle_executed_signal_trade(
        self,
        entry_time: float,
        *,
        exit_price: Optional[float],
        outcome: str,
        profit: float,
    ) -> None:
        """Attach settlement details to the matching accepted signal row."""
        for trade in reversed(self.executed_signal_trades):
            if trade.entry_time == entry_time and trade.outcome is None:
                trade.exit_price = exit_price
                trade.outcome = outcome
                trade.profit = profit
                return

    def settle_ghost_trades(self, current_price: float, current_time: float) -> None:
        """Settle any ghost trades whose expiry has passed.

        Outcome rule: CALL wins if exit_price > entry_price (price moved up).
                      PUT  wins if exit_price < entry_price (price moved down).
                      Otherwise draw.
        Also discards stale ghosts (> 600 s past their expiry) to bound memory.
        """
        for ghost in self.ghost_trades:
            if ghost.hypothetical_outcome is not None:
                continue
            if current_time >= ghost.expiry_time:
                direction = str(ghost.direction or "").upper()
                ghost.exit_price = current_price
                if direction == "CALL":
                    if current_price > ghost.entry_price:
                        ghost.hypothetical_outcome = "win"
                    elif current_price < ghost.entry_price:
                        ghost.hypothetical_outcome = "loss"
                    else:
                        ghost.hypothetical_outcome = "draw"
                elif direction == "PUT":
                    if current_price < ghost.entry_price:
                        ghost.hypothetical_outcome = "win"
                    elif current_price > ghost.entry_price:
                        ghost.hypothetical_outcome = "loss"
                    else:
                        ghost.hypothetical_outcome = "draw"
                else:
                    ghost.hypothetical_outcome = "invalid_direction"
        # Discard very stale unsettled ghosts (data gap / price feed pause)
        cutoff = current_time - 600
        self.ghost_trades = [
            g for g in self.ghost_trades
            if g.hypothetical_outcome is not None or g.expiry_time > cutoff
        ]

    @property
    def missed_opportunity_summary(self) -> Dict[str, Any]:
        """Aggregate hypothetical outcomes across all settled ghost trades."""
        settled = [g for g in self.ghost_trades if g.hypothetical_outcome is not None]
        if not settled:
            return {
                "total_ghosts": 0,
                "hypothetical_wins": 0,
                "hypothetical_win_rate": 0.0,
                "by_gate": {},
                "by_layer": {},
            }

        wins = [g for g in settled if g.hypothetical_outcome == "win"]

        by_gate: Dict[str, Dict[str, Any]] = {}
        for g in settled:
            s = by_gate.setdefault(g.gate, {"total": 0, "wins": 0, "win_rate": 0.0})
            s["total"] += 1
            if g.hypothetical_outcome == "win":
                s["wins"] += 1
        for s in by_gate.values():
            s["win_rate"] = round(s["wins"] / s["total"], 3) if s["total"] else 0.0

        by_layer: Dict[str, Dict[str, Any]] = {}
        for g in settled:
            key = str(g.layer)
            s = by_layer.setdefault(key, {"total": 0, "wins": 0, "win_rate": 0.0})
            s["total"] += 1
            if g.hypothetical_outcome == "win":
                s["wins"] += 1
        for s in by_layer.values():
            s["win_rate"] = round(s["wins"] / s["total"], 3) if s["total"] else 0.0

        _layer_names = {
            "2": "model_internal",
            "3": "arbiter_suppressed",
            "4": "cadence_gate",
            "5": "arbiter_not_selected",
            "6": "execution_failed",
        }
        by_layer_named = {
            _layer_names.get(k, k): v
            for k, v in sorted(by_layer.items())
        }
        total = len(settled)
        return {
            "total_ghosts": total,
            "hypothetical_wins": len(wins),
            "hypothetical_win_rate": round(len(wins) / total, 3),
            "by_gate": dict(sorted(by_gate.items(), key=lambda x: -x[1]["total"])),
            "by_layer": by_layer_named,
        }

    @property
    def accepted_signal_rows(self) -> List[Dict[str, Any]]:
        """Row-level accepted signal/trade data for ML packaging."""
        return [trade.to_report_row() for trade in self.executed_signal_trades]

    @property
    def ghost_trade_rows(self) -> List[Dict[str, Any]]:
        """Row-level ghost opportunity data for ML packaging."""
        return [ghost.to_report_row() for ghost in self.ghost_trades]


@dataclass
class RuntimeState:
    """
    Central runtime state owned by runner.
    Contains runtime data that resets on candle close.
    """
    asset: str = ""
    is_running: bool = False
    
    # Run identification for reports
    run_id: str = ""  # timestamp_uuid format
    run_source: str = "live"  # live | paper | signal_only | backtest
    
    # Runtime data (intra-candle, resets on close)
    current_tick: TickData = field(default_factory=TickData)
    physics: PhysicsState = field(default_factory=PhysicsState)
    risk: RiskState = field(default_factory=RiskState)
    data_feature_snapshot: Optional[Any] = None

    # Completed candle history
    candle_buffer: List[Candle] = field(default_factory=list)
    tick_history: List[TickData] = field(default_factory=list)
    
    # Signals history for run reports (keep last 100)
    signals_history: List[Signal] = field(default_factory=list)

    # Pre-event signal history: rolling last 20 SignalEvent records
    signal_history: List[Any] = field(default_factory=list)  # List[SignalEvent], typed as Any to avoid forward-ref
    
    # Trading state
    active_trade: Optional[Dict[str, Any]] = None
    last_trade_block_reason: Optional[str] = None
    # Current broker payout for the active asset (0.0 = unknown; no trade).
    payout_rate: float = 0.0
    
    # Shutdown bust tracking (owned by runner)
    
    # Martingale money management state
    consecutive_losses: int = 0
    martingale_level: int = 1  # 1, 2, or 3
    last_trade_result: Optional[str] = None  # "win" or "loss"
    metrics: SessionMetrics = field(default_factory=SessionMetrics)
    
    # Per-tick model gate rejections (populated by ModelRunner, read by BacktestEngine)
    model_rejections: Dict[str, Any] = field(default_factory=dict)
    # Event-model funnel counters for reports (matched/abstain/proposal/selected)
    event_funnel: Dict[str, int] = field(default_factory=dict)

    # Signal pipeline accounting: every candidate is counted at every stage.
    pipeline: Dict[str, int] = field(default_factory=dict)
    # Bounded candidate audit rows for run reports and dataset building.
    signal_audit: List[Any] = field(default_factory=list)
    # Optional sink for the streaming candidate ledger (event model).
    candidate_sink: Optional[Any] = None
    # Portfolio guard halt state (set by the runner when a limit is hit).
    trading_halted: bool = False
    halt_reason: Optional[str] = None

    # Market regime classification (updated on every tick by regime detector)
    regime: str = "unknown"

    # Account balance tracking (updated on each settlement; used for balance floor checks)
    session_balance: float = 0.0  # 0 = not initialized; set by runner/backtester on start
    # Bust budget assessment: configured exposure vs the allowed share of balance.
    bust_risk: Optional[Dict[str, Any]] = None
    # Per-sequence bust summary for reports and the optimizer.
    sequence_summary: Optional[Dict[str, Any]] = None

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
    
    def reset_runtime_aggregates(self) -> None:
        """Reset all intra-candle aggregates on candle close."""
        self.physics.reset_jerk_aggregates()
        # TickData fields are reset when creating new candle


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


@dataclass
class SignalEvent:
    """
    Structured record of a signal emission with its pre-event context.

    Populated in ModelRunner after the arbiter selects a proposal.
    Stored in RuntimeState.signal_history (rolling last 20).
    Broadcast to Chrome extension as signal_events array.
    """
    model: str
    direction: str
    trigger_time: float
    entry_price: float
    value_area_position: str          # "above_value" | "inside_value" | "below_value"
    value_scenario: str          # "momentum_extension" | "acceptance_breakout" | "mean_reversion"
    physics_velocity: float
    physics_momentum: float
    physics_exhaustion: float
    physics_reversal_score: float   # mean_reversion physics factor (0–1), 0.0 for continuation
    candle_trend: str          # e.g. "bearish×3", "bullish×2", "mixed"
    pre_events: List[str]      # ordered list of micro-events, e.g. ["velocity_deceleration", "wick_rejection"]
    confidence_chain: Dict[str, float]  # base, physics_boost, indicator_boost, penalty, final
    breakout_profile: str = ""  # continuation only: profile name
    structure_state: str = "unknown"
    structure_exhaustion: float = 0.0
    structure_strength: float = 0.0
    
    # Phase 06: Scenario and duration metadata
    scenario: str = "unknown"  # e.g., "rotational_failure_continuation"
    confidence_bucket: str = "watch_only"  # "elite"|"strong"|"tradable"|"watch_only"
    duration_seconds: int = 30
    signal_valid_for_seconds: int = 0
    signal_expires_at: float = 0.0
    
    # Continuation Phase 02-04 component scores
    acceptance_score: float = 0.0
    rotational_failure_score: float = 0.0
    value_migration_score: float = 0.0
    
    # Arbiter gate metadata
    arbiter_orig_confidence: float = 0.0  # Pre-adjustment confidence
    arbiter_loc_factor: float = 0.0  # BB location alignment [-1,+1]
    arbiter_momentum_score: float = 0.0  # Composite momentum [0,1]
    arbiter_rescue_ratio: float = 0.0  # Penalty rescue [0,1]
    arbiter_penalty_applied: float = 0.0  # Total penalty applied
    
    # Extended physics and value-area context
    physics_energy: float = 0.0
    poc_distance_pips: float = 0.0  # Distance from the seven-candle POC in price ticks (compatibility name)


@dataclass
class ModelProposal:
    """
    Proposal emitted by a model (e.g., Mean Reversion, Continuation).
    Consumed by Signal Arbiter for ranking and selection.
    """
    model: str  # e.g., "mean_reversion", "continuation"
    direction: str  # "CALL" or "PUT"
    created_at: float = field(default_factory=lambda: system_now())
    confidence: float = 0.0  # 0-1
    reason: List[str] = field(default_factory=list)
    invalid_if: List[str] = field(default_factory=list)
    context_snapshot: Dict[str, Any] = field(default_factory=dict)
    expiry: int = 0  # Backward-compatible alias for proposed trade duration.


@dataclass
class DecisionAudit:
    """Stable audit payload passed from selection layers into execution/learning."""
    selected_model: Optional[str] = None
    gate: Dict[str, Any] = field(default_factory=dict)
    timing: Dict[str, Any] = field(default_factory=dict)
    cadence: Dict[str, Any] = field(default_factory=dict)
    learning_sample_ids: Dict[str, Any] = field(default_factory=dict)
    selected_proposal: Dict[str, Any] = field(default_factory=dict)
    rejected_proposals: List[Dict[str, Any]] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "selected_model": self.selected_model,
            "gate": self.gate,
            "timing": self.timing,
            "cadence": self.cadence,
            "learning_sample_ids": self.learning_sample_ids,
            "selected_proposal": self.selected_proposal,
            "rejected_proposals": self.rejected_proposals,
            "reasons": self.reasons,
        }


@dataclass
class ArbiterDecision:
    """
    Final decision from Signal Arbiter.
    Passed to Execution for trade execution.
    """
    trade_allowed: bool = False
    direction: Optional[str] = None  # "CALL" | "PUT" | None
    size: Optional[float] = None  # determined by Risk/Execution, leave None here
    chosen_model: Optional[str] = None
    model_proposals: List[ModelProposal] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    timestamp: float = field(default_factory=lambda: system_now())
    audit: Dict[str, Any] = field(default_factory=dict)


class MarketRegime(str, Enum):
    """Market regime classification for adaptive calibration."""
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    RANGING = "ranging"
    VOLATILE = "volatile"
    QUIET = "quiet"
    UNCERTAIN = "uncertain"


@dataclass
class RegimeRecord:
    """Historical record of regime performance for learning."""
    regime: MarketRegime
    duration_seconds: float
    win_rate: float
    trade_count: int
    net_pnl: float
    preferred_model: str
    calibration_snapshot: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=lambda: system_now())


