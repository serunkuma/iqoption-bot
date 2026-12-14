"""Forward-price label construction for event-time training samples."""

from __future__ import annotations

import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict, Iterable, Mapping, Optional, Tuple

from .contract import EVENT_LABEL_EXPIRIES
from .features import PriceTick

# The event model supports one contract horizon. Labels are still keyed by
# expiry so the dataset, ledger and replay record shapes stay explicit.
EXPIRY_SECONDS: Tuple[int, ...] = EVENT_LABEL_EXPIRIES


@dataclass(frozen=True)
class ForwardLabels:
    delta_pips_by_expiry: Mapping[int, float]
    label_timestamp_by_expiry: Mapping[int, float]
    missing_expiries: Tuple[int, ...]
    max_tick_delay_seconds: float = 2.0
    entry_price: Optional[float] = None
    entry_timestamp: Optional[float] = None
    entry_delay_seconds: float = 0.0


def label_future_price_deltas(
    event_timestamp: float,
    event_price: float,
    future_ticks: Iterable[PriceTick],
    pip_size: float,
    max_tick_delay_seconds: float = 2.0,
    *,
    entry_timestamp: Optional[float] = None,
    entry_price: Optional[float] = None,
    entry_delay_seconds: float = 0.0,
) -> ForwardLabels:
    """Label each horizon using the first observed tick at or after its deadline.

    When an entry is supplied, labels are measured from the delayed entry price
    and each deadline is anchored to the entry time, which matches broker order
    placement. Without one, the event reference price is used.
    """
    reference_timestamp = (
        event_timestamp if entry_timestamp is None else entry_timestamp
    )
    reference_price = event_price if entry_price is None else entry_price
    for name, value in (
        ("event timestamp", event_timestamp),
        ("event price", event_price),
        ("pip size", pip_size),
        ("maximum tick delay", max_tick_delay_seconds),
        ("entry delay", entry_delay_seconds),
    ):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    for name, value in (
        ("entry timestamp", reference_timestamp),
        ("entry price", reference_price),
    ):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    if event_price <= 0 or reference_price <= 0 or pip_size <= 0 or max_tick_delay_seconds < 0:
        raise ValueError("Event/entry price and pip size must be positive; tick delay must be non-negative")
    if entry_delay_seconds < 0 or reference_timestamp < event_timestamp:
        raise ValueError("Entry delay must be non-negative and entry cannot precede the event")

    ticks = tuple(future_ticks)
    if any(
        not math.isfinite(tick.timestamp)
        or not math.isfinite(tick.price)
        or tick.price <= 0
        or tick.timestamp < event_timestamp
        for tick in ticks
    ):
        raise ValueError("Future ticks must be valid and no earlier than the event")
    if any(ticks[index].timestamp > ticks[index + 1].timestamp for index in range(len(ticks) - 1)):
        raise ValueError("Future ticks must be ordered by timestamp")

    labels: Dict[int, float] = {}
    timestamps: Dict[int, float] = {}
    missing = []
    for expiry in EXPIRY_SECONDS:
        deadline = reference_timestamp + expiry
        observation = next((tick for tick in ticks if tick.timestamp >= deadline), None)
        if observation is None or observation.timestamp - deadline > max_tick_delay_seconds:
            missing.append(expiry)
            continue
        labels[expiry] = (observation.price - reference_price) / pip_size
        timestamps[expiry] = observation.timestamp
    return ForwardLabels(
        delta_pips_by_expiry=MappingProxyType(labels),
        label_timestamp_by_expiry=MappingProxyType(timestamps),
        missing_expiries=tuple(missing),
        max_tick_delay_seconds=max_tick_delay_seconds,
        entry_price=float(reference_price),
        entry_timestamp=float(reference_timestamp),
        entry_delay_seconds=float(entry_delay_seconds),
    )
