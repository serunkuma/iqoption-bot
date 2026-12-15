"""Replay captured ticks into auction events and forward labels."""

from __future__ import annotations

import csv
import heapq
import math
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
)
from engines.data.hour_auction import EMPTY_HOUR_AUCTION, HOUR_WINDOW_MINUTES, HourAuctionBuilder
from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.shared_features import SharedCandleFeatureBuilder

from .dataset import append_training_record, event_training_record
from .event_detector import EventDetector, EventDetectorConfig
from .features import EventFeatureBuilder
from .filter_features import FilterFeatureBuilder, FilterFeatureResult
from .labels import EXPIRY_SECONDS
from .path_features import path_context_from_source


@dataclass(frozen=True)
class ReplayStats:
    ticks_read: int
    continuous_minutes: int
    events_found: int
    samples_written: int
    samples_without_labels: int


@dataclass
class _PendingEvent:
    event: object
    pip_size: float
    max_tick_delay_seconds: float
    filter_result: FilterFeatureResult
    session_id: str
    path_ticks: Sequence[Mapping[str, object]] = field(default_factory=tuple)
    path_context: Mapping[str, object] = field(default_factory=dict)
    entry_delay_seconds: float = 0.0
    entry_price: Optional[float] = None
    entry_timestamp: Optional[float] = None
    entry_missing: bool = False
    labels: Dict[int, float] = field(default_factory=dict)
    label_timestamps: Dict[int, float] = field(default_factory=dict)
    missing: set = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.entry_delay_seconds <= 0.0:
            self.entry_price = float(self.event.price)
            self.entry_timestamp = float(self.event.timestamp)

    def update(self, tick: PriceTick) -> bool:
        if self.entry_timestamp is None and not self.entry_missing:
            due = self.event.timestamp + self.entry_delay_seconds
            if tick.timestamp < due:
                return False
            if tick.timestamp - due > self.max_tick_delay_seconds:
                self.entry_missing = True
                self._mark_all_missing()
                return True
            self.entry_timestamp = tick.timestamp
            self.entry_price = tick.price
        if self.entry_timestamp is None:
            return False
        for expiry in EXPIRY_SECONDS:
            if expiry in self.labels or expiry in self.missing:
                continue
            deadline = self.entry_timestamp + expiry
            if tick.timestamp < deadline:
                continue
            if tick.timestamp - deadline <= self.max_tick_delay_seconds:
                self.labels[expiry] = (tick.price - self.entry_price) / self.pip_size
                self.label_timestamps[expiry] = tick.timestamp
            else:
                self.missing.add(expiry)
        return len(self.labels) + len(self.missing) == len(EXPIRY_SECONDS)

    def _mark_all_missing(self) -> None:
        for expiry in EXPIRY_SECONDS:
            self.missing.add(expiry)

    def finish(self) -> None:
        if self.entry_timestamp is None:
            self.entry_missing = True
        for expiry in EXPIRY_SECONDS:
            if expiry not in self.labels:
                self.missing.add(expiry)

    def to_record(self, provenance=None):
        from .labels import ForwardLabels

        payload = dict(provenance or {"source": "event_replay"})
        payload["session_id"] = self.session_id
        return event_training_record(
            self.event,
            self.pip_size,
            ForwardLabels(
                delta_pips_by_expiry=self.labels,
                label_timestamp_by_expiry=self.label_timestamps,
                missing_expiries=tuple(sorted(self.missing)),
                max_tick_delay_seconds=self.max_tick_delay_seconds,
                entry_price=self.entry_price,
                entry_timestamp=self.entry_timestamp,
                entry_delay_seconds=self.entry_delay_seconds,
            ),
            filter_result=self.filter_result,
            provenance=payload,
            path_ticks=self.path_ticks,
            path_context=self.path_context,
        )


def read_capture_csv(path: Path) -> Iterator[PriceTick]:
    """Read epoch_ns or timestamp_ns tick captures with bid/ask."""
    previous_timestamp = None
    with path.open("r", encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if not reader.fieldnames:
            raise ValueError(f"{path} has no header")
        timestamp_column = (
            "epoch_ns"
            if "epoch_ns" in reader.fieldnames
            else "timestamp_ns"
            if "timestamp_ns" in reader.fieldnames
            else "received_at_ms"
            if "received_at_ms" in reader.fieldnames
            else None
        )
        divisor = 1_000_000_000.0 if timestamp_column in ("epoch_ns", "timestamp_ns") else 1000.0
        required = {"bid", "ask"}
        if timestamp_column is None or not required.issubset(reader.fieldnames):
            raise ValueError(
                f"{path} must have epoch_ns/timestamp_ns/received_at_ms,bid,ask columns"
            )
        has_sequence = "sequence" in reader.fieldnames
        for line_number, row in enumerate(reader, start=2):
            try:
                timestamp = int(row[timestamp_column]) / divisor
                bid = float(row["bid"])
                ask = float(row["ask"])
                sequence = int(row["sequence"]) if has_sequence else line_number
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid tick at {path}:{line_number}") from exc
            if not math.isfinite(timestamp) or not math.isfinite(bid) or not math.isfinite(ask):
                raise ValueError(f"Non-finite tick at {path}:{line_number}")
            if bid <= 0 or ask <= 0:
                raise ValueError(f"Non-positive price at {path}:{line_number}")
            if previous_timestamp is not None and timestamp < previous_timestamp:
                raise ValueError(f"Ticks move backwards in {path} at line {line_number}")
            previous_timestamp = timestamp
            yield PriceTick(timestamp, (bid + ask) / 2.0, sequence)


def build_event_dataset(
    tick_files: Sequence[Path] = (),
    output_path: Path = Path("event.jsonl"),
    asset: str = "",
    pip_size: float = 0.0,
    min_tick_size: float = 0.0,
    max_tick_delay_seconds: float = 2.0,
    detector_config: Optional[EventDetectorConfig] = None,
    provenance: Optional[Mapping[str, object]] = None,
    entry_delay_seconds: float = 0.0,
    tick_sources: Optional[Sequence[Tuple[str, Iterable[PriceTick]]]] = None,
) -> ReplayStats:
    if tick_sources is None:
        if not tick_files:
            raise ValueError("At least one tick-capture file is required")
        tick_sources = [
            (Path(path).stem, read_capture_csv(Path(path))) for path in tick_files
        ]
    if not tick_sources:
        raise ValueError("At least one tick source is required")
    if not asset:
        raise ValueError("Asset must not be empty")
    if not math.isfinite(pip_size) or pip_size <= 0:
        raise ValueError("Pip size must be finite and positive")
    if not math.isfinite(min_tick_size) or min_tick_size <= 0:
        raise ValueError("Minimum tick size must be finite and positive")
    if not math.isfinite(max_tick_delay_seconds) or max_tick_delay_seconds < 0:
        raise ValueError("Maximum tick delay must be finite and non-negative")
    if not math.isfinite(entry_delay_seconds) or entry_delay_seconds < 0:
        raise ValueError("Entry delay must be finite and non-negative")
    if output_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing dataset: {output_path}")

    session_names = [str(name) for name, _ in tick_sources]

    def _source_stream(iterator: Iterable[PriceTick], source_index: int):
        for tick in iterator:
            yield (tick.timestamp, tick.sequence, source_index), tick

    streams = [
        _source_stream(iterator, index)
        for index, (_, iterator) in enumerate(tick_sources)
    ]
    ticks = heapq.merge(*streams, key=lambda item: item[0])
    feature_builder = EventFeatureBuilder()
    context_builder = SharedCandleFeatureBuilder()
    hour_builder = HourAuctionBuilder()
    quarter_builder = HourAuctionBuilder(min_control_minutes=15, edge_minutes=15)
    snapshot_builder = MarketSnapshotBuilder()
    filter_builder = FilterFeatureBuilder()
    detector = EventDetector(detector_config)
    completed: Deque[CandleSnapshot] = deque(maxlen=HOUR_WINDOW_MINUTES)
    forming_ticks: List[PriceTick] = []
    forming_start = None
    forming_open = 0.0
    previous_minute = None
    previous_tick_timestamp = None
    context = None
    hour = EMPTY_HOUR_AUCTION
    quarter = EMPTY_HOUR_AUCTION
    pending: List[_PendingEvent] = []
    ticks_read = 0
    continuous_minutes = 0
    events_found = 0
    samples_written = 0
    samples_without_labels = 0

    def rebuild_context() -> None:
        nonlocal context, hour, quarter
        try:
            context = context_builder.build(tuple(completed), min_tick_size)
        except (InsufficientFeatureData, ValueError):
            context = None
            hour = EMPTY_HOUR_AUCTION
            quarter = EMPTY_HOUR_AUCTION
            return
        try:
            hour = hour_builder.build(tuple(completed), context.atr_7, min_tick_size)
        except (InsufficientFeatureData, ValueError):
            hour = EMPTY_HOUR_AUCTION
        try:
            window = tuple(completed)[-15:]
            tick_covered = tuple(candle for candle in window if candle.ticks)
            quarter = quarter_builder.build(
                tick_covered, context.atr_7, min_tick_size
            )
        except (InsufficientFeatureData, ValueError):
            quarter = EMPTY_HOUR_AUCTION

    def write_ready(ready: Iterable[_PendingEvent]) -> None:
        nonlocal samples_written, samples_without_labels
        for pending_event in ready:
            if not pending_event.labels:
                samples_without_labels += 1
                continue
            append_training_record(output_path, pending_event.to_record(provenance))
            samples_written += 1

    for (_, _, source_index), tick in ticks:
        if previous_tick_timestamp is not None and tick.timestamp < previous_tick_timestamp:
            raise ValueError("Tick timestamps move backwards across input files")
        previous_tick_timestamp = tick.timestamp
        ticks_read += 1
        session_id = session_names[source_index]

        ready_pending = []
        for pending_event in pending:
            if pending_event.update(tick):
                ready_pending.append(pending_event)
        if ready_pending:
            ready_ids = {id(event) for event in ready_pending}
            pending = [event for event in pending if id(event) not in ready_ids]
            write_ready(ready_pending)

        minute_start = math.floor(tick.timestamp / CANDLE_SECONDS) * CANDLE_SECONDS
        if forming_start is None:
            forming_start = minute_start
            forming_open = tick.price
            forming_ticks = [tick]
        elif minute_start != forming_start:
            finished = _make_candle(forming_start, forming_ticks)
            if previous_minute is not None and forming_start - previous_minute != CANDLE_SECONDS:
                completed.clear()
                detector = EventDetector(detector_config)
                context = None
                hour = EMPTY_HOUR_AUCTION
                quarter = EMPTY_HOUR_AUCTION
                continuous_minutes = 0
            completed.append(finished)
            continuous_minutes += 1
            previous_minute = forming_start
            rebuild_context()
            forming_start = minute_start
            forming_open = tick.price
            forming_ticks = [tick]
        else:
            forming_ticks.append(tick)

        if len(completed) < 8 or context is None:
            continue

        source = MarketWindow(
            completed_candles=tuple(completed)[-8:],
            forming_open_timestamp=forming_start,
            forming_open_price=forming_open,
            event_timestamp=tick.timestamp,
            forming_ticks=tuple(forming_ticks),
            min_tick_size=min_tick_size,
        )
        try:
            result = feature_builder.build(source, context=context, hour=hour)
        except (InsufficientFeatureData, ValueError):
            continue
        try:
            snapshot = snapshot_builder.build(
                source,
                context=context,
                hour_auction=hour,
                quarter_auction=quarter,
            )
        except (InsufficientFeatureData, ValueError):
            continue
        for event in detector.detect(asset, source, result):
            path = path_context_from_source(
                source, float(event.timestamp), levels=result.levels
            )
            try:
                filter_result = filter_builder.build(
                    snapshot,
                    result.features,
                    event_id=event.event_id,
                    event_direction=event.event_direction,
                    trigger_level=event.trigger_level,
                    reading="rotation",
                    side=0,
                )
            except (InsufficientFeatureData, ValueError):
                continue
            pending.append(
                _PendingEvent(
                    event=event,
                    pip_size=pip_size,
                    max_tick_delay_seconds=max_tick_delay_seconds,
                    filter_result=filter_result,
                    session_id=session_id,
                    path_ticks=path["path_ticks"],
                    path_context=path["path_context"],
                    entry_delay_seconds=entry_delay_seconds,
                )
            )
            events_found += 1

    for pending_event in pending:
        pending_event.finish()
    write_ready(pending)
    return ReplayStats(
        ticks_read=ticks_read,
        continuous_minutes=continuous_minutes,
        events_found=events_found,
        samples_written=samples_written,
        samples_without_labels=samples_without_labels,
    )


def _make_candle(start_timestamp: float, ticks: Sequence[PriceTick]) -> CandleSnapshot:
    if not ticks:
        raise ValueError("Cannot create a completed candle without ticks")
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


__all__ = ["ReplayStats", "build_event_dataset", "read_capture_csv"]
