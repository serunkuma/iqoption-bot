"""Session-wide idle relax for the event-driven package filter.

This is a trading behaviour, not learning. It relaxes the filter threshold after
a configurable idle period, down to a hard floor. The in-session refit machinery
that used to live beside it has been removed: model updates are manual and
offline.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

DEFAULT_IDLE_SECONDS = 300.0
DEFAULT_RELAX_STEP = 0.01
DEFAULT_MAX_RELAX = 0.15
DEFAULT_THRESHOLD_FLOOR = 0.30


@dataclass
class CadenceGuard:
    """Session-wide idle relax with a hard floor."""

    idle_seconds: float = DEFAULT_IDLE_SECONDS
    relax_step: float = DEFAULT_RELAX_STEP
    max_relax: float = DEFAULT_MAX_RELAX
    threshold_floor: float = DEFAULT_THRESHOLD_FLOOR
    last_trade_at: Optional[float] = None

    def record_trade(self, timestamp: float) -> None:
        self.last_trade_at = float(timestamp)

    def effective_threshold(
        self, base_threshold: float, timestamp: float
    ) -> Tuple[float, float]:
        if self.last_trade_at is None:
            return float(base_threshold), 0.0
        idle = max(0.0, float(timestamp) - self.last_trade_at)
        if idle < self.idle_seconds:
            return float(base_threshold), 0.0
        minutes = (idle - self.idle_seconds) / 60.0
        relaxation = min(self.max_relax, minutes * self.relax_step)
        effective = max(self.threshold_floor, float(base_threshold) - relaxation)
        relaxation = float(base_threshold) - effective
        return effective, relaxation


__all__ = [
    "CadenceGuard",
    "DEFAULT_IDLE_SECONDS",
    "DEFAULT_MAX_RELAX",
    "DEFAULT_RELAX_STEP",
    "DEFAULT_THRESHOLD_FLOOR",
]
