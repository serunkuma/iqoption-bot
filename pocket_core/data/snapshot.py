"""Readiness, provenance, one-hour structure, and physics contracts.

These dataclasses are the immutable non-feature half of the canonical market
snapshot. They live in the data layer so no model package owns the contract.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from pocket_core.data.candles import CandleCoverage
from pocket_core.data.hour_auction import EMPTY_HOUR_AUCTION, HourAuction

READINESS_WARMUP = "warmup"
CANDLE_SOURCES = frozenset({"broker_seed", "live", "mixed"})
PROFILE_SOURCES = frozenset({"none", "live"})
STRUCTURE_SOURCES = frozenset({"seeded_ohlc", "live", "partial"})
BREAK_STATES = frozenset({"none", "live_tick", "candle_derived"})


@dataclass(frozen=True)
class SnapshotReadiness:
    """Tiered availability flags for the shared snapshot.

    ``snapshot_ready`` is the OHLC tier: C0-C7 completed candles plus a forming
    candle exist. ``market_ready`` additionally requires real tick profiles for
    all seven profile candles.
    """

    candles_ready: bool = False
    forming_ready: bool = False
    tick_profiles_ready: bool = False
    structure_ready: bool = False
    hour_control_ready: bool = False
    hour_edges_ready: bool = False
    coverage: CandleCoverage = CandleCoverage()
    gap_active: bool = False
    warmup_reason: str = READINESS_WARMUP

    @property
    def snapshot_ready(self) -> bool:
        return self.candles_ready and self.forming_ready

    @property
    def ohlc_ready(self) -> bool:
        return self.snapshot_ready

    @property
    def market_ready(self) -> bool:
        return self.snapshot_ready and self.tick_profiles_ready

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candles_ready": self.candles_ready,
            "forming_ready": self.forming_ready,
            "tick_profiles_ready": self.tick_profiles_ready,
            "structure_ready": self.structure_ready,
            "hour_control_ready": self.hour_control_ready,
            "hour_edges_ready": self.hour_edges_ready,
            "snapshot_ready": self.snapshot_ready,
            "market_ready": self.market_ready,
            "coverage": self.coverage.to_dict(),
            "gap_active": self.gap_active,
            "warmup_reason": self.warmup_reason,
        }


@dataclass(frozen=True)
class SnapshotProvenance:
    """Where each part of the snapshot came from."""

    candle_source: str = "live"
    profile_source: str = "none"
    structure_source: str = "partial"
    seed_end_timestamp: Optional[float] = None
    gap_detected: bool = False
    gap_active: bool = False
    missing_minutes: int = 0
    last_gap_at: Optional[float] = None

    def __post_init__(self) -> None:
        if self.candle_source not in CANDLE_SOURCES:
            raise ValueError(f"Unknown candle source: {self.candle_source}")
        if self.profile_source not in PROFILE_SOURCES:
            raise ValueError(f"Unknown profile source: {self.profile_source}")
        if self.structure_source not in STRUCTURE_SOURCES:
            raise ValueError(f"Unknown structure source: {self.structure_source}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candle_source": self.candle_source,
            "profile_source": self.profile_source,
            "structure_source": self.structure_source,
            "seed_end_timestamp": self.seed_end_timestamp,
            "gap_detected": self.gap_detected,
            "gap_active": self.gap_active,
            "missing_minutes": self.missing_minutes,
            "last_gap_at": self.last_gap_at,
        }


@dataclass(frozen=True)
class OneHourInterval:
    """A completed or forming 15-minute structure interval."""

    start_timestamp: float
    end_timestamp: float
    open: float
    high: float
    low: float
    close: float

    def __post_init__(self) -> None:
        prices = (self.open, self.high, self.low, self.close)
        if any(not math.isfinite(value) or value <= 0 for value in prices):
            raise ValueError("Structure interval OHLC must be finite and positive")
        if not math.isfinite(self.start_timestamp) or not math.isfinite(self.end_timestamp):
            raise ValueError("Structure interval timestamps must be finite")
        if self.end_timestamp <= self.start_timestamp:
            raise ValueError("Structure interval must have positive duration")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("Structure interval high is inconsistent with OHLC")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("Structure interval low is inconsistent with OHLC")

    @property
    def range(self) -> float:
        return self.high - self.low


@dataclass(frozen=True)
class OneHourStructureSnapshot:
    """Four completed 15m intervals plus the forming interval."""

    intervals: Tuple[OneHourInterval, ...] = ()
    forming: Optional[OneHourInterval] = None
    high_1h: float = 0.0
    low_1h: float = 0.0
    reference_high: float = 0.0
    reference_low: float = 0.0
    break_state: str = "none"
    break_direction: int = 0
    ready: bool = False
    source: str = "partial"
    gap_detected: bool = False
    missing_minutes: int = 0

    def __post_init__(self) -> None:
        if self.break_state not in BREAK_STATES:
            raise ValueError(f"Unknown structure break state: {self.break_state}")
        if self.break_direction not in (-1, 0, 1):
            raise ValueError("Structure break direction must be -1, 0, or 1")
        if self.source not in STRUCTURE_SOURCES:
            raise ValueError(f"Unknown structure source: {self.source}")
        if self.break_state == "none" and self.break_direction != 0:
            raise ValueError("A non-breaking structure must have zero direction")

    @property
    def range_1h(self) -> float:
        return max(0.0, self.high_1h - self.low_1h)

    @property
    def position_1h(self) -> float:
        width = self.high_1h - self.low_1h
        if width <= 0:
            return 0.5
        price = self.forming.close if self.forming else self.intervals[-1].close
        return max(0.0, min(1.0, (price - self.low_1h) / width))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intervals": [interval.__dict__ for interval in self.intervals],
            "forming": self.forming.__dict__ if self.forming else None,
            "high_1h": self.high_1h,
            "low_1h": self.low_1h,
            "reference_high": self.reference_high,
            "reference_low": self.reference_low,
            "break_state": self.break_state,
            "break_direction": self.break_direction,
            "ready": self.ready,
            "source": self.source,
            "gap_detected": self.gap_detected,
            "missing_minutes": self.missing_minutes,
        }


@dataclass(frozen=True)
class MarketPhysics:
    """Raw-unit physics derived from the shared snapshot.

    These mirror the fields consumed by ``PhysicsRiskGate`` so the gate keeps a
    stable contract while its input moves from the 60s stream to the snapshot.
    """

    velocity: float = 0.0
    acceleration: float = 0.0
    momentum: float = 0.0
    rate_of_change: float = 0.0
    volatility: float = 0.0
    jerk: float = 0.0
    energy_score: float = 0.0
    exhaustion_score: float = 0.0
    last_price: float = 0.0
    last_timestamp: float = 0.0
    tick_count: int = 0
    momentum_5: float = 0.0
    momentum_slope: float = 0.0
    momentum_flip: bool = False
    momentum_exhaustion: bool = False
    micro_noise: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "velocity",
            "acceleration",
            "momentum",
            "rate_of_change",
            "volatility",
            "jerk",
            "energy_score",
            "exhaustion_score",
            "last_price",
            "last_timestamp",
            "momentum_5",
            "momentum_slope",
            "micro_noise",
        ):
            value = getattr(self, name)
            if not math.isfinite(float(value)):
                raise ValueError(f"MarketPhysics.{name} must be finite")
        if self.tick_count < 0:
            raise ValueError("MarketPhysics.tick_count must not be negative")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "velocity": self.velocity,
            "acceleration": self.acceleration,
            "momentum": self.momentum,
            "rate_of_change": self.rate_of_change,
            "volatility": self.volatility,
            "jerk": self.jerk,
            "energy_score": self.energy_score,
            "exhaustion_score": self.exhaustion_score,
            "last_price": self.last_price,
            "last_timestamp": self.last_timestamp,
            "tick_count": self.tick_count,
            "momentum_5": self.momentum_5,
            "momentum_slope": self.momentum_slope,
            "momentum_flip": self.momentum_flip,
            "momentum_exhaustion": self.momentum_exhaustion,
            "micro_noise": self.micro_noise,
        }
