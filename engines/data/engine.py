"""DataEngine — canonical causal market history for the shared snapshot.

The engine owns the tick stream, the C0-C8 candle history, the rolling one-hour
structure, and rolling physics. It publishes one lightweight ``MarketSnapshot``
per tick. Shared close-time features are rebuilt once per completed candle;
forming-candle features belong to the models.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable, Dict, Optional, Sequence

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    normalize_candle,
)
from engines.data.feature_builder import MarketSnapshot, MarketSnapshotBuilder
from engines.data.hour_auction import EMPTY_HOUR_AUCTION, HourAuctionBuilder
from engines.data.history import CandleHistory
from engines.data.physics import RollingPhysics
from engines.data.shared_features import SharedCandleContext, SharedCandleFeatureBuilder
from engines.data.snapshot import SnapshotProvenance
from engines.data.structure import OneHourStructureBuilder
from engines.events import EventBus, EventType

logger = logging.getLogger(__name__)


def _timestamp_unit(value: Any) -> str:
    """Classify an epoch timestamp as seconds, milliseconds, or microseconds."""
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return "invalid"
    if not math.isfinite(timestamp) or timestamp < 0:
        return "invalid"
    if timestamp > 1e14:
        return "us"
    if timestamp > 1e11:
        return "ms"
    return "s"


class DataEngine:
    """Build and expose the canonical market snapshot."""

    def __init__(
        self,
        asset: str,
        event_bus: Optional[EventBus] = None,
        redis_client: Optional[Any] = None,
        event_min_tick_size: Optional[float] = None,
        **kwargs: Any,
    ):
        del kwargs
        self.asset = asset
        self.event_bus = event_bus
        self.redis = redis_client
        self.candle_history = (
            CandleHistory(asset, event_min_tick_size)
            if event_min_tick_size is not None
            else None
        )
        # Compatibility aliases while consumers migrate.
        self.latest_window: Optional[MarketWindow] = None
        self.latest_event_feature_input: Optional[MarketWindow] = None
        self.shared_feature_builder = SharedCandleFeatureBuilder()
        self.candle_context: Optional[SharedCandleContext] = None
        self.snapshot_builder = MarketSnapshotBuilder()
        self.latest_snapshot: Optional[MarketSnapshot] = None
        self.latest_data_feature_snapshot: Optional[MarketSnapshot] = None
        self.hour_auction_builder = HourAuctionBuilder()
        self.hour_auction = EMPTY_HOUR_AUCTION
        self.quarter_auction_builder = HourAuctionBuilder(
            min_control_minutes=15, edge_minutes=15
        )
        self.quarter_auction = EMPTY_HOUR_AUCTION
        self.structure_builder = OneHourStructureBuilder()
        self.rolling_physics = RollingPhysics()
        self.on_candle_closed: Optional[Callable[[CandleSnapshot], None]] = None
        self._snapshot_failure_logged = False
        self._seeded_candle_source = False
        self.last_error: str = ""

    def progress(self) -> Dict[str, Any]:
        """Return warm-up progress without changing causal market state."""

        if self.candle_history is None:
            return {
                "completed_candles": 0,
                "required_candles": 8,
                "covered_candles": 0,
                "required_covered_candles": 7,
                "forming_start": None,
                "forming_ticks": 0,
                "gap_active": False,
                "last_completed_start": None,
                "last_error": self.last_error,
            }
        payload = dict(self.candle_history.progress())
        payload["last_error"] = self.last_error
        return payload

    def on_tick(
        self, price: float, timestamp: float
    ) -> Optional[MarketSnapshot]:
        """Update all shared history and return the current snapshot."""
        if self.candle_history is None:
            return None

        physics = self.rolling_physics.update(price, timestamp)
        update = self.candle_history.update(price, timestamp)
        self.latest_window = update.window
        self.latest_event_feature_input = update.window

        if update.closed_candle is not None:
            self._handle_candle_close(update.closed_candle)

        self.structure_builder.on_tick(price, timestamp)

        if update.window is None:
            self.latest_snapshot = None
            self.latest_data_feature_snapshot = None
            return None

        try:
            snapshot = self.snapshot_builder.build(
                update.window,
                context=self.candle_context,
                structure=self.structure_builder.snapshot(),
                provenance=self._provenance(),
                physics=physics,
                hour_auction=self.hour_auction,
                quarter_auction=self.quarter_auction,
            )
            self.latest_snapshot = snapshot
            self.latest_data_feature_snapshot = snapshot
            self._snapshot_failure_logged = False
            self.last_error = ""
            return snapshot
        except (InsufficientFeatureData, ValueError) as exc:
            self.last_error = str(exc)
            if not self._snapshot_failure_logged:
                logger.warning(
                    "Feature snapshot unavailable for %s: %s", self.asset, exc
                )
                self._snapshot_failure_logged = True
            self.latest_snapshot = None
            self.latest_data_feature_snapshot = None
            return None

    def _handle_candle_close(self, candle: CandleSnapshot) -> None:
        """Update structure/context and notify the runtime once per close."""
        self.structure_builder.on_candle_close(
            {
                "timestamp": candle.start_timestamp,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
            }
        )
        self._rebuild_context()
        if self.event_bus:
            self.event_bus.emit(
                EventType.CANDLE_CLOSED,
                {
                    "asset": self.asset,
                    "timestamp": candle.start_timestamp,
                    "snapshot_ready": bool(self.candle_context is not None),
                },
            )
        if self.on_candle_closed is not None:
            self.on_candle_closed(candle)

    def _rebuild_context(self) -> None:
        if self.candle_history is None:
            self.candle_context = None
            self.hour_auction = EMPTY_HOUR_AUCTION
            self.quarter_auction = EMPTY_HOUR_AUCTION
            return
        try:
            self.candle_context = self.shared_feature_builder.build(
                self.candle_history.completed,
                self.candle_history.min_tick_size,
            )
        except (InsufficientFeatureData, ValueError):
            self.candle_context = None
            self.hour_auction = EMPTY_HOUR_AUCTION
            self.quarter_auction = EMPTY_HOUR_AUCTION
            return
        try:
            self.hour_auction = self.hour_auction_builder.build(
                self.candle_history.hour_candles,
                self.candle_context.atr_7,
                self.candle_history.min_tick_size,
            )
        except (InsufficientFeatureData, ValueError):
            self.hour_auction = EMPTY_HOUR_AUCTION
        try:
            quarter = tuple(self.candle_history.completed)[-15:]
            tick_covered = tuple(candle for candle in quarter if candle.ticks)
            self.quarter_auction = self.quarter_auction_builder.build(
                tick_covered,
                self.candle_context.atr_7,
                self.candle_history.min_tick_size,
            )
        except (InsufficientFeatureData, ValueError):
            self.quarter_auction = EMPTY_HOUR_AUCTION

    def seed_signal_history(
        self,
        candles: Sequence[Any],
        now: Optional[float] = None,
    ) -> None:
        """Seed canonical OHLC history without fabricating tick profiles."""
        if self.candle_history is None or not candles:
            return

        normalized = []
        units: set[str] = set()
        for candle in candles:
            payload = normalize_candle(candle)
            raw_start = payload.get("timestamp", 0.0)
            unit = _timestamp_unit(raw_start)
            if unit == "invalid":
                continue
            units.add(unit)
            normalized.append((payload, float(raw_start)))
        if not normalized:
            return
        if len(units) > 1:
            logger.warning(
                "Refusing to seed %s history from mixed timestamp units: %s",
                self.asset,
                sorted(units),
            )
            return

        unit = units.pop()
        divisor = 1e6 if unit == "us" else 1e3 if unit == "ms" else 1.0
        normalized_candles = [
            CandleSnapshot(
                start_timestamp=raw_start / divisor,
                open=float(payload["open"]),
                high=float(payload["high"]),
                low=float(payload["low"]),
                close=float(payload["close"]),
                tick_count=0,
                ticks=(),
                source="broker_seed",
            )
            for payload, raw_start in normalized
        ]
        normalized_candles.sort(key=lambda candle: candle.start_timestamp)
        if now is not None and now > 0:
            forming_start = float(int(now // CANDLE_SECONDS) * CANDLE_SECONDS)
            normalized_candles = [
                candle
                for candle in normalized_candles
                if candle.start_timestamp < forming_start
            ]
        if not normalized_candles:
            return

        self.candle_history.seed_candles(normalized_candles)
        self.structure_builder.seed_candles(normalized_candles)
        self.rolling_physics.reset()
        self._seeded_candle_source = True
        self.latest_window = None
        self.latest_event_feature_input = None
        self.latest_snapshot = None
        self.latest_data_feature_snapshot = None
        self._rebuild_context()

    def seed_live_history(
        self,
        candles: Sequence[CandleSnapshot],
        now: Optional[float] = None,
    ) -> bool:
        """Warm-start from recent completed live candles with real ticks."""
        if self.candle_history is None or not candles:
            return False
        ordered = sorted(
            (candle for candle in candles if isinstance(candle, CandleSnapshot)),
            key=lambda candle: candle.start_timestamp,
        )
        if now is not None and now > 0:
            forming_start = float(int(now // CANDLE_SECONDS) * CANDLE_SECONDS)
            ordered = [
                candle
                for candle in ordered
                if candle.start_timestamp < forming_start
            ]
        if len(ordered) < 8:
            return False
        self.candle_history.seed_live_candles(ordered)
        self.structure_builder.seed_candles(
            [
                {
                    "timestamp": candle.start_timestamp,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                }
                for candle in ordered
            ]
        )
        self.rolling_physics.reset()
        self._seeded_candle_source = False
        self.latest_window = None
        self.latest_event_feature_input = None
        self.latest_snapshot = None
        self.latest_data_feature_snapshot = None
        self._rebuild_context()
        return True

    def _provenance(self) -> SnapshotProvenance:
        if self.candle_history is None:
            return SnapshotProvenance()
        structure = self.structure_builder.snapshot()
        return SnapshotProvenance(
            candle_source=self._candle_source(),
            profile_source=(
                "live"
                if self.candle_context is not None
                and self.candle_context.profile_ready
                else "none"
            ),
            structure_source=structure.source,
            seed_end_timestamp=self.candle_history.last_seed_end_timestamp,
            gap_detected=self.candle_history.gap_detected,
            gap_active=self.candle_history.gap_active,
            missing_minutes=self.candle_history.missing_minutes,
            last_gap_at=self.candle_history.last_gap_at,
        )

    def _candle_source(self) -> str:
        if not self._seeded_candle_source or self.candle_history is None:
            return "live"
        seed_end = self.candle_history.last_seed_end_timestamp
        completed = self.candle_history.completed
        if seed_end is None or not completed:
            return "live"
        last_end = completed[-1].start_timestamp + CANDLE_SECONDS
        if last_end <= seed_end + 1e-6:
            return "broker_seed"
        return "live"

    def get_latest_snapshot(self) -> Optional[MarketSnapshot]:
        return self.latest_snapshot

    def reset_runtime(self) -> None:
        """Reset all runtime history for a new backtest configuration."""
        if self.candle_history is not None:
            self.candle_history.reset()
        self.structure_builder.reset()
        self.rolling_physics.reset()
        self.candle_context = None
        self.hour_auction = EMPTY_HOUR_AUCTION
        self.latest_window = None
        self.latest_event_feature_input = None
        self.latest_snapshot = None
        self.latest_data_feature_snapshot = None
        self._seeded_candle_source = False
        self._snapshot_failure_logged = False
        self.last_error = ""

    def update_settings(self, settings: Any) -> None:
        """Apply reloadable data-layer settings without resetting history."""
