"""Normalize IQ tick events into ``engines`` ticks.

Identity is the **asset name**. The broker's numeric ``active_id`` is resolved
through the :class:`AssetRegistry`; a frame whose id does not resolve to the
configured symbol is rejected rather than silently attributed to it.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping, Optional

from engines.contracts import TickData

from .assets import AssetRegistry


class TickRejected(ValueError):
    """A tick event that cannot become a canonical tick."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_received_at(value: Any) -> float:
    """Return epoch seconds from the subscription's ``received_at`` stamp."""

    if isinstance(value, bool):
        raise TickRejected("invalid_received_at")
    if isinstance(value, (int, float)):
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0:
            raise TickRejected("invalid_received_at")
        return parsed
    if not isinstance(value, str) or not value.strip():
        raise TickRejected("missing_received_at")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise TickRejected("invalid_received_at") from exc
    timestamp = parsed.timestamp()
    if not math.isfinite(timestamp) or timestamp <= 0:
        raise TickRejected("invalid_received_at")
    return timestamp


def resolve_asset(
    active_id: Any,
    *,
    registry: AssetRegistry,
    symbol: str,
    expected_active_id: Optional[Any] = None,
) -> str:
    """Return the canonical symbol for ``active_id`` or raise ``TickRejected``.

    The registry wins. When the id is not catalogued, an explicitly configured
    ``expected_active_id`` still works, so capture does not depend on having a
    complete catalogue.
    """

    entry = registry.get(active_id)
    if entry is not None:
        if registry.matches(active_id, symbol):
            return entry.name
        if expected_active_id is not None and str(active_id) == str(expected_active_id):
            # Explicit lane alias: the configured symbol and pinned active_id
            # define the lane identity even when the broker catalogue uses a
            # fuller name (for example US100_N -> USNDAQ100:N).
            return symbol
        raise TickRejected("asset_mismatch")

    if expected_active_id is not None:
        if str(active_id) != str(expected_active_id):
            raise TickRejected("other_active_id")
        return symbol

    raise TickRejected("asset_unresolved")


def normalize_tick(
    active_id: Any,
    payload: Mapping[str, Any],
    *,
    registry: AssetRegistry,
    symbol: str,
    expected_active_id: Optional[Any] = None,
    sequence: int,
    previous_price: float = 0.0,
) -> TickData:
    asset_name = resolve_asset(
        active_id,
        registry=registry,
        symbol=symbol,
        expected_active_id=expected_active_id,
    )

    try:
        price = float(payload.get("close"))
    except (TypeError, ValueError) as exc:
        raise TickRejected("invalid_price") from exc
    if not math.isfinite(price) or price <= 0:
        raise TickRejected("invalid_price")

    received_at = parse_received_at(payload.get("received_at"))
    return TickData(
        current_price=price,
        previous_price=float(previous_price or 0.0),
        timestamp_ms=int(received_at * 1000.0),
        asset=asset_name,
        bid=price,
        ask=price,
        sequence=int(sequence),
    )
