"""Two-model package inference for the event engine.

Loads artifact schema 3, validates both feature contracts, and exposes the
directional and filter predictions used by runtime serving.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from .contract import (
    EVENT_EXPIRY_SECONDS,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .feature_schema import FEATURE_NAMES, FEATURE_SCHEMA_VERSION
from .filter_features import FILTER_FEATURES, FILTER_FEATURE_SCHEMA_VERSION
from .location_features import (
    DIRECTION_LOCATION_FEATURES,
    direction_location_values,
)
from .regimes import profile_for, validate_regime_document

MODEL1_FEATURE_COLUMNS = ("m1_side", "m1_up_score", "m1_margin")
TICK_WINDOW_FEATURES = (
    "velocity_5s",
    "velocity_15s",
    "velocity_30s",
    "acceleration_5s",
    "acceleration_15s",
    "jerk_dispersion_30s",
    "chop_ratio_30s",
    "sign_flip_rate_30s",
    "tick_burstiness_5s_30s",
    "realized_vol_ratio_5s_30s",
)


@dataclass(frozen=True)
class DirectionPrediction:
    side: int
    up_score: float
    margin: float


class TrainedPackageEngine:
    """Immutable loaded package plus an in-session adopted model state."""

    def __init__(self, artifact_path: Path, asset: str) -> None:
        self.artifact_path = Path(artifact_path)
        metadata_path = self.artifact_path / "metadata.json"
        with metadata_path.open("r", encoding="utf-8") as source:
            metadata = json.load(source)
        self._validate(metadata, asset)
        validate_regime_document(metadata.get("regime_profiles"))
        try:
            import joblib
        except ImportError as exc:
            raise RuntimeError("Package inference requires joblib") from exc
        self.metadata = metadata
        self.asset = asset
        self.version = str(metadata.get("version"))
        self.regime_document = metadata.get("regime_profiles") or {}
        self.assets = list(metadata.get("assets") or [metadata.get("asset", asset)])
        self.dead_band = float(metadata["directional"]["dead_band"])
        self.filter_threshold = float(metadata["filter"]["threshold"])
        self.location_policy = dict(
            (metadata["filter"].get("location_policy") or {})
        )
        self.direction_medians = dict(
            metadata["directional"]["preprocessor"]["medians"]
        )
        filter_preprocessor = metadata["filter"]["preprocessor"]
        self.filter_medians = dict(filter_preprocessor["medians"])
        self.asset_columns = list(
            metadata.get("asset_columns")
            or filter_preprocessor.get("asset_columns")
            or self.assets
        )
        self.direction_derived_features = list(
            metadata.get("directional_derived_features")
            or (metadata.get("directional") or {}).get("derived_features")
            or DIRECTION_LOCATION_FEATURES
        )
        self.directional_model = joblib.load(
            self.artifact_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
        )
        self.filter_model = joblib.load(self.artifact_path / "filter.joblib")

    @staticmethod
    def _validate(metadata: Mapping[str, object], asset: str) -> None:
        if metadata.get("artifact_schema_version") != TRAINED_PACKAGE_SCHEMA_VERSION:
            raise ValueError("Unsupported package artifact schema")
        if metadata.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
            raise ValueError("Package directional feature contract is incompatible")
        if metadata.get("feature_names") != list(FEATURE_NAMES):
            raise ValueError("Package directional feature ordering is incompatible")
        if metadata.get("filter_feature_schema_version") != FILTER_FEATURE_SCHEMA_VERSION:
            raise ValueError("Package filter feature contract is incompatible")
        if metadata.get("filter_feature_names") != list(FILTER_FEATURES):
            raise ValueError("Package filter feature ordering is incompatible")
        if metadata.get("fixed_expiry_seconds") != EVENT_EXPIRY_SECONDS:
            raise ValueError("Package does not declare the fixed 60-second horizon")
        assets = metadata.get("assets") or [metadata.get("asset")]
        if asset not in assets and metadata.get("unknown_asset_policy") != "all_zero_one_hot":
            raise ValueError(
                f"Package was not trained for asset {asset!r}; trained {assets!r}"
            )
        if not isinstance(metadata.get("directional"), Mapping):
            raise ValueError("Package has no directional model metadata")
        if not isinstance(metadata.get("filter"), Mapping):
            raise ValueError("Package has no filter model metadata")
        preprocessor = metadata["filter"].get("preprocessor")
        if not isinstance(preprocessor, Mapping) or not isinstance(
            preprocessor.get("medians"), Mapping
        ):
            raise ValueError("Package filter preprocessor is incomplete")

    def predict_direction(
        self,
        features: Mapping[str, float],
        asset: str,
        *,
        event=None,
        levels: Optional[Mapping[str, float]] = None,
        event_id: int = 0,
        event_direction: int = 0,
        trigger_level: str = "",
    ) -> DirectionPrediction:
        import numpy as np

        if event is not None:
            levels = getattr(event, "levels", levels)
            event_id = int(getattr(event, "event_id", event_id))
            event_direction = int(getattr(event, "event_direction", event_direction))
            trigger_level = str(getattr(event, "trigger_level", trigger_level))
            price = float(getattr(event, "price", 0.0))
        else:
            price = float(features.get("price", 0.0)) if "price" in features else 0.0
        derived = direction_location_values(
            features=features,
            levels=levels or {},
            price=price,
            event_id=event_id,
            event_direction=event_direction,
            trigger_level=trigger_level,
            timestamp=float(getattr(event, "timestamp", 0.0)) if event is not None else 0.0,
        )
        vector = []
        for name in FEATURE_NAMES:
            vector.append(
                float(features[name])
                if name in features
                else float(self.direction_medians.get(name, 0.0))
            )
        for name in self.direction_derived_features:
            value = derived.get(name)
            vector.append(
                float(value)
                if value is not None
                else float(self.direction_medians.get(name, 0.0))
            )
        vector.extend(
            1.0 if name in features else 0.0 for name in FEATURE_NAMES
        )
        vector.extend(
            1.0 if asset == column else 0.0 for column in self.asset_columns
        )
        matrix = np.asarray([vector], dtype=float)
        probability = float(self.directional_model.predict_proba(matrix)[0, 1])
        side = 1 if probability >= 0.5 else -1
        return DirectionPrediction(
            side=side,
            up_score=probability,
            margin=abs(probability - 0.5),
        )

    def regime_selection(
        self,
        timestamp: float,
        features: Mapping[str, object],
    ) -> Tuple[Optional[str], Optional[Mapping[str, object]]]:
        """Return the causal regime key and profile for one event."""

        return profile_for(self.regime_document, timestamp, features)

    def regime_key(self, timestamp: float, features: Mapping[str, object]) -> Optional[str]:
        key, _ = self.regime_selection(timestamp, features)
        return key

    def regime_profile(
        self, timestamp: float, features: Mapping[str, object]
    ) -> Optional[Mapping[str, object]]:
        _, profile = self.regime_selection(timestamp, features)
        return profile

    def location_adjustment(
        self,
        filter_features: Mapping[str, float],
        reading: str,
        policy: Optional[Mapping[str, object]] = None,
    ) -> float:
        """Rule-based location prior applied on top of the filter score."""

        policy = self.location_policy if policy is None else policy
        if not policy:
            return 0.0
        extension = float(
            filter_features.get("loc_breakout_extension_atr", 0.0) or 0.0
        )
        extension_min = float(policy.get("extension_min", 0.10))
        rotation_max = float(policy.get("rotation_max", 0.25))
        if reading == "continuation" and extension > extension_min:
            return -float(policy.get("continuation_penalty", 0.0))
        if reading == "rotation" and extension_min < extension <= rotation_max:
            return float(policy.get("rotation_boost", 0.0))
        return 0.0

    def predict_filter(
        self,
        filter_features: Mapping[str, float],
        *,
        asset: str,
        side: int,
        up_score: float,
        margin: float,
        readiness: str,
    ) -> float:
        import numpy as np

        values = []
        for name in FILTER_FEATURES:
            value = filter_features.get(name)
            values.append(
                float(value)
                if value is not None
                else float(self.filter_medians.get(name, 0.0))
            )
        values.append(
            1.0
            if any(name in filter_features for name in TICK_WINDOW_FEATURES)
            else 0.0
        )
        values.append(1.0 if readiness == "proxy" else 0.0)
        values.append(float(side))
        values.append(float(up_score))
        values.append(float(margin))
        values.extend(
            1.0 if asset == column else 0.0 for column in self.asset_columns
        )
        matrix = np.asarray([values], dtype=float)
        return float(self.filter_model.predict_proba(matrix)[0, 1])


__all__ = ["DirectionPrediction", "TrainedPackageEngine"]
