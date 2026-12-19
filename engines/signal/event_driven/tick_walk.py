"""Causal pre-trigger tick-walk summary.

The context card and the offline trade reconstruction both need the same
pre-trigger walk metrics.  Everything here uses only ticks with
``timestamp <= trigger_time`` and is causal by construction.
"""

from __future__ import annotations

import bisect
import math
from typing import Any, Dict, Iterable, Optional, Sequence

DEFAULT_TICK_WALK_SECONDS = 180.0


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _tick_time(tick: Any) -> Optional[float]:
    if isinstance(tick, dict):
        return _finite(tick.get("timestamp", tick.get("timestamp_ms", tick.get("t"))))
    if isinstance(tick, (tuple, list)) and len(tick) >= 2:
        return _finite(tick[0])
    if hasattr(tick, "timestamp"):
        return _finite(getattr(tick, "timestamp"))
    if hasattr(tick, "timestamp_ms"):
        value = _finite(getattr(tick, "timestamp_ms"))
        return None if value is None else value / 1000.0
    return None


def _tick_price(tick: Any) -> Optional[float]:
    if isinstance(tick, dict):
        return _finite(tick.get("price"))
    if isinstance(tick, (tuple, list)) and len(tick) >= 2:
        return _finite(tick[1])
    return _finite(getattr(tick, "price", None))


def _normalize(ticks: Iterable[Any], trigger_time: float) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for tick in ticks or ():
        timestamp = _tick_time(tick)
        price = _tick_price(tick)
        if timestamp is None or price is None or price <= 0:
            continue
        if timestamp > trigger_time:
            continue
        points.append((timestamp, price))
    points.sort(key=lambda item: item[0])
    return points


def _price_at(points: Sequence[tuple[float, float]], target: float) -> Optional[float]:
    """Last price at or before target (causal lookup, binary search)."""
    if not points:
        return None
    times = [item[0] for item in points]
    index = bisect.bisect_right(times, target) - 1
    if index < 0:
        return None
    return points[index][1]


def _q(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 10)


def summarize_tick_walk(
    ticks: Iterable[Any],
    *,
    trigger_time: float,
    side: Optional[int] = None,
    atr3: Optional[float] = None,
    atr7: Optional[float] = None,
    window_seconds: float = DEFAULT_TICK_WALK_SECONDS,
) -> Dict[str, Any]:
    """Return a compact, causal summary of the pre-trigger tick walk."""
    trigger = _finite(trigger_time)
    window_span = _finite(window_seconds) or DEFAULT_TICK_WALK_SECONDS
    base: Dict[str, Any] = {
        "available": False,
        "window_seconds": int(round(window_span)),
        "trigger_time": _q(trigger),
        "tick_count": 0,
        "missing": [],
    }
    if trigger is None:
        base["missing"] = ["trigger_time"]
        base["reason"] = "invalid_trigger_time"
        return base
    points = _normalize(ticks, trigger)
    start_time = trigger - window_span
    window = [(timestamp, price) for timestamp, price in points if timestamp >= start_time]
    if not window:
        base["missing"] = ["ticks_in_window"]
        base["reason"] = f"no ticks in the {int(round(window_span))}s before the trigger"
        return base

    start_price = _price_at(points, start_time)
    if start_price is None:
        start_price = window[0][1]
    end_price = window[-1][1]
    prices = [start_price, *(price for _, price in window)]
    high = max(prices)
    low = min(prices)
    range_span = high - low
    net = end_price - start_price
    range_position = ((end_price - low) / range_span) if range_span > 0 else 0.5

    total_variation = sum(
        abs(prices[index] - prices[index - 1])
        for index in range(1, len(prices))
    )
    efficiency = (abs(net) / total_variation) if total_variation > 0 else 0.0

    # Segment change classification on a coarse 30s grid, matching the
    # narrative used by eval_trade without depending on its formatting code.
    sample_offsets = [
        -int(window_span) + index * 30
        for index in range(int(round(window_span / 30.0)) + 1)
    ]
    samples: list[tuple[float, float]] = []
    for offset in sample_offsets:
        target = trigger + offset
        price = start_price if target <= start_time else _price_at(points, target)
        if price is not None:
            samples.append((offset, price))
    segment_changes: list[float] = []
    for (_, left), (_, right) in zip(samples, samples[1:]):
        segment_changes.append(right - left)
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

    final_30_start = _price_at(points, trigger - 30.0)
    if final_30_start is None:
        final_30_start = window[0][1]
    final_30 = end_price - final_30_start

    a3 = _finite(atr3)
    a7 = _finite(atr7)
    normalized = a3 if a3 is not None and a3 > 0 else None
    if normalized is None and a7 is not None and a7 > 0:
        normalized = a7

    side_code = 1 if side is not None and int(side) > 0 else -1 if side is not None and int(side) < 0 else None
    max_favorable = None
    max_adverse = None
    aligned = None
    against = None
    if side_code is not None:
        moves = [side_code * (price - start_price) for price in prices[1:]]
        max_favorable = max([0.0, *moves])
        max_adverse = min([0.0, *moves])
        if abs(net) <= 1e-12:
            # A flat walk is neither aligned with nor against either side.
            aligned = False
            against = False
        else:
            aligned = (side_code > 0 and net > 0) or (side_code < 0 and net < 0)
            against = not aligned

    first_timestamp = window[0][0]
    last_timestamp = window[-1][0]
    span = max(last_timestamp - first_timestamp, 0.0)
    density = len(window) / max(window_span, 1.0)

    return {
        **base,
        "available": True,
        "start_time": start_time,
        "first_tick_time": first_timestamp,
        "last_tick_time": last_timestamp,
        "coverage_seconds": span,
        "tick_count": len(window),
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
        "max_favorable_excursion_points": _q(max_favorable),
        "max_adverse_excursion_points": _q(max_adverse),
        "max_favorable_excursion_atr3": (
            _q(max_favorable / normalized)
            if max_favorable is not None and normalized
            else None
        ),
        "max_adverse_excursion_atr3": (
            _q(max_adverse / normalized)
            if max_adverse is not None and normalized
            else None
        ),
        "aligned_with_side": aligned,
        "against_side": against,
    }


__all__ = ["DEFAULT_TICK_WALK_SECONDS", "summarize_tick_walk"]
