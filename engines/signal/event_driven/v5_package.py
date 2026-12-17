"""Schema-dispatching v5 two-model package inference.

A v5 package (artifact schema 8) contains:

- a directional model predicting P(the rule-chosen candidate side wins 60s)
- a filter/critic model consuming the selected v5 feature vector plus the
  directional probability and margin, whose calibrated output gates placement

Both models consume the ordered ``feature_names`` subset pinned in metadata
from the canonical v5 feature registry. Missing feature values are filled from
metadata medians identically to training.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .contract import EVENT_EXPIRY_SECONDS, TRAINED_PACKAGE_SCHEMA_VERSION_V5
from .feature_schema import FEATURE_SCHEMA_VERSION
from .trade_classification import CANDIDATE_POLICIES, CANDIDATE_POLICY_FULL
from .v5_features import V5_FEATURE_NAMES, V5_FEATURE_SCHEMA_VERSION

MODEL1_FEATURE_COLUMNS = ("m1_win_probability", "m1_margin")


@dataclass(frozen=True)
class V5DirectionPrediction:
    side: int
    up_score: float
    margin: float


class TrainedPackageEngineV5:
    """Immutable loaded v5 package plus calibrated critic curve."""

    is_v5 = True
    model_generation = "v5"

    def __init__(self, artifact_path: Path, asset: str) -> None:
        self.artifact_path = Path(artifact_path)
        metadata_path = self.artifact_path / "metadata.json"
        with metadata_path.open("r", encoding="utf-8") as source:
            metadata = json.load(source)
        self._validate(metadata, asset)
        try:
            import joblib
        except ImportError as exc:
            raise RuntimeError("Package inference requires joblib") from exc
        self.metadata = metadata
        self.asset = asset
        self.version = str(metadata.get("version") or "")
        self.candidate_policy = str(
            metadata.get("candidate_policy") or CANDIDATE_POLICY_FULL
        )
        self.supports_event2_continuation = bool(
            metadata.get("event2_continuation", True)
        )
        self.assets = list(metadata.get("assets") or [metadata.get("asset", asset)])
        self.asset_columns = list(
            metadata.get("asset_columns")
            or (metadata.get("directional") or {})
            .get("preprocessor", {})
            .get("asset_columns")
            or self.assets
        )
        self.feature_schema_version = str(metadata.get("feature_schema_version"))
        self.feature_names = list(metadata.get("feature_names") or [])
        directional_meta = metadata["directional"]
        filter_meta = metadata["filter"]
        self.direction_medians = {
            str(key): float(value)
            for key, value in (
                directional_meta.get("preprocessor", {}).get("medians") or {}
            ).items()
        }
        self.filter_medians = {
            str(key): float(value)
            for key, value in (
                filter_meta.get("preprocessor", {}).get("medians") or {}
            ).items()
        }
        self.filter_threshold = float(filter_meta["threshold"])
        self.payout_rate = float(filter_meta.get("payout_rate", 0.86))
        calibration = filter_meta.get("calibration") or {}
        self.calibration_x = [float(v) for v in calibration.get("x", [0.0, 1.0])]
        self.calibration_y = [float(v) for v in calibration.get("y", [0.0, 1.0])]
        self.calibration_method = str(calibration.get("method") or "linear_interp")
        self.target = str(metadata.get("target") or "win_60s")
        self.model_id = str(
            metadata.get("model_id") or f"v5:{asset}:{self.version}"
        )
        self.directional_model = joblib.load(
            self.artifact_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
        )
        self.filter_model = joblib.load(self.artifact_path / "filter.joblib")
        self.feature_names_sha256 = hashlib.sha256(
            json.dumps(self.feature_names, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _validate(metadata: Mapping[str, Any], asset: str) -> None:
        schema = metadata.get("artifact_schema_version")
        if schema != TRAINED_PACKAGE_SCHEMA_VERSION_V5:
            raise ValueError(
                f"Unsupported v5 package artifact schema: {schema!r}"
            )
        if str(metadata.get("model_generation") or "v5") != "v5":
            raise ValueError("Package metadata model_generation must be 'v5'")
        if metadata.get("feature_schema_version") != V5_FEATURE_SCHEMA_VERSION:
            raise ValueError(
                "Package feature_schema_version is incompatible with the v5 registry"
            )
        names = metadata.get("feature_names")
        if (
            not isinstance(names, list)
            or not names
            or any(not isinstance(name, str) or not name for name in names)
            or len(set(names)) != len(names)
            or any(name not in set(V5_FEATURE_NAMES) for name in names)
        ):
            raise ValueError(
                "Package feature_names must be a non-empty ordered subset of the v5 registry"
            )
        policy = metadata.get("candidate_policy") or CANDIDATE_POLICY_FULL
        if policy not in CANDIDATE_POLICIES:
            raise ValueError(f"Unsupported candidate policy: {policy!r}")
        if metadata.get("fixed_expiry_seconds") != EVENT_EXPIRY_SECONDS:
            raise ValueError("Package does not declare the fixed 60-second horizon")
        assets = metadata.get("assets") or [metadata.get("asset")]
        if asset not in assets and metadata.get("unknown_asset_policy") != "all_zero_one_hot":
            raise ValueError(
                f"Package was not trained for asset {asset!r}; trained {assets!r}"
            )
        directional = metadata.get("directional")
        filter_meta = metadata.get("filter")
        if not isinstance(directional, Mapping):
            raise ValueError("Package has no directional model metadata")
        if not isinstance(filter_meta, Mapping):
            raise ValueError("Package has no filter model metadata")
        directional_pre = directional.get("preprocessor")
        if not isinstance(directional_pre, Mapping) or not isinstance(
            directional_pre.get("medians"), Mapping
        ):
            raise ValueError("Package directional preprocessor is incomplete")
        filter_pre = filter_meta.get("preprocessor")
        if not isinstance(filter_pre, Mapping) or not isinstance(
            filter_pre.get("medians"), Mapping
        ):
            raise ValueError("Package filter preprocessor is incomplete")
        directional_names = directional.get("feature_names")
        if directional_names is not None and list(directional_names) != list(names):
            raise ValueError("Package directional feature ordering is incompatible")
        filter_names = filter_meta.get("feature_names")
        if filter_names is not None and list(filter_names) != list(names):
            raise ValueError("Package filter feature ordering is incompatible")
        try:
            float(filter_meta["threshold"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Package filter threshold is missing") from exc
        if metadata.get("event_feature_schema_version") not in (
            None,
            FEATURE_SCHEMA_VERSION,
        ):
            raise ValueError("Package event feature schema metadata is incompatible")

    def _feature_vector(self, features: Mapping[str, Any], medians: Mapping[str, float]) -> List[float]:
        values: List[float] = []
        for name in self.feature_names:
            value = features.get(name)
            if value is None or isinstance(value, bool):
                values.append(float(medians.get(name, 0.0)))
            else:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    number = float(medians.get(name, 0.0))
                values.append(number if number == number else float(medians.get(name, 0.0)))
        return values

    def predict_direction(
        self,
        features: Mapping[str, Any],
        asset: str,
        *,
        event=None,
        levels: Optional[Mapping[str, float]] = None,
        event_id: int = 0,
        event_direction: int = 0,
        trigger_level: str = "",
        reading: str = "rotation",
        side: int = 1,
    ) -> V5DirectionPrediction:
        """First-stage directional candidate score."""
        import numpy as np

        vector = self._feature_vector(features, self.direction_medians)
        vector.extend(1.0 if asset == column else 0.0 for column in self.asset_columns)
        matrix = np.asarray([vector], dtype=float)
        probability = float(self.directional_model.predict_proba(matrix)[0, 1])
        return V5DirectionPrediction(
            side=int(side),
            up_score=probability,
            margin=abs(probability - 0.5),
        )

    def predict_filter(
        self,
        features: Mapping[str, Any],
        *,
        asset: str,
        side: int = 0,
        up_score: float = 0.0,
        margin: float = 0.0,
        readiness: str = "core",
    ) -> float:
        """Filter critic raw score from v5 features + directional output."""
        import numpy as np

        values = self._feature_vector(features, self.filter_medians)
        values.append(float(up_score))
        values.append(float(margin))
        values.extend(1.0 if asset == column else 0.0 for column in self.asset_columns)
        matrix = np.asarray([values], dtype=float)
        return float(self.filter_model.predict_proba(matrix)[0, 1])

    def calibrate_filter(self, raw_score: float) -> float:
        import numpy as np

        if len(self.calibration_x) != len(self.calibration_y) or not self.calibration_x:
            return float(raw_score)
        value = float(
            np.interp(
                float(raw_score),
                np.asarray(self.calibration_x, dtype=float),
                np.asarray(self.calibration_y, dtype=float),
            )
        )
        return max(0.0, min(1.0, value))

    def model_receipt(
        self,
        *,
        probability: float,
        directional_probability: float,
        filter_raw_score: float,
        threshold: Optional[float] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        receipt: Dict[str, Any] = {
            "model_id": self.model_id,
            "version": self.version,
            "model_generation": self.model_generation,
            "artifact_schema_version": TRAINED_PACKAGE_SCHEMA_VERSION_V5,
            "target": self.target,
            "probability": round(float(probability), 6),
            "rank_score": round(float(probability), 6),
            "feature_schema_version": self.feature_schema_version,
            "feature_names_sha256": self.feature_names_sha256,
            "calibration": {
                "method": self.calibration_method,
                "x": list(self.calibration_x),
                "y": list(self.calibration_y),
            },
            "threshold": round(
                float(self.filter_threshold if threshold is None else threshold), 6
            ),
            "attribution": {
                "directional_probability": round(
                    float(directional_probability), 6
                ),
                "filter_raw_score": round(float(filter_raw_score), 6),
                "filter_probability": round(float(probability), 6),
            },
        }
        if extra:
            receipt["attribution"].update(dict(extra))
        return receipt

    def regime_selection(self, timestamp: float, features: Mapping[str, Any]):
        return None, None

    def regime_key(self, timestamp: float, features: Mapping[str, Any]):
        return None

    def regime_profile(self, timestamp: float, features: Mapping[str, Any]):
        return None

    def location_adjustment(
        self,
        filter_features: Mapping[str, Any],
        reading: str,
        policy: Optional[Mapping[str, object]] = None,
    ) -> float:
        return 0.0


__all__ = [
    "MODEL1_FEATURE_COLUMNS",
    "TrainedPackageEngineV5",
    "V5DirectionPrediction",
]
