"""Canonical per-tick market snapshot.

The snapshot is intentionally lightweight: it carries the last completed-candle
context, the forming candle ticks, physics, structure, and readiness. Models
derive price-dependent and C8 features themselves.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from engines.data.candles import (
    CANDLE_SECONDS,
    MarketWindow,
)
from engines.data.shared_features import (
    InsufficientFeatureData,
    SharedCandleContext,
    SharedCandleFeatureBuilder,
)
from engines.data.hour_auction import EMPTY_HOUR_AUCTION, HourAuction
from engines.data.snapshot import (
    MarketPhysics,
    OneHourStructureSnapshot,
    SnapshotProvenance,
    SnapshotReadiness,
)


@dataclass(frozen=True)
class MarketSnapshot:
    """Canonical causal market view shared with every signal model."""

    source: MarketWindow
    candle_context: SharedCandleContext
    readiness: SnapshotReadiness
    provenance: SnapshotProvenance
    structure: OneHourStructureSnapshot
    physics: MarketPhysics
    hour_auction: HourAuction = EMPTY_HOUR_AUCTION
    # Quarter-hour auction proxy for the event filter: same statistics, 15
    # completed tick-covered minutes instead of a full hour.
    quarter_auction: HourAuction = EMPTY_HOUR_AUCTION

    def __post_init__(self) -> None:
        if not math.isfinite(self.source.event_timestamp):
            raise ValueError("Snapshot event timestamp must be finite")
        if self.source.forming_ticks[-1].price <= 0:
            raise ValueError("Snapshot event price must be positive")

    @property
    def market(self) -> SharedCandleContext:
        """Compatibility view of the shared close context."""
        return self.candle_context

    @property
    def event_price(self) -> float:
        return self.source.forming_ticks[-1].price

    @property
    def event_timestamp(self) -> float:
        return self.source.event_timestamp

    @property
    def feature_availability(self) -> frozenset[str]:
        return self.candle_context.available_features

    @property
    def schema_version(self) -> str:
        return "shared-1"

    @property
    def profiles_ready(self) -> bool:
        return self.readiness.tick_profiles_ready


def event_physics(source: MarketWindow, context: SharedCandleContext) -> MarketPhysics:
    """Physics derived from the forming C8 ticks plus C1-C7 candle ranges.

    This is the event-filter definition. It is shared by offline replay and the
    live filter so the `physics_*` features cannot drift between training and
    serving.
    """

    ticks = source.forming_ticks
    first = ticks[0]
    last = ticks[-1]
    elapsed = max(last.timestamp - first.timestamp, 1.0)
    velocity = (last.price - first.price) / elapsed
    momentum = last.price - source.forming_open_price
    atr = float(context.levels.get("atr_7", 0.0) or 0.0)

    velocities = [
        (ticks[index].price - ticks[index - 1].price)
        / max(ticks[index].timestamp - ticks[index - 1].timestamp, 1.0)
        for index in range(1, len(ticks))
    ]
    acceleration = 0.0
    jerk = 0.0
    if len(velocities) >= 2:
        acceleration = (velocities[-1] - velocities[0]) / elapsed
    if len(velocities) >= 3:
        mid = len(velocities) // 2
        left = velocities[:mid]
        right = velocities[mid:]
        left_mean = sum(left) / len(left)
        right_mean = sum(right) / len(right)
        jerk = (right_mean - left_mean) / elapsed

    micro_noise = 0.0
    if len(velocities) >= 2:
        mean_v = sum(velocities) / len(velocities)
        micro_noise = math.sqrt(
            sum((value - mean_v) ** 2 for value in velocities) / len(velocities)
        )

    return MarketPhysics(
        velocity=velocity,
        acceleration=acceleration,
        momentum=momentum,
        rate_of_change=momentum / max(last.price, 1e-12),
        volatility=context.atr_7 or atr,
        jerk=jerk,
        last_price=last.price,
        last_timestamp=last.timestamp,
        tick_count=len(ticks),
        micro_noise=micro_noise,
    )


class MarketSnapshotBuilder:
    """Build the canonical two-tier signal snapshot from DataEngine history."""

    def __init__(
        self,
        feature_builder: Optional[SharedCandleFeatureBuilder] = None,
    ) -> None:
        self._feature_builder = feature_builder or SharedCandleFeatureBuilder()

    def build(
        self,
        source: MarketWindow,
        context: Optional[SharedCandleContext] = None,
        structure: Optional[OneHourStructureSnapshot] = None,
        provenance: Optional[SnapshotProvenance] = None,
        physics: Optional[MarketPhysics] = None,
        hour_auction: Optional[HourAuction] = None,
        quarter_auction: Optional[HourAuction] = None,
    ) -> MarketSnapshot:
        if context is None:
            context = self._feature_builder.build(
                source.completed_candles,
                source.min_tick_size,
            )
        candles_ready = len(source.completed_candles) >= 8
        forming_ready = bool(source.forming_ticks)
        structure_snapshot = structure or OneHourStructureSnapshot()
        hour = hour_auction or EMPTY_HOUR_AUCTION

        if provenance is None:
            provenance = SnapshotProvenance(
                candle_source="live",
                profile_source="live" if context.profile_ready else "none",
                structure_source=structure_snapshot.source,
            )
        elif provenance.profile_source == "none" and context.profile_ready:
            provenance = SnapshotProvenance(
                candle_source=provenance.candle_source,
                profile_source="live",
                structure_source=provenance.structure_source,
                seed_end_timestamp=provenance.seed_end_timestamp,
                gap_detected=provenance.gap_detected,
                gap_active=provenance.gap_active,
                missing_minutes=provenance.missing_minutes,
                last_gap_at=provenance.last_gap_at,
            )

        warmup_reason = ""
        if provenance and provenance.gap_active:
            warmup_reason = "candle_gap"
        elif not candles_ready:
            warmup_reason = "candles_warming"
        elif not context.coverage.profile_ready:
            warmup_reason = "tick_profiles_warming"
        elif not context.profile_ready:
            warmup_reason = "profile_structure_thin"

        readiness = SnapshotReadiness(
            candles_ready=candles_ready,
            forming_ready=forming_ready,
            tick_profiles_ready=context.profile_ready,
            structure_ready=structure_snapshot.ready,
            hour_control_ready=hour.control_ready,
            hour_edges_ready=hour.edges_ready,
            coverage=context.coverage,
            gap_active=bool(provenance and provenance.gap_active),
            warmup_reason=warmup_reason,
        )
        return MarketSnapshot(
            source=source,
            candle_context=context,
            readiness=readiness,
            provenance=provenance,
            structure=structure_snapshot,
            physics=physics or self._physics(source, context),
            hour_auction=hour,
            quarter_auction=quarter_auction or EMPTY_HOUR_AUCTION,
        )

    @staticmethod
    def _physics(source: MarketWindow, context: SharedCandleContext) -> MarketPhysics:
        """Derive raw-unit physics from C8 ticks plus C1-C7 candle ranges."""

        return event_physics(source, context)


# Compatibility aliases for the previous data-feature names.
DataFeatureSnapshot = MarketSnapshot
DataFeatureBuilder = MarketSnapshotBuilder
