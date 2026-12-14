"""Data Engine: canonical candles, history, and the shared market snapshot.

Absorbed from the donor project; see ``docs/reference/DONOR_ABSORPTION.md``.
The engine is owned code now. Feature schemas are versioned by the models that
consume them, not by an external snapshot.
"""

from .candles import (
    CANDLE_SECONDS,
    CandleCoverage,
    CandleSnapshot,
    InsufficientFeatureData,
    MarketWindow,
    PriceTick,
    normalize_candle,
)
from .engine import DataEngine
from .feature_builder import MarketSnapshot, MarketSnapshotBuilder
from .history import CandleHistory
from .hour_auction import (
    EMPTY_HOUR_AUCTION,
    HOUR_WINDOW_MINUTES,
    HourAuction,
    HourAuctionBuilder,
)
from .macro_memory import (
    IntervalAuction,
    LevelRecord,
    MacroMemoryBuilder,
    MacroSnapshot,
)
from .physics import RollingPhysics
from .shared_features import (
    SharedCandleContext,
    SharedCandleFeatureBuilder,
    ValueProfile,
)
from .snapshot import (
    MarketPhysics,
    OneHourInterval,
    OneHourStructureSnapshot,
    SnapshotProvenance,
    SnapshotReadiness,
)
from .structure import OneHourStructureBuilder

__all__ = [
    "CANDLE_SECONDS",
    "CandleCoverage",
    "CandleHistory",
    "CandleSnapshot",
    "DataEngine",
    "EMPTY_HOUR_AUCTION",
    "HOUR_WINDOW_MINUTES",
    "HourAuction",
    "HourAuctionBuilder",
    "InsufficientFeatureData",
    "IntervalAuction",
    "LevelRecord",
    "MacroMemoryBuilder",
    "MacroSnapshot",
    "MarketPhysics",
    "MarketSnapshot",
    "MarketSnapshotBuilder",
    "MarketWindow",
    "OneHourInterval",
    "OneHourStructureSnapshot",
    "OneHourStructureBuilder",
    "PriceTick",
    "RollingPhysics",
    "SharedCandleContext",
    "SharedCandleFeatureBuilder",
    "SnapshotProvenance",
    "SnapshotReadiness",
    "ValueProfile",
    "normalize_candle",
]
