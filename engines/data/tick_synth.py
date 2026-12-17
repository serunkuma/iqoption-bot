"""Synthesize tick paths from broker 5-second bars.

History has bars, not ticks. This module fills each 5s bar with a plausible tick
path that:

* reproduces the bar's exact open, high, low and close;
* scales the tick count with candle activity (range and volume): longer
  candles get more ticks, quiet candles fewer;
* matches the live feed's tick density and spacing;

The output is labelled ``provenance=synthetic_5s``. It is never live and never
the broker's own tick path; it exists so the tick-driven engine can be trained
from a bars-only corpus.
"""

from __future__ import annotations

import csv
import math
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional

SYNTHETIC_PROVENANCE = "synthetic_5s"
TICK_SIZE_DEFAULT = 0.01


@dataclass(frozen=True)
class SynthProfile:
    tick_size: float = TICK_SIZE_DEFAULT
    base_ticks: float = 5.0
    median_range: float = 0.20
    median_volume: float = 45.0
    range_exponent: float = 0.5
    volume_exponent: float = 0.25
    min_ticks: int = 2
    max_ticks: int = 24
    noise_fraction: float = 0.05

    def expected_ticks(self, price_range: float, volume: float) -> int:
        range_scale = (
            max(price_range, 0.0) / self.median_range
            if self.median_range > 0
            else 1.0
        )
        if self.median_volume > 0:
            volume_scale = (
                max(volume, 0.0) / self.median_volume
            ) ** self.volume_exponent
        else:
            # The corpus has no volume at all (OTC broker history is zero
            # everywhere); scale ticks by range only rather than collapsing
            # every bar to the minimum count.
            volume_scale = 1.0
        scale = (range_scale ** self.range_exponent) * (
            volume_scale ** self.volume_exponent
        )
        expected = self.base_ticks * scale if scale > 0 else self.min_ticks
        count = int(round(expected))
        return max(self.min_ticks, min(self.max_ticks, count))


@dataclass(frozen=True)
class BarRow:
    start: float
    open: float
    high: float
    low: float
    close: float
    volume: float


def read_bar_rows(path: Path | str, *, size: int = 5) -> List[BarRow]:
    rows: List[BarRow] = []
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                if int(float(row.get("size", size))) != int(size):
                    continue
                rows.append(
                    BarRow(
                        start=float(row["start"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=float(row.get("volume", 0.0) or 0.0),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    rows.sort(key=lambda item: item.start)
    return rows


def estimate_profile(
    live_ticks_path: Path | str,
    bars: Iterable[BarRow],
    *,
    tick_size: float = TICK_SIZE_DEFAULT,
) -> SynthProfile:
    """Calibrate tick density from the live store and the bar corpus."""

    live_ticks = _read_live_ticks(live_ticks_path)
    live_counts: List[int] = []
    if live_ticks:
        buckets: Dict[int, List[float]] = {}
        for timestamp, price in live_ticks:
            buckets.setdefault(int(timestamp) // 5 * 5, []).append(price)
        live_counts = [len(prices) for prices in buckets.values()]
    bar_list = list(bars)
    ranges = [max(0.0, b.high - b.low) for b in bar_list]
    volumes = [max(0.0, b.volume) for b in bar_list]
    base_ticks = (
        float(sum(live_counts)) / len(live_counts)
        if live_counts
        else 5.0
    )
    median_range = _median([r for r in ranges if r > 0]) or 0.20
    positive_volumes = [v for v in volumes if v > 0]
    median_volume = _median(positive_volumes) if positive_volumes else 0.0
    return SynthProfile(
        tick_size=float(tick_size),
        base_ticks=base_ticks,
        median_range=median_range,
        median_volume=median_volume,
    )


def synthesize_bar_ticks(
    bar: BarRow,
    *,
    size: int = 5,
    profile: SynthProfile = SynthProfile(),
    end_of_bar: bool = False,
    rng: Optional[random.Random] = None,
) -> List[tuple[float, float]]:
    """Return ``(timestamp, price)`` ticks for one bar, honouring its OHLC."""

    rng = rng or random.Random(int(bar.start * 1000) ^ 0x5EED)
    tick = profile.tick_size
    high = max(bar.open, bar.high, bar.low, bar.close)
    low = min(bar.open, bar.high, bar.low, bar.close)
    price_range = high - low

    if price_range <= 0:
        count = max(1, min(profile.min_ticks, 3))
        price = _quantise(bar.close, tick)
        step = size / max(count, 1)
        return [(bar.start + (index + 1) * step, price) for index in range(count)]

    # Anchors: open -> one extreme -> the other extreme -> close. The order of
    # the high and low is unknown in a bar; sample it deterministically per bar.
    high_first = rng.random() < 0.5
    extreme_a = high if high_first else low
    extreme_b = low if high_first else high
    expected = profile.expected_ticks(price_range, bar.volume)
    count = max(4, expected)

    # Four distinct anchor slots: first tick, two interior extremes, last tick.
    i1 = max(1, int(round((count - 1) * 0.30)))
    i2 = max(i1 + 1, int(round((count - 1) * 0.70)))
    if i2 >= count - 1:
        i2 = count - 2
    anchor_indices = [0, i1, i2, count - 1]
    values = [bar.open, extreme_a, extreme_b, bar.close]
    fractions = [(index + 1) / count for index in anchor_indices]
    anchors = list(zip(fractions, values))

    times = [size * (index + 1) / count for index in range(count)]
    if end_of_bar:
        times[-1] = size
    prices = [_interpolate(anchors, (index + 1) / count) for index in range(count)]
    for index, value in zip(anchor_indices, values):
        prices[index] = value

    noise = price_range * profile.noise_fraction
    result: List[tuple[float, float]] = []
    for index, (time_value, price) in enumerate(zip(times, prices)):
        if index not in anchor_indices and noise > 0:
            p = price + rng.gauss(0.0, noise)
            p = max(low, min(high, p))
            price = p
        quantised = _quantise(price, tick)
        quantised = max(low, min(high, quantised))
        result.append((bar.start + time_value, quantised))
    # Guarantee the anchors survive quantisation and clamping exactly.
    for index, value in zip(anchor_indices, values):
        result[index] = (result[index][0], _quantise(value, tick))
    return result


def synthesize_bars(
    bars: Iterable[BarRow],
    *,
    size: int = 5,
    profile: SynthProfile = SynthProfile(),
    seed: int = 42,
) -> Iterator[tuple[float, float]]:
    rng = random.Random(seed)
    for bar in bars:
        for timestamp, price in synthesize_bar_ticks(
            bar, size=size, profile=profile, rng=rng
        ):
            yield timestamp, price


def write_synthetic_ticks(
    bars_path: Path | str,
    live_ticks_path: Path | str,
    output_path: Path | str,
    *,
    size: int = 5,
    tick_size: float = TICK_SIZE_DEFAULT,
    seed: int = 42,
) -> Dict[str, object]:
    bars = read_bar_rows(bars_path, size=size)
    if not bars:
        raise ValueError(f"no {size}s bars in {bars_path}")
    profile = estimate_profile(live_ticks_path, bars, tick_size=tick_size)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["received_at_ms", "price", "bid", "ask", "sequence", "provenance"]
        )
        sequence = 0
        total_ticks = 0
        counts: List[int] = []
        rng = random.Random(seed)
        for bar in bars:
            ticks = synthesize_bar_ticks(
                bar, size=size, profile=profile, rng=rng
            )
            counts.append(len(ticks))
            for timestamp, price in ticks:
                sequence += 1
                total_ticks += 1
                price_text = f"{price:.6f}"
                writer.writerow(
                    [
                        int(round(timestamp * 1000.0)),
                        price_text,
                        price_text,
                        price_text,
                        sequence,
                        SYNTHETIC_PROVENANCE,
                    ]
                )
    return {
        "asset": output.parent.name,
        "bars": len(bars),
        "ticks": total_ticks,
        "mean_ticks_per_bar": total_ticks / len(bars),
        "min_ticks": min(counts),
        "max_ticks": max(counts),
        "profile": profile,
        "output": str(output),
    }


def default_synthetic_path(
    history_root: Path | str, asset: str, size: int = 5
) -> Path:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(asset)).strip().rstrip(".")
    return (
        Path(history_root)
        / (cleaned or "asset")
        / f"synthetic-{int(size)}s-ticks.csv"
    )


def _read_live_ticks(path: Path | str) -> List[tuple[float, float]]:
    rows: List[tuple[float, float]] = []
    target = Path(path)
    if not target.is_file():
        return rows
    with target.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return rows
        has_received = "received_at_ms" in reader.fieldnames
        for row in reader:
            try:
                if has_received:
                    timestamp = int(row["received_at_ms"]) / 1000.0
                    price = float(row["price"])
                else:
                    timestamp = float(row["received_at"])
                    price = float(row["close"])
                rows.append((timestamp, price))
            except (KeyError, TypeError, ValueError):
                continue
    rows.sort(key=lambda item: item[0])
    return rows


def _interpolate(anchors: List[tuple[float, float]], fraction: float) -> float:
    if fraction <= anchors[0][0]:
        return anchors[0][1]
    for (t0, v0), (t1, v1) in zip(anchors, anchors[1:]):
        if fraction <= t1:
            span = t1 - t0
            if span <= 0:
                return v1
            weight = (fraction - t0) / span
            return v0 + (v1 - v0) * weight
    return anchors[-1][1]


def _quantise(value: float, tick_size: float) -> float:
    if tick_size <= 0:
        return float(value)
    return round(round(float(value) / tick_size) * tick_size, 10)


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


__all__ = [
    "SYNTHETIC_PROVENANCE",
    "BarRow",
    "SynthProfile",
    "default_synthetic_path",
    "estimate_profile",
    "read_bar_rows",
    "synthesize_bar_ticks",
    "synthesize_bars",
    "write_synthetic_ticks",
]
