"""Macro auction memory: one hour split into four 15-minute intervals.

The macro layer answers "where did the auction do something important" rather
than "what is the current price". It keeps a record for every 15-minute
interval (OHLC, value area, overlap with the previous interval, acceptance and
rejection of the previous edges, tails) and aggregates the last four into a
macro state.

It also keeps a coarse level memory: each interval edge is a level, and repeated
intervals around the same price form an important band with held/broke counts.

The builder is pure and reusable. It recomputes from the rolling candle window,
which is what the runtime already retains, and caches completed interval
profiles by interval start so a per-minute call stays cheap.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from engines.data.candles import CandleSnapshot
from engines.data.shared_features import ValueProfile, build_profile

INTERVAL_SECONDS = 900.0
MINUTES_PER_INTERVAL = 15
MACRO_INTERVALS = 4
HISTORY_INTERVALS = 8

INTERVAL_TYPES = frozenset(
    {"trend_up", "trend_down", "balance", "rotational", "unclear"}
)
MACRO_STATES = frozenset(
    {"trend_up", "trend_down", "balance", "failed_up", "failed_down", "unclear"}
)


@dataclass(frozen=True)
class LevelRecord:
    """One coarse price band and how often it was tested."""

    price: float
    touch_count: int
    held_count: int
    broke_count: int
    last_touch_timestamp: float

    @property
    def hold_rate(self) -> Optional[float]:
        total = self.held_count + self.broke_count
        return self.held_count / total if total else None


@dataclass(frozen=True)
class IntervalAuction:
    """One 15-minute auction interval."""

    start_timestamp: float
    end_timestamp: float
    open: float
    high: float
    low: float
    close: float
    minute_count: int
    complete: bool
    poc: Optional[float] = None
    vah: Optional[float] = None
    val: Optional[float] = None
    close_position: float = 0.5
    body_ratio: float = 0.0
    direction: int = 0
    overlap_prev: Optional[float] = None
    accepted_above_prev: bool = False
    accepted_below_prev: bool = False
    rejected_above_prev: bool = False
    rejected_below_prev: bool = False
    upper_tail_ratio: float = 0.0
    lower_tail_ratio: float = 0.0
    interval_type: str = "unclear"

    def __post_init__(self) -> None:
        prices = (self.open, self.high, self.low, self.close)
        if any(not math.isfinite(value) or value <= 0 for value in prices):
            raise ValueError("Interval OHLC must be finite and positive")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("Interval high is inconsistent with OHLC")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("Interval low is inconsistent with OHLC")
        if self.minute_count <= 0:
            raise ValueError("Interval must contain at least one minute")
        if self.complete and self.minute_count < MINUTES_PER_INTERVAL:
            raise ValueError("A complete interval needs fifteen minutes")
        if self.direction not in (-1, 0, 1):
            raise ValueError("Interval direction must be -1, 0, or 1")
        if self.interval_type not in INTERVAL_TYPES:
            raise ValueError(f"Unknown interval type: {self.interval_type}")
        if self.poc is not None and self.vah is not None and self.val is not None:
            if not (self.val <= self.poc <= self.vah):
                raise ValueError("Interval value area must satisfy val <= poc <= vah")

    @property
    def span(self) -> float:
        return self.high - self.low


@dataclass(frozen=True)
class MacroSnapshot:
    """The macro auction view built from the trailing intervals."""

    intervals: Tuple[IntervalAuction, ...] = ()
    completed: Tuple[IntervalAuction, ...] = ()
    high_1h: float = 0.0
    low_1h: float = 0.0
    poc_1h: Optional[float] = None
    vah_1h: Optional[float] = None
    val_1h: Optional[float] = None
    poc_migration_atr: Optional[float] = None
    overlap_chain: Optional[float] = None
    range_expansion: Optional[float] = None
    direction_consistency: float = 0.0
    state: str = "unclear"
    bias: int = 0
    confidence: float = 0.0
    position: float = 0.5
    reasons: Tuple[str, ...] = ()
    levels: Tuple[LevelRecord, ...] = ()

    def __post_init__(self) -> None:
        if self.state not in MACRO_STATES:
            raise ValueError(f"Unknown macro state: {self.state}")
        if self.bias not in (-1, 0, 1):
            raise ValueError("Macro bias must be -1, 0, or 1")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("Macro confidence must be in [0, 1]")
        if not 0.0 <= float(self.position) <= 1.0:
            raise ValueError("Macro position must be in [0, 1]")
        if self.high_1h and self.low_1h and self.high_1h < self.low_1h:
            raise ValueError("Macro high must not be below macro low")

    @property
    def ready(self) -> bool:
        return len(self.completed) >= 3


class MacroMemoryBuilder:
    """Build the macro auction snapshot from completed one-minute candles."""

    def __init__(
        self,
        *,
        min_interval_candles: int = MINUTES_PER_INTERVAL,
        history_intervals: int = HISTORY_INTERVALS,
        profile_cache_limit: int = 512,
    ) -> None:
        if min_interval_candles < 1:
            raise ValueError("min_interval_candles must be positive")
        if history_intervals < 1:
            raise ValueError("history_intervals must be positive")
        self._min_interval_candles = int(min_interval_candles)
        self._history_intervals = int(history_intervals)
        self._profile_cache_limit = int(profile_cache_limit)
        self._profile_cache: Dict[float, ValueProfile] = {}

    def reset(self) -> None:
        self._profile_cache.clear()

    def build(
        self,
        candles: Sequence[CandleSnapshot],
        atr_7: float,
        min_tick_size: float,
        price: Optional[float] = None,
    ) -> MacroSnapshot:
        window = tuple(candles)[-self._history_intervals * MINUTES_PER_INTERVAL :]
        if not window:
            return MacroSnapshot()
        if not math.isfinite(min_tick_size) or min_tick_size <= 0:
            raise ValueError("min_tick_size must be finite and positive")

        groups = _group_intervals(window)
        intervals: List[IntervalAuction] = []
        previous: Optional[IntervalAuction] = None
        for start, group in groups:
            auction = self._interval(start, group, previous, min_tick_size)
            intervals.append(auction)
            previous = auction

        completed = [item for item in intervals if item.complete][-MACRO_INTERVALS:]
        real_price = float(price) if price is not None else completed[-1].close if completed else window[-1].close
        return self._aggregate(intervals, completed, atr_7, min_tick_size, real_price)

    # -- interval construction ------------------------------------------------

    def _interval(
        self,
        start: float,
        group: Sequence[CandleSnapshot],
        previous: Optional[IntervalAuction],
        min_tick_size: float,
    ) -> IntervalAuction:
        open_price = float(group[0].open)
        close = float(group[-1].close)
        high = max(float(candle.high) for candle in group)
        low = min(float(candle.low) for candle in group)
        minutes = len({float(candle.start_timestamp) for candle in group})
        contiguous = (
            float(group[-1].start_timestamp) - float(group[0].start_timestamp)
            == (minutes - 1) * 60.0
        )
        complete = minutes >= self._min_interval_candles and contiguous
        span = high - low
        close_position = (close - low) / span if span > 0 else 0.5
        body_ratio = abs(close - open_price) / span if span > 0 else 0.0
        upper_tail = (high - max(open_price, close)) / span if span > 0 else 0.0
        lower_tail = (min(open_price, close) - low) / span if span > 0 else 0.0

        profile = self._profile(start, group, low, high, min_tick_size, complete)
        poc = profile.poc if profile is not None else None
        vah = profile.vah if profile is not None else None
        val = profile.val if profile is not None else None

        direction = 0
        if previous is not None:
            if high > previous.high and low > previous.low:
                direction = 1
            elif high < previous.high and low < previous.low:
                direction = -1

        overlap: Optional[float] = None
        accepted_above = accepted_below = rejected_above = rejected_below = False
        if (
            previous is not None
            and vah is not None
            and val is not None
            and previous.vah is not None
            and previous.val is not None
            and previous.vah > previous.val
        ):
            prev_high = previous.vah
            prev_low = previous.val
            intersection = max(0.0, min(vah, prev_high) - max(val, prev_low))
            union = max(vah, prev_high) - min(val, prev_low)
            overlap = intersection / union if union > 0 else None
            accepted_above = close > prev_high
            accepted_below = close < prev_low
            rejected_above = high > prev_high and close <= prev_high
            rejected_below = low < prev_low and close >= prev_low

        if body_ratio >= 0.5 and close_position >= 0.7:
            interval_type = "trend_up"
        elif body_ratio >= 0.5 and close_position <= 0.3:
            interval_type = "trend_down"
        elif body_ratio <= 0.3:
            interval_type = "balance"
        elif profile is None:
            interval_type = "unclear"
        else:
            interval_type = "rotational"

        return IntervalAuction(
            start_timestamp=start,
            end_timestamp=start + INTERVAL_SECONDS,
            open=open_price,
            high=high,
            low=low,
            close=close,
            minute_count=minutes,
            complete=complete,
            poc=poc,
            vah=vah,
            val=val,
            close_position=min(1.0, max(0.0, close_position)),
            body_ratio=min(1.0, max(0.0, body_ratio)),
            direction=direction,
            overlap_prev=overlap,
            accepted_above_prev=accepted_above,
            accepted_below_prev=accepted_below,
            rejected_above_prev=rejected_above,
            rejected_below_prev=rejected_below,
            upper_tail_ratio=min(1.0, max(0.0, upper_tail)),
            lower_tail_ratio=min(1.0, max(0.0, lower_tail)),
            interval_type=interval_type,
        )

    def _profile(
        self,
        start: float,
        group: Sequence[CandleSnapshot],
        low: float,
        high: float,
        min_tick_size: float,
        complete: bool,
    ) -> Optional[ValueProfile]:
        if complete and start in self._profile_cache:
            return self._profile_cache[start]
        ticks = tuple(tick for candle in group for tick in candle.ticks)
        if not ticks:
            return None
        bin_size = max((high - low) / 40.0, min_tick_size)
        try:
            profile = build_profile(ticks, bin_size)
        except ValueError:
            return None
        if complete:
            if len(self._profile_cache) >= self._profile_cache_limit:
                oldest = next(iter(self._profile_cache))
                self._profile_cache.pop(oldest, None)
            self._profile_cache[start] = profile
        return profile

    # -- aggregation ----------------------------------------------------------

    def _aggregate(
        self,
        intervals: Sequence[IntervalAuction],
        completed: Sequence[IntervalAuction],
        atr_7: float,
        min_tick_size: float,
        price: float,
    ) -> MacroSnapshot:
        if not completed:
            return MacroSnapshot(intervals=tuple(intervals), reasons=("no_completed_intervals",))

        high_1h = max(item.high for item in completed)
        low_1h = min(item.low for item in completed)
        pocs = [item.poc for item in completed if item.poc is not None]
        poc_migration = None
        if len(pocs) >= 2 and atr_7 > 0:
            poc_migration = (pocs[-1] - pocs[0]) / float(atr_7)

        overlaps = [item.overlap_prev for item in completed if item.overlap_prev is not None]
        overlap_chain = sum(overlaps) / len(overlaps) if overlaps else None

        first_range = completed[0].span
        last_range = completed[-1].span
        range_expansion = last_range / first_range if first_range > 0 else None

        bodies = [
            1 if item.close > item.open else -1 if item.close < item.open else 0
            for item in completed
        ]
        decisive = [value for value in bodies if value]
        if decisive:
            net = 1 if sum(decisive) > 0 else -1
            direction_consistency = sum(1 for value in decisive if value == net) / len(decisive)
        else:
            direction_consistency = 0.0

        state, bias, confidence, reasons = self._state(
            completed, poc_migration, overlap_chain, direction_consistency
        )

        width = high_1h - low_1h
        position = (price - low_1h) / width if width > 0 else 0.5
        levels = self._level_memory(completed, max(atr_7 / 20.0, min_tick_size))

        return MacroSnapshot(
            intervals=tuple(intervals),
            completed=tuple(completed),
            high_1h=high_1h,
            low_1h=low_1h,
            poc_migration_atr=poc_migration,
            overlap_chain=overlap_chain,
            range_expansion=range_expansion,
            direction_consistency=direction_consistency,
            state=state,
            bias=bias,
            confidence=confidence,
            position=min(1.0, max(0.0, position)),
            reasons=tuple(reasons),
            levels=levels,
        )

    def _state(
        self,
        completed: Sequence[IntervalAuction],
        poc_migration: Optional[float],
        overlap_chain: Optional[float],
        direction_consistency: float,
    ) -> Tuple[str, int, float, List[str]]:
        reasons = [
            f"poc_migration_atr={poc_migration:.3f}" if poc_migration is not None else "poc_migration_atr=None",
            f"overlap_chain={overlap_chain:.3f}" if overlap_chain is not None else "overlap_chain=None",
            f"direction_consistency={direction_consistency:.3f}",
        ]
        if len(completed) < 3:
            reasons.append("not_enough_completed_intervals")
            return "unclear", 0, 0.0, reasons

        last = completed[-1]
        previous = completed[-2]
        failed_up = (
            last.rejected_above_prev
            and last.close < last.open
            and previous.vah is not None
            and (last.high - previous.vah) >= 0.25 * last.span
        )
        failed_down = (
            last.rejected_below_prev
            and last.close > last.open
            and previous.val is not None
            and (previous.val - last.low) >= 0.25 * last.span
        )
        if failed_up:
            reasons.append("last_interval_rejected_above_previous_value")
            return "failed_up", -1, 0.6, reasons
        if failed_down:
            reasons.append("last_interval_rejected_below_previous_value")
            return "failed_down", 1, 0.6, reasons

        trend_ok = overlap_chain is None or overlap_chain <= 0.55
        if (
            poc_migration is not None
            and poc_migration >= 0.75
            and direction_consistency >= 0.5
            and trend_ok
        ):
            reasons.append("value_migrated_up")
            return "trend_up", 1, _trend_confidence(poc_migration, direction_consistency), reasons
        if (
            poc_migration is not None
            and poc_migration <= -0.75
            and direction_consistency >= 0.5
            and trend_ok
        ):
            reasons.append("value_migrated_down")
            return "trend_down", -1, _trend_confidence(poc_migration, direction_consistency), reasons
        if overlap_chain is not None and overlap_chain >= 0.6 and (
            poc_migration is None or abs(poc_migration) <= 0.5
        ):
            reasons.append("value_areas_overlap")
            return "balance", 0, min(1.0, overlap_chain), reasons

        reasons.append("no_clear_macro_state")
        return "unclear", 0, 0.0, reasons

    def _level_memory(
        self,
        completed: Sequence[IntervalAuction],
        bin_size: float,
    ) -> Tuple[LevelRecord, ...]:
        if bin_size <= 0:
            return ()
        records: Dict[float, List[float]] = {}
        for interval in completed:
            edges = (
                ("vah", interval.vah),
                ("val", interval.val),
                ("high", interval.high),
                ("low", interval.low),
            )
            for name, level in edges:
                if level is None:
                    continue
                key = round(float(level) / bin_size) * bin_size
                record = records.setdefault(key, [0, 0, 0, 0.0])
                record[0] += 1
                if name == "vah":
                    held = interval.close <= level
                elif name == "val":
                    held = interval.close >= level
                elif name == "high":
                    held = interval.close < level
                else:
                    held = interval.close > level
                record[1 if held else 2] += 1
                record[3] = max(record[3], interval.start_timestamp)
        ordered = sorted(
            records.items(),
            key=lambda item: (-item[1][0], item[0]),
        )[:32]
        return tuple(
            LevelRecord(
                price=price,
                touch_count=int(values[0]),
                held_count=int(values[1]),
                broke_count=int(values[2]),
                last_touch_timestamp=float(values[3]),
            )
            for price, values in ordered
        )


def _group_intervals(
    candles: Sequence[CandleSnapshot],
) -> List[Tuple[float, List[CandleSnapshot]]]:
    groups: List[Tuple[float, List[CandleSnapshot]]] = []
    for candle in candles:
        start = float(int(float(candle.start_timestamp) // INTERVAL_SECONDS) * INTERVAL_SECONDS)
        if groups and groups[-1][0] == start:
            groups[-1][1].append(candle)
        else:
            groups.append((start, [candle]))
    return groups


def _trend_confidence(poc_migration: float, direction_consistency: float) -> float:
    strength = min(1.0, abs(float(poc_migration)) / 1.5)
    return min(1.0, strength * max(0.0, float(direction_consistency)))


__all__ = [
    "HISTORY_INTERVALS",
    "INTERVAL_SECONDS",
    "INTERVAL_TYPES",
    "MACRO_INTERVALS",
    "MACRO_STATES",
    "MINUTES_PER_INTERVAL",
    "IntervalAuction",
    "LevelRecord",
    "MacroMemoryBuilder",
    "MacroSnapshot",
]
