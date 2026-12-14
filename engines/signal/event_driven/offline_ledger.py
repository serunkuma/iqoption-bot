"""Offline ledger builder: replay tick captures into candidate rows.

This is the fast path for measurement. It runs the same value builder, detector
and decision engine as the runtime, but no execution, so eight hours of ticks
take seconds rather than a full backtest. Rows are written in the runtime ledger
format with level 1, and labels are resolved from the capture itself.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, List, Optional, Sequence

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
)
from engines.data.hour_auction import (
    EMPTY_HOUR_AUCTION,
    HOUR_WINDOW_MINUTES,
    HourAuctionBuilder,
)
from engines.data.shared_features import SharedCandleFeatureBuilder

from .calibration import EventDrivenCalibration
from .chain import EventChainMemory, context_tags
from .decision import WeightedDecisionEngine
from .event_detector import EventDetector
from .features import EventFeatureBuilder
from .ledger import CandidateLedger
from .replay import read_capture_csv


@dataclass(frozen=True)
class OfflineLedgerStats:
    asset: str
    ticks_read: int
    continuous_minutes: int
    events_found: int
    candidates_written: int
    ledger_dir: str


def build_offline_ledger(
    tick_files: Sequence[Path],
    output_root: Path,
    asset: str,
    calibration: EventDrivenCalibration,
    *,
    max_tick_delay_seconds: float = 2.0,
) -> OfflineLedgerStats:
    if not tick_files:
        raise ValueError("At least one tick file is required")
    if not asset:
        raise ValueError("Asset is required")
    min_tick_size = calibration.min_tick_size(asset)
    pip_size = calibration.pip_size(asset)

    ticks = _merged_ticks(tick_files)
    context_builder = SharedCandleFeatureBuilder()
    hour_builder = HourAuctionBuilder()
    feature_builder = EventFeatureBuilder()
    detector = EventDetector(calibration.detector)
    chain_memory = EventChainMemory()
    engine = WeightedDecisionEngine(
        settings=calibration.decision,
        caps=calibration.evidence_caps,
        weights=calibration.weights,
        curve=calibration.calibration,
        expiry_seconds=calibration.expiry_seconds,
    )

    completed: deque[CandleSnapshot] = deque(maxlen=HOUR_WINDOW_MINUTES)
    forming: List[PriceTick] = []
    forming_start: Optional[float] = None
    forming_open = 0.0
    previous_minute: Optional[float] = None
    context = None
    hour = EMPTY_HOUR_AUCTION
    ledger: Optional[CandidateLedger] = None
    ticks_read = 0
    continuous_minutes = 0
    events_found = 0
    candidates_written = 0
    first_timestamp = float(ticks[0].timestamp) if ticks else 0.0

    ledger = CandidateLedger(
        source="replay",
        run_id=f"{asset}-{int(first_timestamp)}",
        root=output_root,
        enabled=True,
        max_tick_delay_seconds=max_tick_delay_seconds,
        assets=[asset],
    )

    for tick in ticks:
        ticks_read += 1
        ledger.on_tick(tick.timestamp, tick.price)

        minute_start = math.floor(tick.timestamp / CANDLE_SECONDS) * CANDLE_SECONDS
        if forming_start is None:
            forming_start = minute_start
            forming_open = tick.price
            forming = [tick]
        elif minute_start != forming_start:
            finished = _make_candle(forming_start, forming)
            if previous_minute is not None and forming_start - previous_minute != CANDLE_SECONDS:
                completed.clear()
                detector = EventDetector(calibration.detector)
                context = None
                hour = EMPTY_HOUR_AUCTION
                continuous_minutes = 0
            completed.append(finished)
            continuous_minutes += 1
            previous_minute = forming_start
            try:
                context = context_builder.build(tuple(completed), min_tick_size)
                hour = hour_builder.build(tuple(completed), context.atr_7, min_tick_size)
            except (InsufficientFeatureData, ValueError):
                context = None
                hour = EMPTY_HOUR_AUCTION
            forming_start = minute_start
            forming_open = tick.price
            forming = [tick]
        else:
            forming.append(tick)

        if len(completed) < 8 or context is None:
            continue

        source = MarketWindow(
            completed_candles=tuple(completed)[-8:],
            forming_open_timestamp=forming_start,
            forming_open_price=forming_open,
            event_timestamp=tick.timestamp,
            forming_ticks=tuple(forming),
            min_tick_size=min_tick_size,
        )
        try:
            result = feature_builder.build(source, context=context, hour=hour)
        except (InsufficientFeatureData, ValueError):
            continue

        events = detector.detect(asset, source, result)
        if not events:
            continue
        enriched = []
        for event in events:
            tags = context_tags(event.features)
            chain = chain_memory.features(
                asset=asset,
                event_id=event.event_id,
                direction=event.event_direction,
                timestamp=event.timestamp,
                tags=tags,
            )
            enriched.append(replace(event, chain=chain))
        for event in enriched:
            chain_memory.observe_event(
                asset=asset,
                event_id=event.event_id,
                direction=event.event_direction,
                timestamp=event.timestamp,
                tags=context_tags(event.features),
            )
        events = enriched
        events_found += len(events)
        evaluations = engine.evaluate_all(events, level=1)
        for evaluation in evaluations:
            event = evaluation.event
            candidate_id = ledger.record(
                timestamp=event.timestamp,
                asset=asset,
                entry_price=event.price,
                pip_size=pip_size,
                event_id=event.event_id,
                event_direction=event.event_direction,
                reading=evaluation.reading,
                direction=evaluation.direction_label,
                score=evaluation.score,
                probability=evaluation.probability,
                calibrated=evaluation.calibrated,
                level=evaluation.level,
                min_score=evaluation.min_score,
                admitted=evaluation.admitted,
                reason=evaluation.reason,
                features=event.features,
                available_features=event.available_features,
                levels=event.levels,
                chain=event.chain,
            )
            if candidate_id is not None:
                candidates_written += 1

    ledger.close()
    return OfflineLedgerStats(
        asset=asset,
        ticks_read=ticks_read,
        continuous_minutes=continuous_minutes,
        events_found=events_found,
        candidates_written=candidates_written,
        ledger_dir=str(ledger.directory),
    )


def _merged_ticks(paths: Sequence[Path]) -> List[PriceTick]:
    import heapq

    streams = [read_capture_csv(Path(path)) for path in paths]
    return list(heapq.merge(*streams, key=lambda tick: (tick.timestamp, tick.sequence)))


def _make_candle(start_timestamp: float, ticks: Sequence[PriceTick]) -> CandleSnapshot:
    prices = [tick.price for tick in ticks]
    return CandleSnapshot(
        start_timestamp=start_timestamp,
        open=prices[0],
        high=max(prices),
        low=min(prices),
        close=prices[-1],
        tick_count=len(ticks),
        ticks=tuple(ticks),
    )


__all__ = ["OfflineLedgerStats", "build_offline_ledger"]
