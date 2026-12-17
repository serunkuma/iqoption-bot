"""Build v5 causal candidate datasets for the trained event packages.

Unlike the legacy v4 event dataset (one row per event), v5 emits one row per
candidate family (event x reading) with the canonical v5 feature mapping built
by the same function live serving uses.  Labels remain forward 60-second tick
labels; unresolved candidates are counted as missing, never invented.
"""

from __future__ import annotations

import heapq
import json
import math
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
)
from engines.data.feature_builder import MarketSnapshotBuilder
from engines.data.hour_auction import EMPTY_HOUR_AUCTION, HOUR_WINDOW_MINUTES, HourAuctionBuilder
from engines.data.shared_features import SharedCandleFeatureBuilder

from .context_card import (
    CONTEXT_CARD_SCHEMA_VERSION,
    ContextCardPolicy,
    build_context_card,
    build_event_context,
)
from .contract import EVENT_EXPIRY_SECONDS
from .event_detector import EventDetector, EventDetectorConfig
from .features import EventFeatureBuilder
from .feature_schema import READINGS_BY_EVENT
from .replay import read_capture_csv
from .trade_classification import candidate_direction
from .v5_features import (
    V5_FEATURE_NAMES,
    V5_FEATURE_SCHEMA_VERSION,
    build_v5_features,
    playbook_context_metadata,
)

V5_DATASET_SCHEMA_VERSION = 8


@dataclass(frozen=True)
class V5DatasetStats:
    ticks_read: int
    continuous_minutes: int
    events_found: int
    candidates_found: int
    samples_written: int
    samples_without_labels: int


@dataclass
class _PendingCandidate:
    expiry: float
    entry_price: float
    side: int
    pip_size: float
    max_tick_delay_seconds: float
    row: Dict[str, Any]
    resolved: bool = False
    missing: bool = False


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


def build_v5_dataset(
    *,
    asset: str,
    output_path: Path,
    pip_size: float,
    min_tick_size: float,
    tick_sources: Optional[Sequence[Tuple[str, Iterable[PriceTick]]]] = None,
    tick_files: Sequence[Path] = (),
    schedule: Any = None,
    policy: Optional[ContextCardPolicy] = None,
    detector_config: Optional[EventDetectorConfig] = None,
    provenance_source: str = "live_ticks",
    provenance_extra: Optional[Mapping[str, Any]] = None,
    max_tick_delay_seconds: float = 2.0,
    repo_root: Optional[Path | str] = None,
    on_row: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> V5DatasetStats:
    """Replay tick sources and write one validated v5 candidate row per label."""
    if not asset:
        raise ValueError("asset is required")
    if not math.isfinite(pip_size) or pip_size <= 0:
        raise ValueError("pip_size must be positive")
    if not math.isfinite(min_tick_size) or min_tick_size <= 0:
        raise ValueError("min_tick_size must be positive")
    if not math.isfinite(max_tick_delay_seconds) or max_tick_delay_seconds < 0:
        raise ValueError("max_tick_delay_seconds must be non-negative")
    if tick_sources is None:
        files = [Path(path) for path in tick_files]
        if not files:
            raise ValueError("tick_sources or tick_files are required")
        tick_sources = [(path.stem, read_capture_csv(path)) for path in files]
    if not tick_sources:
        raise ValueError("at least one tick source is required")
    output_path = Path(output_path)
    if output_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing v5 dataset: {output_path}")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_handle = output_path.open("w", encoding="utf-8")
    policy = policy or ContextCardPolicy()

    session_names = [str(name) for name, _ in tick_sources]

    def _stream(iterator: Iterable[PriceTick], source_index: int):
        for tick in iterator:
            yield (tick.timestamp, tick.sequence, source_index), tick

    streams = [
        _stream(iterator, index)
        for index, (_, iterator) in enumerate(tick_sources)
    ]
    ticks = heapq.merge(*streams, key=lambda item: item[0])

    feature_builder = EventFeatureBuilder()
    context_builder = SharedCandleFeatureBuilder()
    hour_builder = HourAuctionBuilder()
    quarter_builder = HourAuctionBuilder(min_control_minutes=15, edge_minutes=15)
    snapshot_builder = MarketSnapshotBuilder()
    detector = EventDetector(detector_config)
    completed: Deque[CandleSnapshot] = deque(maxlen=HOUR_WINDOW_MINUTES)
    forming_ticks: List[PriceTick] = []
    forming_start: Optional[float] = None
    forming_open = 0.0
    previous_minute: Optional[float] = None
    previous_tick_timestamp: Optional[float] = None
    context = None
    hour = EMPTY_HOUR_AUCTION
    quarter = EMPTY_HOUR_AUCTION
    pending: List[_PendingCandidate] = []
    stats_ticks_read = 0
    continuous_minutes = 0
    events_found = 0
    candidates_found = 0
    samples_written = 0
    samples_without_labels = 0
    playbook_meta = playbook_context_metadata(repo_root=repo_root)

    def _rebuild_context() -> None:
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

    def _write_row(row: Mapping[str, Any]) -> None:
        nonlocal samples_written
        output_handle.write(
            json.dumps(row, separators=(",", ":"), sort_keys=True, allow_nan=False)
            + "\n"
        )
        samples_written += 1
        if on_row is not None:
            on_row(dict(row))

    def _resolve_due(tick: PriceTick) -> None:
        nonlocal samples_without_labels
        still_pending: List[_PendingCandidate] = []
        for item in pending:
            if tick.timestamp < item.expiry:
                still_pending.append(item)
                continue
            if tick.timestamp - item.expiry > item.max_tick_delay_seconds:
                item.missing = True
                samples_without_labels += 1
                continue
            delta_price = float(tick.price) - float(item.entry_price)
            delta_pips = delta_price / float(item.pip_size)
            if abs(delta_pips) < 1e-12:
                outcome = "draw"
                win: Optional[bool] = None
            else:
                is_win = bool(item.side * delta_pips > 0)
                outcome = "win" if is_win else "loss"
                win = is_win
            row = dict(item.row)
            row.update(
                {
                    "delta_pips_by_expiry": {
                        str(EVENT_EXPIRY_SECONDS): float(delta_pips)
                    },
                    "label_timestamp_by_expiry": {
                        str(EVENT_EXPIRY_SECONDS): float(tick.timestamp)
                    },
                    "label_timestamp": float(tick.timestamp),
                    "exit_price": float(tick.price),
                    "delta_price": float(delta_price),
                    "delta_pips": float(delta_pips),
                    "win": win,
                    "outcome": outcome,
                }
            )
            validate_v5_training_record(row)
            _write_row(row)
        pending[:] = still_pending

    for (_, _, source_index), tick in ticks:
        if previous_tick_timestamp is not None and tick.timestamp < previous_tick_timestamp:
            raise ValueError("Tick timestamps move backwards across input files")
        previous_tick_timestamp = tick.timestamp
        stats_ticks_read += 1
        session_id = session_names[source_index]
        _resolve_due(tick)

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
            _rebuild_context()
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
        events = detector.detect(asset, source, result)
        if not events:
            continue
        for event in events:
            events_found += 1
            try:
                base_context = build_event_context(
                    snapshot, event, policy=policy, schedule=schedule
                )
            except Exception:
                base_context = None
            poc_3 = float(event.levels["poc_3"])
            for reading in READINGS_BY_EVENT[event.event_id]:
                direction_code = candidate_direction(
                    reading,
                    event.event_direction,
                    float(event.price),
                    poc_3,
                )
                if direction_code == 0:
                    continue
                direction_label = "CALL" if direction_code > 0 else "PUT"
                try:
                    card = build_context_card(
                        snapshot,
                        event,
                        context=base_context,
                        reading=reading,
                        direction=direction_label,
                        mode="trained",
                        model_opinion=None,
                        policy=policy,
                        schedule=schedule,
                    )
                except Exception:
                    continue
                features = build_v5_features(
                    event=event,
                    reading=reading,
                    direction=direction_label,
                    card=card,
                    repo_root=repo_root,
                )
                provenance: Dict[str, Any] = {
                    "source": provenance_source,
                    "observation_grid": "tick",
                    "context_card_schema_version": CONTEXT_CARD_SCHEMA_VERSION,
                    "playbook_context": playbook_meta,
                    "source_session": session_id,
                }
                if provenance_extra:
                    provenance.update(dict(provenance_extra))
                row: Dict[str, Any] = {
                    "dataset_schema_version": V5_DATASET_SCHEMA_VERSION,
                    "feature_schema_version": V5_FEATURE_SCHEMA_VERSION,
                    "asset": asset,
                    "timestamp": float(event.timestamp),
                    "event_price": float(event.price),
                    "entry_price": float(event.price),
                    "entry_timestamp": float(event.timestamp),
                    "entry_delay_seconds": 0.0,
                    "pip_size": float(pip_size),
                    "event_id": int(event.event_id),
                    "event_direction": int(event.event_direction),
                    "trigger_level": str(event.trigger_level),
                    "reading": str(reading),
                    "direction": direction_label,
                    "direction_code": int(direction_code),
                    "v5_features": dict(features),
                    "max_tick_delay_seconds": float(max_tick_delay_seconds),
                    "provenance": provenance,
                }
                candidates_found += 1
                pending.append(
                    _PendingCandidate(
                        expiry=float(event.timestamp) + float(EVENT_EXPIRY_SECONDS),
                        entry_price=float(event.price),
                        side=int(direction_code),
                        pip_size=float(pip_size),
                        max_tick_delay_seconds=float(max_tick_delay_seconds),
                        row=row,
                    )
                )

    samples_without_labels += len(pending)
    output_handle.flush()
    output_handle.close()
    return V5DatasetStats(
        ticks_read=stats_ticks_read,
        continuous_minutes=continuous_minutes,
        events_found=events_found,
        candidates_found=candidates_found,
        samples_written=samples_written,
        samples_without_labels=samples_without_labels,
    )


def _finite_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def validate_v5_training_record(record: Mapping[str, Any]) -> None:
    if not isinstance(record, Mapping):
        raise ValueError("V5 training record must be a mapping")
    if record.get("dataset_schema_version") != V5_DATASET_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported v5 dataset schema: {record.get('dataset_schema_version')!r}"
        )
    if record.get("feature_schema_version") != V5_FEATURE_SCHEMA_VERSION:
        raise ValueError(
            f"Incompatible v5 feature schema: {record.get('feature_schema_version')!r}"
        )
    if not isinstance(record.get("asset"), str) or not record["asset"]:
        raise ValueError("V5 training record asset is required")
    for field_name in ("timestamp", "event_price", "entry_price", "entry_timestamp", "pip_size"):
        if not _finite_number(record.get(field_name)):
            raise ValueError(f"V5 training record {field_name} must be finite numeric")
    if float(record["event_price"]) <= 0 or float(record["entry_price"]) <= 0:
        raise ValueError("V5 training record prices must be positive")
    if float(record["pip_size"]) <= 0:
        raise ValueError("V5 training record pip_size must be positive")
    if int(record.get("event_id") or 0) not in (1, 2, 3, 4, 5):
        raise ValueError("V5 training record event_id is invalid")
    if int(record.get("event_direction") or 0) not in (-1, 1):
        raise ValueError("V5 training record event_direction is invalid")
    if str(record.get("reading")) not in ("rotation", "continuation"):
        raise ValueError("V5 training record reading is invalid")
    if str(record.get("direction")) not in ("CALL", "PUT"):
        raise ValueError("V5 training record direction is invalid")
    if int(record.get("direction_code") or 0) != (
        1 if str(record.get("direction")) == "CALL" else -1
    ):
        raise ValueError("V5 training record direction_code does not match direction")
    features = record.get("v5_features")
    if not isinstance(features, Mapping):
        raise ValueError("V5 training record v5_features must be a mapping")
    missing = set(V5_FEATURE_NAMES) - set(features)
    extra = set(features) - set(V5_FEATURE_NAMES)
    if missing or extra:
        raise ValueError(
            "V5 training record feature keys do not match the canonical schema: "
            f"missing={sorted(missing)[:5]} extra={sorted(extra)[:5]}"
        )
    for name, value in features.items():
        if value is not None and not _finite_number(value):
            raise ValueError(f"V5 feature {name!r} must be null or finite numeric")
    labels = record.get("delta_pips_by_expiry")
    if not isinstance(labels, Mapping) or str(EVENT_EXPIRY_SECONDS) not in {
        str(key) for key in labels
    }:
        raise ValueError("V5 training record needs a 60-second label")
    if not _finite_number(labels.get(str(EVENT_EXPIRY_SECONDS))):
        raise ValueError("V5 training record 60-second label must be finite numeric")
    label_timestamps = record.get("label_timestamp_by_expiry")
    if not isinstance(label_timestamps, Mapping) or str(EVENT_EXPIRY_SECONDS) not in {
        str(key) for key in label_timestamps
    }:
        raise ValueError("V5 training record needs a 60-second label timestamp")
    if not _finite_number(label_timestamps.get(str(EVENT_EXPIRY_SECONDS))):
        raise ValueError("V5 label timestamp must be finite numeric")
    if float(label_timestamps[str(EVENT_EXPIRY_SECONDS)]) < float(
        record["entry_timestamp"]
    ) + float(EVENT_EXPIRY_SECONDS):
        raise ValueError("V5 label timestamp violates the forward-label rule")
    outcome = str(record.get("outcome") or "")
    if outcome not in ("win", "loss", "draw"):
        raise ValueError("V5 training record outcome must be win/loss/draw")
    provenance = record.get("provenance")
    if not isinstance(provenance, Mapping) or not provenance.get("source"):
        raise ValueError("V5 training record provenance source is required")


def read_v5_training_records(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                validate_v5_training_record(row)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid v5 training record at {path}:{line_number}: {exc}"
                ) from exc
            records.append(row)
    return records


__all__ = [
    "V5_DATASET_SCHEMA_VERSION",
    "V5DatasetStats",
    "build_v5_dataset",
    "read_v5_training_records",
    "validate_v5_training_record",
]
