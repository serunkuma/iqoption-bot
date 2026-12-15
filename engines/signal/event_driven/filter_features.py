"""Causal path feature block shared by the event models.

The old broad window/location filter block was removed.  Both the filter and
directional models read the same last-5-pre-trigger-tick path plus zone and
candidate identity.  The builder is causal by construction: only ticks with a
timestamp strictly before the event timestamp are used.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Mapping

from .path_features import (
    MODEL_FEATURE_NAMES,
    PATH_MODEL_FEATURE_SCHEMA_VERSION,
    build_model_features,
    path_context_from_source,
)

# Filter feature schema 4 is the path+identity schema; the old schema 3
# feature list is intentionally no longer supported by new packages.
FILTER_FEATURE_SCHEMA_VERSION = "4.0.0"
CORE_FILTER_FEATURES = MODEL_FEATURE_NAMES
LOCATION_FILTER_FEATURES = ()
PROXY_FILTER_FEATURES = ()
FILTER_FEATURES = MODEL_FEATURE_NAMES

CORE_READINESS = "core"
PROXY_READINESS = "proxy"
READINESS_STATES = (CORE_READINESS, PROXY_READINESS)


@dataclass(frozen=True)
class FilterFeatureResult:
    schema_version: str
    features: Mapping[str, float]
    available_features: FrozenSet[str]
    readiness: str

    def __post_init__(self) -> None:
        if self.schema_version != FILTER_FEATURE_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported filter feature schema: {self.schema_version}"
            )
        if self.readiness not in READINESS_STATES:
            raise ValueError(f"Unsupported filter readiness: {self.readiness}")
        available = frozenset(self.available_features)
        if available != frozenset(self.features):
            raise ValueError(
                "Declared filter availability must match the value block exactly"
            )
        unknown = available - set(FILTER_FEATURES)
        if unknown:
            raise ValueError(f"Unknown filter features: {sorted(unknown)}")
        for name, value in self.features.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Filter feature {name!r} must be numeric")
            if not math.isfinite(float(value)):
                raise ValueError(f"Filter feature {name!r} must be finite")
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))
        object.__setattr__(self, "available_features", available)

    def to_dict(self) -> Dict[str, object]:
        return {
            "filter_feature_schema_version": self.schema_version,
            "readiness": self.readiness,
            "filter_features": {
                name: float(value) for name, value in self.features.items()
            },
            "filter_available_features": sorted(self.available_features),
        }


class FilterFeatureBuilder:
    """Build the path+identity model feature block from one snapshot."""

    def build(
        self,
        snapshot: Any,
        event_features: Mapping[str, float],
        *,
        event_id: int = 0,
        event_direction: int = 0,
        trigger_level: str = "",
        reading: str = "rotation",
        side: int = 0,
    ) -> FilterFeatureResult:
        source = snapshot.source
        context = snapshot.candle_context
        levels = dict(getattr(context, "levels", {}) or {})
        event_timestamp = float(getattr(source, "event_timestamp", 0.0) or 0.0)
        path = path_context_from_source(
            source, event_timestamp, levels=levels
        )
        path_context = path["path_context"]
        features = build_model_features(
            path["path_ticks"],
            side=int(side),
            event_direction=int(event_direction),
            event_id=int(event_id),
            reading=str(reading),
            trigger_level=str(trigger_level),
            zone_3=float(event_features.get("zone_3", 0.0) or 0.0),
            atr3=float(path_context["atr3"]),
            atr7=float(path_context["atr7"]),
            range3=float(path_context["range3"]),
        )
        return FilterFeatureResult(
            schema_version=FILTER_FEATURE_SCHEMA_VERSION,
            features=features,
            available_features=frozenset(features),
            readiness=CORE_READINESS,
        )


__all__ = [
    "CORE_FILTER_FEATURES",
    "CORE_READINESS",
    "FILTER_FEATURES",
    "FILTER_FEATURE_SCHEMA_VERSION",
    "FilterFeatureBuilder",
    "FilterFeatureResult",
    "LOCATION_FILTER_FEATURES",
    "PROXY_FILTER_FEATURES",
    "PROXY_READINESS",
    "READINESS_STATES",
]
