"""Row types for the history tool: candles and the ticks derived from them."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

PROVENANCE_BROKER = "broker_seed"
PROVENANCE_DERIVED = "candle_derived"

#: Version of the candle → tick expansion. Bump it if the rule changes.
EXPANSION_VERSION = "ohlc4-v1"

#: Four points per bar: open, high, low, close, evenly spaced.
EXPANSION_FRACTIONS = (0.0, 0.25, 0.5, 0.75)

CANDLE_COLUMNS = (
    "start",
    "end",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "size",
    "candle_id",
    "asset",
    "provenance",
)

DERIVED_COLUMNS = (
    "timestamp_ms",
    "price",
    "asset",
    "size",
    "candle_start",
    "expansion",
    "provenance",
)


@dataclass(frozen=True)
class Candle:
    """One completed OHLC bar as the broker reported it."""

    asset: str
    size: int
    start: int
    end: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    candle_id: Optional[str] = None
    provenance: str = PROVENANCE_BROKER

    def __post_init__(self) -> None:
        if not self.asset:
            raise ValueError("candle asset is required")
        if not isinstance(self.size, int) or self.size <= 0:
            raise ValueError("candle size must be a positive integer")
        if not isinstance(self.start, int) or self.start <= 0:
            raise ValueError("candle start must be a positive epoch second")
        if self.end < self.start:
            raise ValueError("candle end must not precede start")
        prices = (self.open, self.high, self.low, self.close)
        if any(not math.isfinite(value) or value <= 0 for value in prices):
            raise ValueError("candle OHLC must be finite and positive")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("candle high is inconsistent with OHLC")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("candle low is inconsistent with OHLC")

    def as_csv_row(self) -> tuple[Any, ...]:
        return (
            self.start,
            self.end,
            self.open,
            self.high,
            self.low,
            self.close,
            self.volume,
            self.size,
            self.candle_id or "",
            self.asset,
            self.provenance,
        )


@dataclass(frozen=True, order=True)
class DerivedTick:
    """A price point reconstructed from a candle, never an observation."""

    timestamp_ms: int
    price: float
    asset: str = ""
    size: int = 0
    candle_start: int = 0
    expansion: str = EXPANSION_VERSION
    provenance: str = PROVENANCE_DERIVED

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp_ms, int) or self.timestamp_ms <= 0:
            raise ValueError("derived tick timestamp_ms must be positive")
        if not math.isfinite(self.price) or self.price <= 0:
            raise ValueError("derived tick price must be finite and positive")

    def as_csv_row(self) -> tuple[Any, ...]:
        return (
            self.timestamp_ms,
            self.price,
            self.asset,
            self.size,
            self.candle_start,
            self.expansion,
            self.provenance,
        )


def derive_ticks(candle: Candle) -> list[DerivedTick]:
    """Expand one bar into four points: open, high, low, close.

    The order is a convention, not an observation. It is recorded in every row as
    ``expansion=ohlc4-v1`` so nothing downstream can mistake it for real path
    information.
    """

    span_ms = max(1, int(candle.size * 1000))
    prices = (candle.open, candle.high, candle.low, candle.close)
    base_ms = int(candle.start) * 1000
    ticks: list[DerivedTick] = []
    for fraction, price in zip(EXPANSION_FRACTIONS, prices):
        ticks.append(
            DerivedTick(
                timestamp_ms=base_ms + int(span_ms * fraction),
                price=float(price),
                asset=candle.asset,
                size=candle.size,
                candle_start=int(candle.start),
            )
        )
    return ticks


@dataclass
class HarvestReport:
    """What one harvest produced."""

    session: str = ""
    frames: int = 0
    requests: int = 0
    responses: int = 0
    candles: int = 0
    added: int = 0
    derived: int = 0
    assets: dict[str, dict[int, tuple[int, int, int]]] = None  # type: ignore[assignment]
    written: list[str] = None  # type: ignore[assignment]
    registry_entries: int = 0
    validation: Optional[str] = None
    warnings: list[str] = None  # type: ignore[assignment]
    window_start: Optional[int] = None
    window_end: Optional[int] = None
    captured_first: Optional[int] = None
    captured_last: Optional[int] = None

    def __post_init__(self) -> None:
        if self.assets is None:
            self.assets = {}
        if self.written is None:
            self.written = []
        if self.warnings is None:
            self.warnings = []

    @property
    def coverage(self) -> Optional[float]:
        if self.window_start is None or self.window_end is None:
            return None
        requested = self.window_end - self.window_start
        if requested <= 0:
            return None
        if self.captured_first is None or self.captured_last is None:
            return 0.0
        captured = self.captured_last - self.captured_first
        return max(0.0, min(1.0, captured / requested))

    def describe(self) -> list[str]:
        from .dates import describe_window, format_utc

        lines: list[str] = [f"session  : {self.session}"]
        if self.window_start is not None and self.window_end is not None:
            lines.extend(describe_window(self.window_start, self.window_end))
            coverage = self.coverage
            if coverage is not None:
                lines.append(f"captured : {coverage:.0%} of the requested window")
        lines.extend(
            [
                f"frames   : {self.frames}",
                f"requests : {self.requests}",
                f"responses: {self.responses}",
            ]
        )
        if not self.assets:
            lines.append("candles  : none")
        for asset, by_size in sorted(self.assets.items()):
            for size, (count, first, last) in sorted(by_size.items()):
                lines.append(
                    f"candles  : {asset} {size}s  stored={count}  "
                    f"{format_utc(first)} -> {format_utc(last)}"
                )
        if self.added:
            lines.append(f"added    : {self.added} bars this run")
        lines.append(f"derived  : {self.derived} ticks ({EXPANSION_VERSION})")
        if self.registry_entries:
            lines.append(f"registry : {self.registry_entries} entries")
        if self.validation:
            lines.append(f"validate : {self.validation}")
        for path in self.written:
            lines.append(f"wrote    : {path}")
        for warning in self.warnings:
            lines.append(f"warning  : {warning}")
        return lines
