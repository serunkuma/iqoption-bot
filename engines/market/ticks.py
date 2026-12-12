"""Normalize IQ receiver frames into ``pocket_core`` ticks."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Mapping

from pocket_core.contracts import TickData


class TickRejected(ValueError):
    """A receiver frame that cannot become a canonical tick."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def parse_received_at(value: Any) -> float:
    """Return epoch seconds from the receiver's ``received_at`` stamp."""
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


def normalize_tick(
    active_id: Any,
    payload: Mapping[str, Any],
    *,
    expected_active_id: Any,
    pocket_asset: str,
    sequence: int,
    previous_price: float = 0.0,
) -> TickData:
    if expected_active_id is None:
        raise TickRejected("active_id_not_configured")
    if str(active_id) != str(expected_active_id):
        raise TickRejected("other_active_id")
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
        asset=pocket_asset,
        bid=price,
        ask=price,
        sequence=int(sequence),
    )
