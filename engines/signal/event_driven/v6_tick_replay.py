"""Source-aware V6 tick replay and 60-second stub candidate generator.

This is the offline simulation foundation: it streams all collected live and
synthetic ticks through the same causal context-card builder used by the V6
feature warehouse, emits a deterministic minute-grid of candidate events with
CALL/PUT arms, and resolves calibrated tick-proxy labels.

It deliberately does NOT import or invoke the live TriggerEngine, signal
runtime, execution engine, or broker bridge.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
import os
from array import array
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.data.candles import (
    CANDLE_SECONDS,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
)
from engines.data.hour_auction import EMPTY_HOUR_AUCTION, HourAuction, HourAuctionBuilder
from engines.data.shared_features import SharedCandleContext, SharedCandleFeatureBuilder
from engines.data.structure import OneHourStructureBuilder

from .context_card import (
    CONTEXT_CARD_SCHEMA_VERSION,
    ContextCardPolicy,
    build_event_context,
)
from .feature_schema import FEATURE_NAMES, OPTIONAL_FEATURES
from .features import EventFeatureBuilder, build_event_snapshot
from .path_features import atr3_from_candles, build_model_features
from .tick_walk import summarize_tick_walk
from .v6_features import V6_FEATURE_SCHEMA_VERSION, extract_v6_features
from .v6_labels import (
    EXPIRY_SECONDS,
    LABEL_CONTRACT_VERSION,
    PROXY_LATENCY_SECONDS,
    PROXY_MAX_TICK_GAP_SECONDS,
    normalize_broker_result,
    resolve_proxy_label,
)

LIVE_PROVENANCE = "live"
SYNTHETIC_PROVENANCE = "synthetic_5s"
DEFAULT_STUB_CADENCE_SECONDS = 60.0
DEFAULT_FRESHNESS_SECONDS = 2.0
DEFAULT_MIN_SPACING_SECONDS = 60.0
REPLAY_SCHEMA_VERSION = "1.0.0"

ACTIVE_CATALOG_SYMBOLS: Tuple[str, ...] = (
    "US2000_N",
    "XAUUSD_op",
    "USOUSD_op",
    "DOTUSD_OTC",
    "LTCUSD_OTC",
    "SOLUSD_OTC",
    "ETHUSD_OTC",
    "TRON_OTC",
    "HK33_N",
    "XPTUSD_OTC",
    "COFFEE_OTC",
    "EU50_N",
    "FR40_N",
    "GER30_N",
    "UK100_N",
    "AXY",
    "BTCUSD_op",
)

AUXILIARY_SYMBOLS: Tuple[str, ...] = ("DXY", "USSPX500_N")

# History directory names differ for a few assets; normalize the rest.
HISTORY_NAME_ALIASES: Dict[str, str] = {
    "HK33_N": "HONGKONG33_N",
    "EU50_N": "EURO50_N",
    "FR40_N": "FRANCE40_N",
    "GER30_N": "GERMANY30_N",
    "US2000_N": "US2000_N",
    "XAUUSD_op": "XAUUSD-op",
    "USOUSD_op": "USOUSD-op",
    "DOTUSD_OTC": "DOTUSD-OTC",
    "LTCUSD_OTC": "LTCUSD-OTC",
    "SOLUSD_OTC": "SOLUSD-OTC",
    "ETHUSD_OTC": "ETHUSD-OTC",
    "TRON_OTC": "TRON-OTC",
    "XPTUSD_OTC": "XPTUSD-OTC",
    "COFFEE_OTC": "COFFEE-OTC",
    "UK100_N": "UK100_N",
    "AXY": "AXY",
    "BTCUSD_op": "BTCUSD-op",
    "DXY": "DXY",
    "USSPX500_N": "USSPX500_N",
}


def _normal_name(value: str) -> str:
    return "".join(ch for ch in str(value or "") if ch.isalnum()).lower()


def resolve_history_name(symbol: str, history_root: Path | str) -> Optional[str]:
    """Resolve a catalog symbol to its ``data/history/assets`` folder name."""

    root = Path(history_root)
    if not root.is_dir():
        return None
    direct = HISTORY_NAME_ALIASES.get(symbol)
    if direct and (root / direct).is_dir():
        return direct
    target = _normal_name(symbol)
    for child in sorted(p for p in root.iterdir() if p.is_dir()):
        if _normal_name(child.name) == target:
            return child.name
    return None


def _q(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(number, 10) if math.isfinite(number) else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class ReplayPolicy:
    cadence_seconds: float = DEFAULT_STUB_CADENCE_SECONDS
    freshness_seconds: float = DEFAULT_FRESHNESS_SECONDS
    min_spacing_seconds: float = DEFAULT_MIN_SPACING_SECONDS
    expiry_seconds: float = EXPIRY_SECONDS
    latency_seconds: float = PROXY_LATENCY_SECONDS
    max_tick_gap_seconds: float = PROXY_MAX_TICK_GAP_SECONDS
    arms: Tuple[str, ...] = ("CALL", "PUT")
    event_id: int = 3
    reading: str = "rotation"
    trigger_level: str = "poc_3"
    recent_ticks: int = 700
    chunk_rows: int = 4000

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": REPLAY_SCHEMA_VERSION,
            "cadence_seconds": self.cadence_seconds,
            "freshness_seconds": self.freshness_seconds,
            "min_spacing_seconds": self.min_spacing_seconds,
            "expiry_seconds": self.expiry_seconds,
            "latency_seconds": self.latency_seconds,
            "max_tick_gap_seconds": self.max_tick_gap_seconds,
            "arms": list(self.arms),
            "event_id": self.event_id,
            "reading": self.reading,
            "trigger_level": self.trigger_level,
        }


def _walk_summary_stats(
    points: Sequence[Tuple[float, float]],
    *,
    trigger_time: float,
    atr3: Optional[float],
    atr7: Optional[float],
    window_seconds: float = 180.0,
) -> Dict[str, Any]:
    """Fast equivalent of ``summarize_tick_walk`` over pre-sorted points.

    ``points`` contains sorted ``(timestamp, price)`` pairs including at least
    one tick at or before ``trigger_time - window_seconds`` when available.
    """

    trigger = float(trigger_time)
    start_time = trigger - float(window_seconds)
    if not points:
        return {"available": False, "trigger": trigger, "window_seconds": window_seconds}
    times = [item[0] for item in points]
    prices_all = [item[1] for item in points]
    first_window = bisect.bisect_left(times, start_time)
    window_times = times[first_window:]
    window_prices = prices_all[first_window:]
    if not window_prices:
        return {"available": False, "trigger": trigger, "window_seconds": window_seconds}
    prior_index = bisect.bisect_right(times, start_time) - 1
    start_price = prices_all[prior_index] if prior_index >= 0 else window_prices[0]
    end_price = window_prices[-1]
    prices = [start_price, *window_prices]
    high = max(prices)
    low = min(prices)
    range_span = high - low
    net = end_price - start_price
    range_position = ((end_price - low) / range_span) if range_span > 0 else 0.5
    total_variation = sum(
        abs(prices[index] - prices[index - 1]) for index in range(1, len(prices))
    )
    efficiency = (abs(net) / total_variation) if total_variation > 0 else 0.0

    def price_at(target: float) -> Optional[float]:
        index = bisect.bisect_right(times, target) - 1
        if index < 0:
            return None
        return prices_all[index]

    sample_offsets = [-int(window_seconds) + index * 30 for index in range(int(round(window_seconds / 30.0)) + 1)]
    samples: List[Tuple[float, float]] = []
    for offset in sample_offsets:
        target = trigger + offset
        price = start_price if target <= start_time else price_at(target)
        if price is not None:
            samples.append((offset, float(price)))
    segment_changes = [
        right[1] - left[1] for left, right in zip(samples, samples[1:])
    ]
    epsilon = max(range_span * 0.01, 1e-12)
    down_segments = sum(1 for delta in segment_changes if delta < -epsilon)
    up_segments = sum(1 for delta in segment_changes if delta > epsilon)
    if range_span <= 0 or abs(net) <= max(range_span * 0.15, 0.0):
        trend_label = "ranged"
    elif net < 0:
        if down_segments >= 3 and up_segments <= 1:
            trend_label = "sold_off_persistently"
        elif up_segments >= 2:
            trend_label = "drifted_lower"
        else:
            trend_label = "sold_off"
    else:
        if up_segments >= 3 and down_segments <= 1:
            trend_label = "rallied_persistently"
        elif down_segments >= 2:
            trend_label = "drifted_higher"
        else:
            trend_label = "rallied"
    final_30_start = price_at(trigger - 30.0)
    if final_30_start is None:
        final_30_start = window_prices[0]
    final_30 = end_price - final_30_start
    a3 = float(atr3) if atr3 is not None and math.isfinite(float(atr3)) else None
    a7 = float(atr7) if atr7 is not None and math.isfinite(float(atr7)) else None
    normalized = a3 if a3 is not None and a3 > 0 else (a7 if a7 is not None and a7 > 0 else None)
    first_timestamp = window_times[0]
    last_timestamp = window_times[-1]
    span = max(last_timestamp - first_timestamp, 0.0)
    density = len(window_prices) / max(float(window_seconds), 1.0)
    deltas = [price - start_price for price in window_prices]
    max_delta = max(deltas) if deltas else 0.0
    min_delta = min(deltas) if deltas else 0.0
    base: Dict[str, Any] = {
        "available": True,
        "window_seconds": int(round(window_seconds)),
        "trigger_time": _q(trigger),
        "start_time": _q(start_time),
        "first_tick_time": _q(first_timestamp),
        "last_tick_time": _q(last_timestamp),
        "coverage_seconds": _q(span),
        "tick_count": len(window_prices),
        "tick_density_per_second": _q(density),
        "start_price": _q(start_price),
        "end_price": _q(end_price),
        "net_move_points": _q(net),
        "net_move_atr3": _q(net / normalized) if normalized else None,
        "net_move_atr7": _q(net / a7) if a7 and a7 > 0 else None,
        "high": _q(high),
        "low": _q(low),
        "range": _q(range_span),
        "range_position": _q(range_position),
        "trend_persistence": _q(efficiency),
        "trend_label": trend_label,
        "up_segments": up_segments,
        "down_segments": down_segments,
        "segment_threshold": _q(epsilon),
        "final_30s_impulse_points": _q(final_30),
        "final_30s_impulse_atr3": _q(final_30 / normalized) if normalized else None,
        "_net": net,
        "_max_delta": max_delta,
        "_min_delta": min_delta,
        "_normalized": normalized,
    }
    return base


def _walk_side_payload(stats: Mapping[str, Any], side: int) -> Dict[str, Any]:
    if not stats.get("available"):
        return {
            "available": False,
            "window_seconds": int(stats.get("window_seconds", 180)),
            "trigger_time": stats.get("trigger_time"),
            "tick_count": 0,
            "missing": ["ticks_in_window"],
        }
    payload = {k: v for k, v in stats.items() if not str(k).startswith("_")}
    side_code = 1 if int(side) > 0 else -1
    max_delta = float(stats.get("_max_delta", 0.0))
    min_delta = float(stats.get("_min_delta", 0.0))
    if side_code > 0:
        max_fav = max(0.0, max_delta)
        max_adv = min(0.0, min_delta)
    else:
        max_fav = max(0.0, -min_delta)
        max_adv = min(0.0, -max_delta)
    net = float(stats.get("_net", 0.0))
    normalized = stats.get("_normalized")
    if abs(net) <= 1e-12:
        aligned = False
        against = False
    else:
        aligned = (side_code * net) > 0
        against = not aligned
    payload["max_favorable_excursion_points"] = _q(max_fav)
    payload["max_adverse_excursion_points"] = _q(max_adv)
    payload["max_favorable_excursion_atr3"] = (
        _q(max_fav / normalized) if normalized else None
    )
    payload["max_adverse_excursion_atr3"] = (
        _q(max_adv / normalized) if normalized else None
    )
    payload["aligned_with_side"] = aligned
    payload["against_side"] = against
    return payload


class SeriesTickResolver:
    """Bisect tick lookup over one asset/source series (all days combined)."""

    def __init__(self, times: Sequence[float], prices: Sequence[float]) -> None:
        self.times = times
        self.prices = prices

    def price_at(
        self,
        asset: str,
        deadline: float,
        *,
        policy: str = "first_at_or_after",
        max_gap_seconds: Optional[float] = None,
    ) -> Tuple[Optional[float], Optional[float], str]:
        del asset
        deadline = float(deadline)
        if not self.times or not math.isfinite(deadline):
            return None, None, "missing"
        gap = (
            PROXY_MAX_TICK_GAP_SECONDS
            if max_gap_seconds is None
            else float(max_gap_seconds)
        )
        if policy == "first_at_or_after":
            index = bisect.bisect_left(self.times, deadline)
            if index >= len(self.times):
                return None, None, "missing"
            stamp = float(self.times[index])
            if stamp - deadline > gap:
                return None, None, "missing"
            return float(self.prices[index]), stamp, "series_tick_store"
        if policy == "last_at_or_before":
            index = bisect.bisect_right(self.times, deadline) - 1
            if index < 0:
                return None, None, "missing"
            stamp = float(self.times[index])
            if deadline - stamp > gap:
                return None, None, "missing"
            return float(self.prices[index]), stamp, "series_tick_store"
        raise ValueError(f"unknown lookup policy: {policy}")


def _read_tick_csv(path: Path) -> Tuple[array, array, Dict[str, Any]]:
    times = array("d")
    prices = array("d")
    rows = skipped = 0
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    prev = -math.inf
    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        header = handle.readline()
        if not header:
            return times, prices, {"rows": 0, "skipped": 0, "empty": True}
        for line in handle:
            if not line.strip():
                continue
            parts = line.rstrip("\r\n").split(",")
            if len(parts) < 2:
                skipped += 1
                continue
            try:
                ms = float(parts[0])
                price = float(parts[1])
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not math.isfinite(ms) or not math.isfinite(price) or price <= 0:
                skipped += 1
                continue
            # Support raw epoch seconds as well as milliseconds.
            stamp = ms / 1000.0 if ms > 1e11 else ms
            if stamp < prev:
                # Input files are expected ordered; keep monotonic rows only.
                skipped += 1
                continue
            rows += 1
            prev = stamp
            times.append(stamp)
            prices.append(price)
            if first_ts is None:
                first_ts = stamp
            last_ts = stamp
    return times, prices, {
        "rows": rows,
        "skipped": skipped,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "path": str(path),
        "size": path.stat().st_size,
    }


def load_source_series(
    tick_root: Path | str,
    history_root: Path | str,
    symbol: str,
    provenance: str,
) -> Tuple[array, array, Dict[str, Any]]:
    """Load one canonical asset's live or synthetic ticks across all available days."""

    tick_root_path = Path(tick_root)
    history_root_path = Path(history_root)
    times = array("d")
    prices = array("d")
    files: List[Dict[str, Any]] = []
    skipped = 0
    if provenance == LIVE_PROVENANCE:
        asset_dir = tick_root_path / symbol
        paths = sorted(asset_dir.glob("*.csv")) if asset_dir.is_dir() else []
        # Concatenate day files in date order; keep all days available.
        for path in paths:
            t, p, info = _read_tick_csv(path)
            files.append(info)
            times.extend(t)
            prices.extend(p)
            skipped += int(info.get("skipped") or 0)
    elif provenance == SYNTHETIC_PROVENANCE:
        history_name = resolve_history_name(symbol, history_root_path)
        path = (
            history_root_path / history_name / "synthetic-5s-ticks.csv"
            if history_name
            else None
        )
        if path is not None and path.is_file():
            t, p, info = _read_tick_csv(path)
            files.append(info)
            times.extend(t)
            prices.extend(p)
            skipped += int(info.get("skipped") or 0)
    else:
        raise ValueError(f"unknown provenance: {provenance}")
    # Guard against cross-day/intra-file duplicates or boundary regressions.
    if len(times) >= 2:
        clean_t = array("d")
        clean_p = array("d")
        prev = -math.inf
        for stamp, price in zip(times, prices):
            if stamp < prev:
                skipped += 1
                continue
            clean_t.append(stamp)
            clean_p.append(price)
            prev = stamp
        times, prices = clean_t, clean_p
    first_ts = float(times[0]) if times else None
    last_ts = float(times[-1]) if times else None
    meta = {
        "symbol": symbol,
        "provenance": provenance,
        "files": files,
        "rows": len(times),
        "skipped": skipped,
        "first_ts": first_ts,
        "last_ts": last_ts,
    }
    return times, prices, meta


class StubReplayState:
    """Streaming one-minute candle context and stub candidate trigger."""

    def __init__(
        self,
        *,
        symbol: str,
        provenance: str,
        min_tick_size: float,
        schedule: Any,
        policy: ReplayPolicy,
        payout_rate: float,
        auxiliary: bool,
        active_catalog: bool,
        pip_size: Optional[float] = None,
        resolver: Optional[SeriesTickResolver] = None,
    ) -> None:
        self.symbol = symbol
        self.provenance = provenance
        self.min_tick_size = float(min_tick_size)
        self.schedule = schedule
        self.policy = policy
        self.payout_rate = float(payout_rate)
        self.auxiliary = bool(auxiliary)
        self.active_catalog = bool(active_catalog)
        self.pip_size = pip_size
        self.resolver = resolver
        self.context_policy = ContextCardPolicy()
        self.feature_builder = EventFeatureBuilder()
        self.shared_builder = SharedCandleFeatureBuilder()
        self.hour_builder = HourAuctionBuilder()
        self._hour_auction_control_only = True
        self.structure_builder = OneHourStructureBuilder()
        self.completed: deque = deque(maxlen=60)
        self.forming_start: Optional[float] = None
        self.forming_ticks: List[PriceTick] = []
        self.forming_high: float = 0.0
        self.forming_low: float = 0.0
        self.forming_close: float = 0.0
        self.last_tick_ts: Optional[float] = None
        self.recent_ticks: deque = deque(maxlen=max(50, int(policy.recent_ticks)))
        self.context: Optional[SharedCandleContext] = None
        self.hour_auction = EMPTY_HOUR_AUCTION
        self.last_minute_checked: Optional[float] = None
        self.last_event_ts: Optional[float] = None
        self.sequence = 0
        self.ticks_ingested = 0
        self.events_emitted = 0
        self.warmup_skips = 0
        self.schedule_skips = 0
        self.freshness_skips = 0

    # --- schedule helper -------------------------------------------------
    def _schedule_allows(self, timestamp: float) -> bool:
        if self.schedule is None:
            return True
        try:
            is_open = bool(self.schedule.is_open(timestamp))
            entry_allowed = bool(self.schedule.entry_allowed(timestamp))
            return is_open and entry_allowed
        except (AttributeError, TypeError, ValueError):
            return True

    # --- candle / context state -----------------------------------------
    def _pending_tick(self, timestamp: float, price: float, sequence: int) -> PriceTick:
        return PriceTick(float(timestamp), float(price), int(sequence))

    def _reset_history(self) -> None:
        self.completed.clear()
        self.context = None
        self.hour_auction = EMPTY_HOUR_AUCTION
        try:
            self.structure_builder.reset()
        except Exception:
            pass

    def _rebuild_context(self) -> None:
        try:
            self.context = self.shared_builder.build(
                tuple(self.completed), self.min_tick_size
            )
        except (InsufficientFeatureData, ValueError):
            self.context = None
            self.hour_auction = EMPTY_HOUR_AUCTION
            return
        try:
            # Context cards consume control_z_1h/spell_minutes only; skip the
            # expensive hourly tick-profile edge construction in offline replay.
            window = tuple(self.completed)[-60:]
            control = self.hour_builder._control(window)
            self.hour_auction = HourAuction(
                window_minutes=len(window),
                control_z=float(control["control_z"]),
                spell_minutes=float(control["spell_minutes"]),
                rotations_per_hour=float(control["rotations_per_hour"]),
                efficiency=float(control["efficiency"]),
                control_ready=bool(control["ready"]),
                edges_ready=False,
            )
        except (InsufficientFeatureData, ValueError, AttributeError, KeyError):
            self.hour_auction = EMPTY_HOUR_AUCTION

    def _close_forming(self, closed: PriceTick) -> None:
        del closed
        if self.forming_start is None or not self.forming_ticks:
            return
        prices = [tick.price for tick in self.forming_ticks]
        candle = CandleSnapshot(
            start_timestamp=float(self.forming_start),
            open=float(prices[0]),
            high=float(max(prices)),
            low=float(min(prices)),
            close=float(prices[-1]),
            tick_count=len(prices),
            ticks=tuple(self.forming_ticks),
            source="live",
        )
        self.completed.append(candle)
        try:
            self.structure_builder.on_candle_close(
                {
                    "timestamp": candle.start_timestamp,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                }
            )
        except (TypeError, ValueError):
            pass
        self._rebuild_context()

    def _start_forming(self, minute_start: float, tick: PriceTick) -> None:
        self.forming_start = float(minute_start)
        self.forming_ticks = [tick]
        self.forming_high = tick.price
        self.forming_low = tick.price
        self.forming_close = tick.price

    def _append_forming(self, tick: PriceTick) -> None:
        self.forming_ticks.append(tick)
        if tick.price > self.forming_high:
            self.forming_high = tick.price
        if tick.price < self.forming_low:
            self.forming_low = tick.price
        self.forming_close = tick.price

    def _build_window(self, timestamp: float) -> Optional[MarketWindow]:
        if len(self.completed) < 8 or self.forming_start is None or not self.forming_ticks:
            return None
        try:
            return MarketWindow(
                completed_candles=tuple(self.completed)[-8:],
                forming_open_timestamp=float(self.forming_start),
                forming_open_price=float(self.forming_ticks[0].price),
                event_timestamp=float(timestamp),
                forming_ticks=tuple(self.forming_ticks),
                min_tick_size=self.min_tick_size,
            )
        except ValueError:
            return None

    # --- arm context card ------------------------------------------------
    def _walk_points(
        self, timestamp: float, recent: Sequence[PriceTick]
    ) -> List[Tuple[float, float]]:
        start_time = float(timestamp) - 180.0
        idx = bisect.bisect_left(recent, start_time, key=lambda item: item.timestamp)
        first = max(0, idx - 1)
        return [
            (tick.timestamp, tick.price)
            for tick in recent[first:]
            if tick.timestamp <= timestamp
        ]

    @staticmethod
    def _pre_trigger_ticks(
        recent: Sequence[PriceTick], timestamp: float
    ) -> List[PriceTick]:
        picked: List[PriceTick] = []
        for tick in reversed(recent):
            if tick.timestamp < timestamp:
                picked.append(tick)
                if len(picked) >= 5:
                    break
        picked.reverse()
        return picked

    def _build_arm_card(
        self,
        *,
        base: Mapping[str, Any],
        snapshot: Any,
        event: Any,
        direction: str,
        side: int,
        pre_ticks: Sequence[PriceTick],
        walk_stats: Mapping[str, Any],
        event_features: Mapping[str, float],
        levels: Mapping[str, float],
        atr3: float,
        atr7: float,
        range3: float,
        timestamp: float,
    ) -> Dict[str, Any]:
        walk = _walk_side_payload(walk_stats, side)
        walk["atr3_used"] = _q(atr3)
        walk["atr7_used"] = _q(atr7)
        walk["range3_used"] = _q(range3)
        path_section: Dict[str, Any] = {
            "available": False,
            "schema_version": "7.0.0",
            "path_ticks_used": 0,
            "path_context": {},
            "features": {},
        }
        if pre_ticks:
            zone = float(event_features.get("zone_3", 0.0) or 0.0)
            model_features = build_model_features(
                pre_ticks,
                side=side,
                event_direction=1,
                event_id=int(self.policy.event_id),
                reading=self.policy.reading,
                trigger_level=self.policy.trigger_level,
                zone_3=zone,
                atr3=atr3,
                atr7=atr7,
                range3=range3,
            )
            path_section = {
                "available": True,
                "schema_version": "7.0.0",
                "path_ticks_used": len(pre_ticks),
                "path_context": {
                    "atr3": _q(atr3),
                    "atr7": _q(atr7),
                    "range3": _q(range3),
                },
                "features": {
                    key: _q(value)
                    for key, value in model_features.items()
                    if not key.startswith(("event_id_", "reading_", "side_", "trigger_"))
                    and _q(value) is not None
                },
            }
        candidate = {
            "timestamp": _q(timestamp),
            "asset": self.symbol,
            "event_id": int(self.policy.event_id),
            "event_name": "centre_touch",
            "event_direction": 1,
            "trigger_level": self.policy.trigger_level,
            "entry_price": _q(float(getattr(event, "price", 0.0))),
            "reading": self.policy.reading,
            "direction": direction,
            "mode": "manual",
        }
        card: Dict[str, Any] = {
            "schema_version": CONTEXT_CARD_SCHEMA_VERSION,
            "policy_version": self.context_policy.version,
            "policy": self.context_policy.to_dict(),
            "candidate": candidate,
            "location": base["location"],
            "auction_state": base["auction_state"],
            "structure": base["structure"],
            "volatility": base["volatility"],
            "path": path_section,
            "tick_walk_180s": walk,
            "session": base["session"],
            "model_opinion": {
                "manual": None,
                "trained": None,
                "note": "input, not the decision",
            },
        }
        missing_sections = [
            name
            for name in (
                "location",
                "auction_state",
                "structure",
                "volatility",
                "path",
                "tick_walk_180s",
                "session",
            )
            if not bool((card.get(name) or {}).get("available", False))
        ]
        card["missing_sections"] = missing_sections
        card["partial"] = bool(missing_sections)
        return card

    @staticmethod
    def _family_id(card: Mapping[str, Any]) -> str:
        location = card.get("location") or {}
        position = str(location.get("position_vs_value") or "unclear")
        pos_group = (
            "inside"
            if position == "inside_value"
            else "outside"
            if position in ("above_value", "below_value")
            else "unclear"
        )
        walk = card.get("tick_walk_180s") or {}
        trend = str(walk.get("trend_label") or "unclear")
        walk_group = (
            "ranged"
            if trend == "ranged"
            else "directional"
            if trend and trend != "unclear"
            else "unclear"
        )
        return f"stub-{pos_group}-{walk_group}"

    # --- event construction ---------------------------------------------
    def _emit_event(
        self,
        timestamp: float,
        price: float,
        minute_start: float,
        recent: Sequence[PriceTick],
    ) -> List[Dict[str, Any]]:
        window = self._build_window(timestamp)
        context = self.context
        if window is None or context is None:
            return []
        try:
            fr = self.feature_builder.build(window, context, hour=self.hour_auction)
        except (InsufficientFeatureData, ValueError):
            return []
        try:
            event = build_event_snapshot(
                asset=self.symbol,
                source=window,
                result=fr,
                event_id=int(self.policy.event_id),
                event_direction=1,
                trigger_level=self.policy.trigger_level,
                event_timestamp=float(timestamp),
            )
        except (ValueError, TypeError):
            return []
        structure_snapshot = self.structure_builder.snapshot()
        snapshot = SimpleNamespace(
            source=window,
            candle_context=context,
            structure=structure_snapshot,
            hour_auction=self.hour_auction,
            event_timestamp=float(timestamp),
        )
        try:
            base = build_event_context(
                snapshot,
                event,
                policy=self.context_policy,
                schedule=self.schedule,
            )
        except (AttributeError, TypeError, ValueError):
            return []
        atr7 = float(fr.levels.get("atr_7") or context.atr_7)
        atr3 = atr3_from_candles(tuple(window.completed_candles)) or max(atr7, 1e-12)
        high3 = float(fr.levels.get("high_3") or 0.0)
        low3 = float(fr.levels.get("low_3") or 0.0)
        range3 = max(high3 - low3, atr3) if high3 > low3 else max(atr3, 1e-12)
        model_features: Dict[str, float] = {}
        for name, value in fr.features.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number):
                model_features[f"event_{name}"] = number
        for name in OPTIONAL_FEATURES:
            model_features[f"event_missing_{name}"] = 0.0 if name in fr.features else 1.0
        for index in range(1, 6):
            model_features[f"event_id_{index}"] = (
                1.0 if index == int(self.policy.event_id) else 0.0
            )
        levels = {str(k): float(v) for k, v in fr.levels.items()}
        input_features = dict(fr.features)
        walk_points = self._walk_points(float(timestamp), recent)
        walk_stats = _walk_summary_stats(
            walk_points,
            trigger_time=float(timestamp),
            atr3=atr3,
            atr7=atr7,
            window_seconds=180.0,
        )
        pre_ticks = self._pre_trigger_ticks(recent, float(timestamp))
        arm_rows: List[Dict[str, Any]] = []
        family_id: Optional[str] = None
        second_of_minute = int(round(minute_start)) // 60
        event_group_id = (
            f"stub:{self.provenance}:{self.symbol}:{int(round(minute_start))}"
        )
        session_day = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
            "%Y-%m-%d"
        )
        for direction in self.policy.arms:
            side = 1 if direction == "CALL" else -1
            card = self._build_arm_card(
                base=base,
                snapshot=snapshot,
                event=event,
                direction=direction,
                side=side,
                pre_ticks=pre_ticks,
                walk_stats=walk_stats,
                event_features=input_features,
                levels=levels,
                atr3=atr3,
                atr7=atr7,
                range3=range3,
                timestamp=timestamp,
            )
            if family_id is None:
                family_id = self._family_id(card)
            candidate_id = f"{event_group_id}:{direction}"
            candidate_input = {
                "candidate_id": candidate_id,
                "asset": self.symbol,
                "timestamp": timestamp,
                "event_id": int(self.policy.event_id),
                "reading": self.policy.reading,
                "direction": direction,
                "direction_code": side,
                "trigger_level": self.policy.trigger_level,
                "entry_price": float(price),
                "levels": levels,
                "model_features": model_features,
                "context_card": card,
            }
            features = extract_v6_features(candidate_input)
            # Label resolution uses the same calibrated proxy contract.
            label = (
                resolve_proxy_label(
                    self.resolver,
                    asset=self.symbol,
                    timestamp=timestamp,
                    entry_price=float(price),
                    direction_code=side,
                    expiry_seconds=float(self.policy.expiry_seconds),
                    latency_seconds=float(self.policy.latency_seconds),
                    max_tick_gap_seconds=float(self.policy.max_tick_gap_seconds),
                    expiry_policy="first_at_or_after",
                )
                if self.resolver is not None
                else None
            )
            outcome = label.outcome if label is not None else None
            if outcome not in ("win", "loss", "draw"):
                outcome = None
            net_return: Optional[float]
            if outcome == "win":
                net_return = self.payout_rate
            elif outcome == "loss":
                net_return = -1.0
            elif outcome == "draw":
                net_return = 0.0
            else:
                net_return = None
            row: Dict[str, Any] = {
                "asset": self.symbol,
                "provenance": self.provenance,
                "session_day": session_day,
                "timestamp": float(timestamp),
                "minute_index": int(second_of_minute),
                "event_group_id": event_group_id,
                "candidate_id": candidate_id,
                "family_id": family_id or "stub-unclear",
                "payout_rate": float(self.payout_rate),
                "outcome": outcome,
                "label_source": "tick_proxy" if outcome is not None else "missing",
                "net_return": net_return,
                "label_price": label.label_price if label is not None else None,
                "label_timestamp": label.label_timestamp if label is not None else None,
                "label_expiry": label.label_expiry if label is not None else None,
                "proxy_outcome": outcome,
                "proxy_missing": outcome is None,
                "direction": direction,
                "direction_code": side,
                "reading": self.policy.reading,
                "event_id": int(self.policy.event_id),
                "trigger_level": self.policy.trigger_level,
                "entry_price": float(price),
                "auxiliary": self.auxiliary,
                "active_catalog": self.active_catalog,
                "pip_size": self.pip_size,
                "label_contract_version": LABEL_CONTRACT_VERSION,
                "feature_schema_version": V6_FEATURE_SCHEMA_VERSION,
            }
            for key, value in features.items():
                row[str(key)] = value
            arm_rows.append(row)
        return arm_rows

    # --- tick ingestion --------------------------------------------------
    def on_tick(
        self,
        timestamp: float,
        price: float,
        sequence: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        ts = float(timestamp)
        px = float(price)
        if not math.isfinite(ts) or not math.isfinite(px) or px <= 0:
            return []
        if self.last_tick_ts is not None and ts < self.last_tick_ts:
            return []
        self.last_tick_ts = ts
        self.sequence += 1
        self.ticks_ingested += 1
        seq = int(sequence if sequence is not None else self.sequence)
        tick = PriceTick(ts, px, seq)
        self.recent_ticks.append(tick)
        minute_start = math.floor(ts / CANDLE_SECONDS) * CANDLE_SECONDS
        event_rows: List[Dict[str, Any]] = []
        if self.forming_start is None:
            self._start_forming(minute_start, tick)
        elif minute_start != self.forming_start:
            difference = minute_start - self.forming_start
            if difference == CANDLE_SECONDS:
                self._close_forming(tick)
                self._start_forming(minute_start, tick)
            else:
                # Gap: invalidate old strip, begin new continuous history.
                self._reset_history()
                self._start_forming(minute_start, tick)
        else:
            self._append_forming(tick)
        try:
            self.structure_builder.on_tick(px, ts)
        except (TypeError, ValueError):
            pass
        # Candidate check: first tick inside a fresh minute boundary.
        if self.last_minute_checked != minute_start:
            self.last_minute_checked = minute_start
            if ts - minute_start <= float(self.policy.freshness_seconds):
                if self.last_event_ts is not None and ts - self.last_event_ts < float(
                    self.policy.min_spacing_seconds
                ):
                    self.freshness_skips += 1
                elif not self._schedule_allows(ts):
                    self.schedule_skips += 1
                elif len(self.forming_ticks) >= 1:
                    recent = list(self.recent_ticks)
                    arms = self._emit_event(ts, px, minute_start, recent)
                    if arms:
                        self.last_event_ts = ts
                        self.events_emitted += 1
                        event_rows.extend(arms)
                    else:
                        self.warmup_skips += 1
            else:
                self.freshness_skips += 1
        return event_rows


class ReplayChunkWriter:
    """Write compact per-asset/source parquet chunks of arm rows."""

    META_COLUMNS: Tuple[str, ...] = (
        "asset",
        "provenance",
        "session_day",
        "timestamp",
        "minute_index",
        "event_group_id",
        "candidate_id",
        "family_id",
        "payout_rate",
        "outcome",
        "label_source",
        "net_return",
        "label_price",
        "label_timestamp",
        "label_expiry",
        "proxy_outcome",
        "proxy_missing",
        "direction",
        "direction_code",
        "reading",
        "event_id",
        "trigger_level",
        "entry_price",
        "auxiliary",
        "active_catalog",
        "pip_size",
        "label_contract_version",
        "feature_schema_version",
    )

    def __init__(
        self,
        output_dir: Path | str,
        symbol: str,
        provenance: str,
        *,
        chunk_rows: int = 4000,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.symbol = symbol
        self.provenance = provenance
        self.chunk_rows = max(200, int(chunk_rows))
        self.buffer: List[Dict[str, Any]] = []
        self.part_index = 0
        self.parts: List[str] = []
        self.rows_written = 0
        self.feature_columns: set = set()

    def add(self, rows: Iterable[Mapping[str, Any]]) -> None:
        for row in rows:
            for key in row:
                if key not in self.META_COLUMNS:
                    self.feature_columns.add(str(key))
            self.buffer.append(dict(row))
        while len(self.buffer) >= self.chunk_rows:
            self._flush_chunk(self.buffer[: self.chunk_rows])
            self.buffer = self.buffer[self.chunk_rows :]

    def _flush_chunk(self, rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        import pandas as pd
        import pyarrow as pa
        import pyarrow.parquet as pq

        df = pd.DataFrame(rows)
        for col in self.META_COLUMNS:
            if col not in df.columns:
                df[col] = None
        for col in list(df.columns):
            if col not in self.META_COLUMNS:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype("float32")
        ordered = list(self.META_COLUMNS) + sorted(
            col for col in df.columns if col not in self.META_COLUMNS
        )
        df = df[ordered]
        directory = self.output_dir / "parts" / self.provenance / self.symbol
        directory.mkdir(parents=True, exist_ok=True)
        self.part_index += 1
        path = directory / f"part-{self.part_index:05d}.parquet"
        table = pa.Table.from_pandas(df, preserve_index=False)
        pq.write_table(table, path, compression="zstd")
        self.parts.append(str(path))
        self.rows_written += len(df)

    def flush(self) -> None:
        if self.buffer:
            self._flush_chunk(self.buffer)
            self.buffer = []


def resolve_schedule_and_min_tick(
    lanes: Sequence[Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Extract per-symbol metadata from settings lanes (no schedule objects)."""

    payload: Dict[str, Dict[str, Any]] = {}
    for lane in lanes:
        symbol = str(lane.get("symbol") or "")
        if not symbol:
            continue
        payload[symbol] = {
            "min_tick_size": float(lane.get("min_tick_size") or 1e-5),
            "pip_size": lane.get("pip_size"),
            "schedule": lane.get("schedule"),
            "collect_only": bool(lane.get("collect_only", False)),
        }
    return payload


def _process_replay_segment(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Worker for one asset/source segment (picklable for ProcessPool)."""

    symbol = str(task["symbol"])
    provenance = str(task["provenance"])
    active = bool(task.get("active_catalog", False))
    auxiliary = bool(task.get("auxiliary", False))
    min_tick = float(task.get("min_tick_size") or 1e-5)
    if min_tick <= 0:
        min_tick = 1e-5
    pip_size = task.get("pip_size")
    schedule = task.get("schedule")
    payout_rate = float(task.get("payout_rate") or 0.86)
    policy: ReplayPolicy = task["policy"]  # type: ignore[assignment]
    output_dir = Path(task["output_dir"])
    times, prices, source_meta = load_source_series(
        task.get("tick_root", "data/ticks"),
        task.get("history_root", "data/history/assets"),
        symbol,
        provenance,
    )
    if not times:
        return {
            "symbol": symbol,
            "provenance": provenance,
            "active_catalog": active,
            "auxiliary": auxiliary,
            "payout_rate": payout_rate,
            "min_tick_size": min_tick,
            "source_meta": source_meta,
            "category": "empty",
            "segment": None,
            "parts": [],
        }
    if task.get("compute_hashes", True):
        for file_info in source_meta.get("files", []):
            path = Path(file_info.get("path", ""))
            if path.is_file():
                try:
                    file_info["sha256"] = _sha256(path)
                except OSError:
                    pass
    resolver = SeriesTickResolver(times, prices)
    state = StubReplayState(
        symbol=symbol,
        provenance=provenance,
        min_tick_size=min_tick,
        schedule=schedule,
        policy=policy,
        payout_rate=payout_rate,
        auxiliary=auxiliary,
        active_catalog=active,
        pip_size=pip_size,
        resolver=resolver,
    )
    writer = ReplayChunkWriter(output_dir, symbol, provenance, chunk_rows=policy.chunk_rows)
    events = 0
    labelled = 0
    missing = 0
    for index in range(len(times)):
        rows = state.on_tick(float(times[index]), float(prices[index]), index + 1)
        if not rows:
            continue
        events += 1
        for row in rows:
            if row.get("outcome") in ("win", "loss", "draw"):
                labelled += 1
            else:
                missing += 1
        writer.add(rows)
    writer.flush()
    segment = {
        "symbol": symbol,
        "provenance": provenance,
        "active_catalog": active,
        "auxiliary": auxiliary,
        "payout_rate": payout_rate,
        "files": source_meta.get("files", []),
        "rows": int(len(times)),
        "skipped": int(source_meta.get("skipped", 0)),
        "first_ts": source_meta.get("first_ts"),
        "last_ts": source_meta.get("last_ts"),
        "events": events,
        "arms": int(writer.rows_written),
        "labelled_arms": labelled,
        "missing_label_arms": missing,
        "ticks_ingested": int(state.ticks_ingested),
        "schedule_skips": int(state.schedule_skips),
        "freshness_skips": int(state.freshness_skips),
        "warmup_skips": int(state.warmup_skips),
        "parts": list(writer.parts),
    }
    return {
        "symbol": symbol,
        "provenance": provenance,
        "active_catalog": active,
        "auxiliary": auxiliary,
        "payout_rate": payout_rate,
        "min_tick_size": min_tick,
        "source_meta": source_meta,
        "category": "segment",
        "segment": segment,
        "parts": list(writer.parts),
    }


def build_replay_dataset(
    *,
    output_dir: Path | str,
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    active_symbols: Sequence[str] = ACTIVE_CATALOG_SYMBOLS,
    auxiliary_symbols: Sequence[str] = AUXILIARY_SYMBOLS,
    lane_metadata: Mapping[str, Mapping[str, Any]] | None = None,
    schedules: Mapping[str, Any] | None = None,
    payout_rates: Mapping[str, float] | None = None,
    policy: Optional[ReplayPolicy] = None,
    sources: Sequence[str] = (LIVE_PROVENANCE, SYNTHETIC_PROVENANCE),
    include_auxiliary: bool = True,
    compute_hashes: bool = True,
    limit_assets: Optional[Sequence[str]] = None,
    workers: int = 1,
) -> Dict[str, Any]:
    """Replay all selected tick sources and write compact chunk parquet files."""

    from .v6_event_dataset import load_payout_rates

    policy = policy or ReplayPolicy()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    lane_metadata = dict(lane_metadata or {})
    schedules = dict(schedules or {})
    pays = dict(payout_rates or {})
    if not pays:
        root = Path(__file__).resolve().parents[3]
        pays = load_payout_rates(root / "data" / "payouts", root / "data" / "models")
    universe: List[Tuple[str, bool, bool]] = [
        (str(s), True, False) for s in active_symbols
    ]
    if include_auxiliary:
        universe.extend((str(s), False, True) for s in auxiliary_symbols)
    if limit_assets:
        allowed = {str(s) for s in limit_assets}
        universe = [item for item in universe if item[0] in allowed]
    manifest: Dict[str, Any] = {
        "schema_version": REPLAY_SCHEMA_VERSION,
        "policy": policy.to_dict(),
        "output_dir": str(out),
        "sources": list(sources),
        "active_symbols": list(active_symbols),
        "auxiliary_symbols": list(auxiliary_symbols) if include_auxiliary else [],
        "assets": {},
        "segments": [],
        "totals": {
            "assets": 0,
            "segments": 0,
            "ticks": 0,
            "events": 0,
            "arms": 0,
            "labelled_arms": 0,
            "missing_label_arms": 0,
            "skipped_ticks": 0,
        },
    }
    tasks: List[Dict[str, Any]] = []
    all_parts: List[str] = []
    for symbol, active, auxiliary in universe:
        meta_lane = lane_metadata.get(symbol, {})
        min_tick = float(meta_lane.get("min_tick_size") or 1e-5)
        if min_tick <= 0:
            min_tick = 1e-5
        pip_size = meta_lane.get("pip_size")
        schedule = schedules.get(symbol)
        payout_rate = float(pays.get(symbol, 0.86))
        for provenance in sources:
            tasks.append(
                {
                    "symbol": symbol,
                    "provenance": provenance,
                    "active_catalog": active,
                    "auxiliary": auxiliary,
                    "min_tick_size": min_tick,
                    "pip_size": pip_size,
                    "schedule": schedule,
                    "payout_rate": payout_rate,
                    "policy": policy,
                    "output_dir": str(out),
                    "tick_root": str(tick_root),
                    "history_root": str(history_root),
                    "compute_hashes": compute_hashes,
                }
            )
    results: List[Dict[str, Any]] = []
    worker_count = max(1, int(workers))
    if worker_count > 1 and len(tasks) > 1:
        import concurrent.futures as cf

        with cf.ProcessPoolExecutor(max_workers=worker_count) as executor:
            for result in executor.map(_process_replay_segment, tasks):
                results.append(result)
    else:
        for task in tasks:
            results.append(_process_replay_segment(task))
    for result in results:
        symbol = str(result["symbol"])
        active = bool(result["active_catalog"])
        auxiliary = bool(result["auxiliary"])
        payout_rate = float(result["payout_rate"])
        min_tick = float(result["min_tick_size"])
        provenance = str(result["provenance"])
        asset_summary = manifest["assets"].setdefault(
            symbol,
            {
                "active_catalog": active,
                "auxiliary": auxiliary,
                "payout_rate": payout_rate,
                "min_tick_size": min_tick,
                "sources": {},
            },
        )
        source_meta = result.get("source_meta") or {}
        if result.get("category") != "segment":
            asset_summary["sources"][provenance] = {
                **source_meta,
                "events": 0,
                "arms": 0,
                "labelled_arms": 0,
                "missing_label_arms": 0,
            }
            continue
        segment = result["segment"]
        manifest["segments"].append(segment)
        all_parts.extend(result.get("parts") or [])
        asset_summary["sources"][provenance] = {
            "rows": int(segment.get("rows") or 0),
            "skipped": int(segment.get("skipped") or 0),
            "first_ts": segment.get("first_ts"),
            "last_ts": segment.get("last_ts"),
            "events": int(segment.get("events") or 0),
            "arms": int(segment.get("arms") or 0),
            "labelled_arms": int(segment.get("labelled_arms") or 0),
            "missing_label_arms": int(segment.get("missing_label_arms") or 0),
            "source_files": source_meta.get("files", segment.get("files", [])),
        }
        manifest["totals"]["segments"] += 1
        manifest["totals"]["ticks"] += int(segment.get("rows") or 0)
        manifest["totals"]["events"] += int(segment.get("events") or 0)
        manifest["totals"]["arms"] += int(segment.get("arms") or 0)
        manifest["totals"]["labelled_arms"] += int(segment.get("labelled_arms") or 0)
        manifest["totals"]["missing_label_arms"] += int(
            segment.get("missing_label_arms") or 0
        )
        manifest["totals"]["skipped_ticks"] += int(segment.get("skipped") or 0)
    manifest["segments"].sort(key=lambda item: (item["symbol"], item["provenance"]))
    manifest["totals"]["assets"] = len(manifest["assets"])
    # Persist manifest with part paths.
    manifest["parts"] = all_parts
    manifest_path = out / "replay_manifest.json"
    tmp = manifest_path.with_name(manifest_path.name + ".tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)
    return manifest


def load_replay_frame(
    output_dir: Path | str,
    *,
    symbols: Optional[Sequence[str]] = None,
    provenance: Optional[str] = None,
) -> Any:
    """Load replay chunk parquet files into one pandas DataFrame."""

    import pandas as pd

    root = Path(output_dir)
    files = sorted((root / "parts").rglob("*.parquet"))
    if provenance is not None:
        files = [p for p in files if p.parent.parent.name == provenance]
    if symbols is not None:
        allowed = {str(s) for s in symbols}
        files = [p for p in files if p.parent.name in allowed]
    frames = []
    for path in files:
        try:
            frames.append(pd.read_parquet(path))
        except Exception:
            continue
    if not frames:
        meta_cols = list(ReplayChunkWriter.META_COLUMNS)
        return pd.DataFrame(columns=meta_cols)
    df = pd.concat(frames, axis=0, ignore_index=True, sort=False)
    return df


def verify_synthetic_ohlc(
    history_root: Path | str,
    symbols: Sequence[str],
) -> Dict[str, Any]:
    """Check synthetic 5s tick bar OHLC against source ``candles-5s.csv``."""

    root = Path(history_root)
    report: Dict[str, Any] = {"symbols": {}, "totals": {"bars_checked": 0, "bars_matched": 0, "bars_mismatched": 0}}
    for symbol in symbols:
        history_name = resolve_history_name(symbol, root)
        if not history_name:
            report["symbols"][symbol] = {"status": "missing_history"}
            continue
        candles_path = root / history_name / "candles-5s.csv"
        ticks_path = root / history_name / "synthetic-5s-ticks.csv"
        if not candles_path.is_file() or not ticks_path.is_file():
            report["symbols"][symbol] = {"status": "missing_files"}
            continue
        candles: Dict[int, Tuple[float, float, float, float]] = {}
        with candles_path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            handle.readline()
            for line in handle:
                parts = line.rstrip("\r\n").split(",")
                if len(parts) < 5:
                    continue
                try:
                    start = int(round(float(parts[0]) / 5.0) * 5)
                    candles[start] = (
                        float(parts[2]),
                        float(parts[3]),
                        float(parts[4]),
                        float(parts[5]),
                    )
                except (TypeError, ValueError):
                    continue
        checked = matched = mismatched = without_candle = 0
        max_diff = 0.0
        examples: List[Dict[str, Any]] = []
        current_bucket: Optional[int] = None
        op = hi = lo = cl = 0.0

        def _compare(bucket: int) -> None:
            nonlocal checked, matched, mismatched, without_candle, max_diff
            source = candles.get(bucket)
            if source is None:
                without_candle += 1
                return
            checked += 1
            diffs = [abs(op - source[0]), abs(hi - source[1]), abs(lo - source[2]), abs(cl - source[3])]
            diff = max(diffs)
            max_diff = max(max_diff, diff)
            if all(
                abs(a - b) <= max(1e-6, 1e-7 * max(abs(a), abs(b)))
                for a, b in zip((op, hi, lo, cl), source)
            ):
                matched += 1
            else:
                mismatched += 1
                if len(examples) < 3:
                    examples.append(
                        {
                            "bucket": bucket,
                            "ticks": [round(op, 8), round(hi, 8), round(lo, 8), round(cl, 8)],
                            "candles": list(source),
                        }
                    )

        with ticks_path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            handle.readline()
            for line in handle:
                parts = line.rstrip("\r\n").split(",")
                if len(parts) < 2:
                    continue
                try:
                    ms = float(parts[0])
                    price = float(parts[1])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ms) or not math.isfinite(price) or price <= 0:
                    continue
                stamp = ms / 1000.0 if ms > 1e11 else ms
                # Synthetic closing ticks land exactly on the bar end boundary;
                # attribute exact boundaries to the preceding 5s bar.
                bucket = int(math.floor((stamp - 1e-6) / 5.0)) * 5
                if current_bucket is None:
                    current_bucket = bucket
                    op = hi = lo = cl = price
                elif bucket != current_bucket:
                    _compare(current_bucket)
                    current_bucket = bucket
                    op = hi = lo = cl = price
                else:
                    hi = max(hi, price)
                    lo = min(lo, price)
                    cl = price
            if current_bucket is not None:
                _compare(current_bucket)
        info = {
            "status": "ok" if mismatched == 0 and checked > 0 else "mismatch",
            "bars_checked": checked,
            "bars_matched": matched,
            "bars_mismatched": mismatched,
            "bars_without_candle": without_candle,
            "max_abs_diff": round(max_diff, 10),
            "mismatch_examples": examples,
        }
        report["symbols"][symbol] = info
        report["totals"]["bars_checked"] += checked
        report["totals"]["bars_matched"] += matched
        report["totals"]["bars_mismatched"] += mismatched
    checked_total = report["totals"]["bars_checked"]
    report["totals"]["match_rate"] = (
        round(report["totals"]["bars_matched"] / checked_total, 6)
        if checked_total
        else None
    )
    return report


__all__ = [
    "ACTIVE_CATALOG_SYMBOLS",
    "AUXILIARY_SYMBOLS",
    "HISTORY_NAME_ALIASES",
    "LIVE_PROVENANCE",
    "REPLAY_SCHEMA_VERSION",
    "ReplayChunkWriter",
    "ReplayPolicy",
    "SYNTHETIC_PROVENANCE",
    "SeriesTickResolver",
    "StubReplayState",
    "build_replay_dataset",
    "load_replay_frame",
    "load_source_series",
    "resolve_history_name",
    "resolve_schedule_and_min_tick",
    "verify_synthetic_ohlc",
]
