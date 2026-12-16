"""Causal candidate scan that attaches the context card to tick replay rows.

Used by the offline playbook creation tool to build a compact, labelled
discovery corpus from the synthetic/live tick files.  The scan uses the same
event builder, snapshot, and context-card code as live serving.
"""

from __future__ import annotations

import heapq
import math
from collections import Counter, deque
from dataclasses import dataclass, field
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
from .event_detector import EventDetector, EventDetectorConfig
from .feature_schema import READINGS_BY_EVENT
from .features import EventFeatureBuilder
from .replay import read_capture_csv
from .trade_classification import candidate_direction


@dataclass
class PlaybookScanStats:
    ticks_read: int = 0
    events_found: int = 0
    candidates_found: int = 0
    candidates_emitted: int = 0
    missing_labels: int = 0
    families: Dict[str, int] = field(default_factory=dict)


@dataclass
class _PendingCandidate:
    expiry: float
    entry_price: float
    side: int
    pip_size: float
    max_tick_delay: float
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


def _q(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, 10)


def _flatten_card(
    card: Mapping[str, Any],
    *,
    asset: str,
    event: Any,
    reading: str,
    direction: str,
    pip_size: float,
    provenance: str,
    split: str,
    source_session: str,
) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "asset": asset,
        "timestamp": float(event.timestamp),
        "day": _day_utc(float(event.timestamp)),
        "split": split,
        "provenance": provenance,
        "source_session": source_session,
        "event_id": int(event.event_id),
        "reading": reading,
        "direction": str(direction).upper(),
        "trigger_level": str(event.trigger_level),
        "entry_price": float(event.price),
        "pip_size": float(pip_size),
        "context_card_schema_version": card.get("schema_version"),
        "policy_version": card.get("policy_version"),
        "card_missing_sections": ",".join(card.get("missing_sections") or []),
        "structure.poc_migration_3v7": _q(
            (event.features or {}).get("poc_migration_3v7")
        ),
        "structure.va_overlap_3v7": _q((event.features or {}).get("va_overlap_3v7")),
    }
    # Event features are retained for audit and for future v5 feature work.
    for key, value in (event.features or {}).items():
        number = _q(value)
        if number is not None:
            row[f"event_feature.{key}"] = number
    for key, value in (event.levels or {}).items():
        number = _q(value)
        if number is not None:
            row[f"event_level.{key}"] = number
    location = card.get("location") or {}
    row["location.available"] = bool(location.get("available"))
    row["location.position_vs_value"] = location.get("position_vs_value")
    row["location.zone_3"] = _q(location.get("zone_3"))
    row["location.outside_value_atr"] = _q(location.get("outside_value_atr"))
    row["location.range_pos_8"] = _q(location.get("range_pos_8"))
    row["location.trigger_level"] = location.get("trigger_level")
    row["location.at_level_json"] = _json(location.get("at_level") or [])
    for key, value in (location.get("distances_atr") or {}).items():
        row[f"location.distances_atr.{key}"] = _q(value)
    for key, value in (location.get("distances") or {}).items():
        row[f"location.distances.{key}"] = _q(value)
    for key in ("poc_3", "vah_3", "val_3", "high_3", "low_3", "high_7", "low_7", "atr_7"):
        number = _q((location.get("levels") or {}).get(key))
        if number is not None:
            row[f"location.level.{key}"] = number
    auction = card.get("auction_state") or {}
    row["auction_state.available"] = bool(auction.get("available"))
    row["auction_state.label"] = auction.get("label")
    row["auction_state.rule_id"] = auction.get("rule_id")
    row["auction_state.explanation"] = auction.get("explanation")
    for key, value in (auction.get("evidence") or {}).items():
        number = _q(value)
        if number is not None:
            row[f"auction_state.evidence.{key}"] = number
    structure = card.get("structure") or {}
    row["structure.available"] = bool(structure.get("available"))
    row["structure.short_term"] = structure.get("short_term")
    row["structure.breakout_state"] = structure.get("breakout_state")
    row["structure.failed_breakout"] = bool(structure.get("failed_breakout"))
    row["structure.rule_id"] = structure.get("rule_id")
    row["structure.breakout_rule_id"] = structure.get("breakout_rule_id")
    one_hour = structure.get("one_hour") or {}
    row["structure.one_hour.ready"] = bool(one_hour.get("ready"))
    row["structure.one_hour.break_state"] = one_hour.get("break_state")
    row["structure.one_hour.break_direction"] = one_hour.get("break_direction")
    row["structure.one_hour.source"] = one_hour.get("source")
    volatility = card.get("volatility") or {}
    row["volatility.available"] = bool(volatility.get("available"))
    row["volatility.state"] = volatility.get("state")
    row["volatility.rule_id"] = volatility.get("rule_id")
    for key in (
        "atr_7",
        "atr_7_pct_price",
        "range_3_atr",
        "recent_range_ratio",
        "recent_tr_avg",
        "prior_tr_avg",
    ):
        row[f"volatility.{key}"] = _q(volatility.get(key))
    path = card.get("path") or {}
    row["path.available"] = bool(path.get("available"))
    row["path.schema_version"] = path.get("schema_version")
    row["path.path_ticks_used"] = path.get("path_ticks_used")
    for key, value in (path.get("features") or {}).items():
        number = _q(value)
        if number is not None:
            row[f"path_feature.{key}"] = number
    walk = card.get("tick_walk_180s") or {}
    row["tick_walk_180s.available"] = bool(walk.get("available"))
    row["tick_walk_180s.window_seconds"] = walk.get("window_seconds")
    for key in (
        "tick_count",
        "tick_density_per_second",
        "start_price",
        "end_price",
        "net_move_points",
        "net_move_atr3",
        "high",
        "low",
        "range",
        "range_position",
        "trend_persistence",
        "trend_label",
        "final_30s_impulse_points",
        "final_30s_impulse_atr3",
        "max_favorable_excursion_points",
        "max_adverse_excursion_points",
        "max_favorable_excursion_atr3",
        "max_adverse_excursion_atr3",
        "coverage_seconds",
    ):
        value = walk.get(key)
        if isinstance(value, bool) or value is None or isinstance(value, str):
            row[f"tick_walk_180s.{key}"] = value
        else:
            row[f"tick_walk_180s.{key}"] = _q(value)
    row["tick_walk_180s.aligned_with_side"] = walk.get("aligned_with_side")
    row["tick_walk_180s.against_side"] = walk.get("against_side")
    net_atr = _q(walk.get("net_move_atr3"))
    row["tick_walk_180s.abs_net_move_atr3"] = abs(net_atr) if net_atr is not None else None
    session = card.get("session") or {}
    row["session.available"] = bool(session.get("available"))
    row["session.phase"] = session.get("phase")
    row["session.rule_id"] = session.get("rule_id")
    row["session.schedule_available"] = bool(session.get("schedule_available"))
    row["session.is_open"] = session.get("is_open")
    row["session.entry_allowed"] = session.get("entry_allowed")
    row["session.minutes_since_open"] = _q(session.get("minutes_since_open"))
    row["session.minutes_to_close"] = _q(session.get("minutes_to_close"))
    row["session.weekday"] = session.get("weekday")
    row["session.local"] = session.get("local")
    return row


def _json(value: Any) -> str:
    import json

    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


def _day_utc(timestamp: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime("%Y-%m-%d")


def scan_tick_sources(
    asset: str,
    tick_sources: Sequence[Tuple[str, Iterable[PriceTick]]],
    *,
    pip_size: float,
    min_tick_size: float,
    provenance: str,
    split: str,
    schedule: Any = None,
    policy: Optional[ContextCardPolicy] = None,
    detector_config: Optional[EventDetectorConfig] = None,
    max_tick_delay_seconds: float = 2.0,
    on_row: Callable[[Dict[str, Any]], None],
) -> PlaybookScanStats:
    """Scan tick sources and emit one compact card row per resolved candidate."""
    if not asset:
        raise ValueError("asset is required")
    if pip_size <= 0 or min_tick_size <= 0:
        raise ValueError("pip_size and min_tick_size must be positive")
    if not tick_sources:
        raise ValueError("at least one tick source is required")
    policy = policy or ContextCardPolicy()

    def _stream(iterator: Iterable[PriceTick], source_index: int):
        for tick in iterator:
            yield (tick.timestamp, tick.sequence, source_index), tick

    streams = [
        _stream(iterator, index)
        for index, (_, iterator) in enumerate(tick_sources)
    ]
    ticks = heapq.merge(*streams, key=lambda item: item[0])
    session_names = [str(name) for name, _ in tick_sources]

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
    pending: Deque[_PendingCandidate] = deque()
    stats = PlaybookScanStats()
    families: Counter[str] = Counter()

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
            quarter = quarter_builder.build(tick_covered, context.atr_7, min_tick_size)
        except (InsufficientFeatureData, ValueError):
            quarter = EMPTY_HOUR_AUCTION

    def _resolve_due(tick: PriceTick) -> None:
        nonlocal stats
        while pending and pending[0].expiry <= tick.timestamp:
            item = pending.popleft()
            if item.entry_price <= 0 or item.pip_size <= 0:
                stats.missing_labels += 1
                continue
            if tick.timestamp - item.expiry > item.max_tick_delay:
                stats.missing_labels += 1
                continue
            delta_price = float(tick.price) - float(item.entry_price)
            delta_pips = delta_price / float(item.pip_size)
            if abs(delta_pips) < 1e-12:
                win: Optional[bool] = None
                outcome = "draw"
            else:
                win = bool(item.side * delta_pips > 0)
                outcome = "win" if win else "loss"
            row = dict(item.row)
            row.update(
                {
                    "label_timestamp": float(tick.timestamp),
                    "exit_price": float(tick.price),
                    "delta_price": delta_price,
                    "delta_pips": delta_pips,
                    "win": win,
                    "outcome": outcome,
                    "missing": False,
                }
            )
            stats.candidates_emitted += 1
            on_row(row)

    for (_, _, source_index), tick in ticks:
        if previous_tick_timestamp is not None and tick.timestamp < previous_tick_timestamp:
            raise ValueError("Tick timestamps move backwards across input files")
        previous_tick_timestamp = tick.timestamp
        stats.ticks_read += 1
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
            completed.append(finished)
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
            stats.events_found += 1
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
                        mode="playbook",
                        model_opinion=None,
                        policy=policy,
                        schedule=schedule,
                    )
                except Exception:
                    continue
                row = _flatten_card(
                    card,
                    asset=asset,
                    event=event,
                    reading=reading,
                    direction=direction_label,
                    pip_size=pip_size,
                    provenance=provenance,
                    split=split,
                    source_session=session_id,
                )
                family = f"{event.event_id}:{reading}"
                families[family] += 1
                stats.candidates_found += 1
                pending.append(
                    _PendingCandidate(
                        expiry=float(event.timestamp) + 60.0,
                        entry_price=float(event.price),
                        side=int(direction_code),
                        pip_size=float(pip_size),
                        max_tick_delay=float(max_tick_delay_seconds),
                        row=row,
                    )
                )
    stats.missing_labels += len(pending)
    stats.families = dict(sorted(families.items()))
    return stats


def scan_tick_files(
    asset: str,
    tick_files: Sequence[Any],
    *,
    pip_size: float,
    min_tick_size: float,
    provenance: str,
    split: str,
    schedule: Any = None,
    policy: Optional[ContextCardPolicy] = None,
    detector_config: Optional[EventDetectorConfig] = None,
    max_tick_delay_seconds: float = 2.0,
    on_row: Callable[[Dict[str, Any]], None],
) -> PlaybookScanStats:
    from pathlib import Path

    files = [Path(path) for path in tick_files]
    sources = [(path.stem, read_capture_csv(path)) for path in files]
    return scan_tick_sources(
        asset,
        sources,
        pip_size=pip_size,
        min_tick_size=min_tick_size,
        provenance=provenance,
        split=split,
        schedule=schedule,
        policy=policy,
        detector_config=detector_config,
        max_tick_delay_seconds=max_tick_delay_seconds,
        on_row=on_row,
    )


__all__ = ["PlaybookScanStats", "scan_tick_sources", "scan_tick_files"]
