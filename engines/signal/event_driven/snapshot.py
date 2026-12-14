"""Compatibility re-exports for the shared snapshot contracts.

The canonical definitions live in ``engines.data.snapshot``. New code should
import from there.
"""

from engines.data.snapshot import (
    BREAK_STATES,
    CANDLE_SOURCES,
    PROFILE_SOURCES,
    READINESS_WARMUP,
    STRUCTURE_SOURCES,
    MarketPhysics,
    OneHourInterval,
    OneHourStructureSnapshot,
    SnapshotProvenance,
    SnapshotReadiness,
)

__all__ = [
    "BREAK_STATES",
    "CANDLE_SOURCES",
    "PROFILE_SOURCES",
    "READINESS_WARMUP",
    "STRUCTURE_SOURCES",
    "MarketPhysics",
    "OneHourInterval",
    "OneHourStructureSnapshot",
    "SnapshotProvenance",
    "SnapshotReadiness",
]
