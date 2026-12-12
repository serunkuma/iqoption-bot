"""Versioned contracts for the 3-candle auction event engine.

Schema 5.0.0 predicts the signed price move 60 seconds ahead from
three inputs: the C5-C7 auction, the forming candle C8, and a one-hour auction
gauge. Values that cannot be computed are omitted and named in
``available_features``; they are never replaced with plausible zeros.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Mapping, Tuple

FEATURE_SCHEMA_VERSION = "5.0.0"

FEATURE_NAMES: Tuple[str, ...] = (
    # Location against the C5-C7 auction.
    "zone_3",
    "dist_poc_3_atr",
    "outside_value_3_atr",
    "dist_high_3_atr",
    "dist_low_3_atr",
    "time_outside_value_8",
    "range_pos_8",
    # Rate of change.
    "roc_7",
    "roc_3",
    "roc_8",
    "roc_3_vs_7",
    "roc_8_vs_3",
    "accel_8",
    # Coiling.
    "range_3_atr",
    # 7-candle value area related to the 3-candle auction.
    "va_overlap_3v7",
    "poc_migration_3v7",
    "acceptance_time_ratio",
    # One-hour control gauge.
    "control_z_1h",
    "spell_minutes",
    "rotations_1h",
    "efficiency_1h",
    # One-hour edge gauges.
    "edge_hold_above_1h",
    "edge_hold_below_1h",
    "edge_visits_above_1h",
    "edge_visits_below_1h",
    # Scale and timing.
    "atr_7_pct_price",
    "elapsed_8",
)

# Values that depend on a window that may not be warm yet. Everything else is
# available whenever an event can be detected.
OPTIONAL_FEATURES: FrozenSet[str] = frozenset(
    {
        "range_pos_8",
        "accel_8",
        "va_overlap_3v7",
        "poc_migration_3v7",
        "acceptance_time_ratio",
        "control_z_1h",
        "spell_minutes",
        "rotations_1h",
        "efficiency_1h",
        "edge_hold_above_1h",
        "edge_hold_below_1h",
    }
)

REQUIRED_FEATURES: Tuple[str, ...] = tuple(
    name for name in FEATURE_NAMES if name not in OPTIONAL_FEATURES
)

EVENT_TYPES: Mapping[int, str] = MappingProxyType(
    {
        1: "edge_probe",
        2: "edge_reentry",
        3: "centre_touch",
        4: "extreme_sweep",
        5: "macro_extreme_test",
    }
)

# Readings a candidate can take, and the trade type each one reports to the
# physics gate and the reports.
READINGS: Tuple[str, ...] = ("rotation", "continuation")
TRADE_TYPE_BY_READING: Mapping[str, str] = MappingProxyType(
    {"rotation": "mean_reversion", "continuation": "continuation"}
)

READINGS_BY_EVENT: Mapping[int, Tuple[str, ...]] = MappingProxyType(
    {
        1: ("rotation", "continuation"),
        2: ("rotation",),
        3: ("rotation", "continuation"),
        4: ("rotation", "continuation"),
        5: ("rotation", "continuation"),
    }
)

# Levels a detector needs before it can evaluate the event.
EVENT_LEVELS: Mapping[int, Tuple[str, ...]] = MappingProxyType(
    {
        1: ("vah_3", "val_3"),
        2: ("vah_3", "val_3"),
        3: ("poc_3",),
        4: ("high_3", "low_3"),
        5: ("high_7", "low_7"),
    }
)


def validate_market_feature_values(values: Mapping[str, float]) -> None:
    """Validate a partial value vector against the canonical schema."""
    provided = set(values)
    missing = set(REQUIRED_FEATURES) - provided
    extra = provided - set(FEATURE_NAMES)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing={sorted(missing)}")
        if extra:
            details.append(f"extra={sorted(extra)}")
        raise ValueError("Invalid event value vector: " + ", ".join(details))

    for name in provided:
        value = values[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"Event value {name!r} must be numeric")
        if not math.isfinite(float(value)):
            raise ValueError(f"Event value {name!r} must be finite")


validate_feature_values = validate_market_feature_values


@dataclass(frozen=True)
class EventSnapshot:
    """Immutable event-time value vector and trigger identity."""

    timestamp: float
    asset: str
    price: float
    event_id: int
    event_direction: int
    trigger_level: str
    feature_schema_version: str
    features: Mapping[str, float]
    available_features: FrozenSet[str]
    levels: Mapping[str, float] = field(default_factory=dict)
    # Optional auction-chain context. Kept outside the 27-value schema so the
    # feature contract and trained artifacts stay stable.
    chain: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.timestamp):
            raise ValueError("Event timestamp must be finite")
        if not self.asset:
            raise ValueError("Event asset must not be empty")
        if not math.isfinite(self.price) or self.price <= 0:
            raise ValueError("Event price must be finite and positive")
        if type(self.event_id) is not int or self.event_id not in EVENT_TYPES:
            raise ValueError(f"Unknown event id: {self.event_id}")
        if type(self.event_direction) is not int or self.event_direction not in (-1, 1):
            raise ValueError("Event direction must be -1 or 1")
        if not self.trigger_level:
            raise ValueError("Trigger level must not be empty")
        if self.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported feature schema version: {self.feature_schema_version}"
            )
        validate_market_feature_values(self.features)
        available = frozenset(self.available_features)
        if available != frozenset(self.features):
            raise ValueError(
                "Declared available values must match the value vector exactly"
            )
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))
        object.__setattr__(self, "available_features", available)
        if self.levels:
            cleaned = {}
            for name, value in self.levels.items():
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(float(value))
                ):
                    raise ValueError(f"Event level {name!r} must be finite numeric")
                cleaned[str(name)] = float(value)
            object.__setattr__(self, "levels", MappingProxyType(cleaned))
        object.__setattr__(self, "chain", MappingProxyType(dict(self.chain)))


def features_as_mapping(values: Mapping[str, float]) -> Dict[str, float]:
    """Return a plain float copy for dataset and signal context payloads."""
    return {name: float(values[name]) for name in values}


__all__ = [
    "EVENT_LEVELS",
    "EVENT_TYPES",
    "EventSnapshot",
    "FEATURE_NAMES",
    "FEATURE_SCHEMA_VERSION",
    "OPTIONAL_FEATURES",
    "READINGS",
    "READINGS_BY_EVENT",
    "REQUIRED_FEATURES",
    "TRADE_TYPE_BY_READING",
    "features_as_mapping",
    "validate_feature_values",
    "validate_market_feature_values",
]
