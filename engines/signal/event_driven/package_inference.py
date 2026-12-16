"""Two-model package inference for the event engine.

Loads artifact schema 5, validates both feature contracts, and exposes the
calibrated win probabilities used by runtime serving.

* ``predict_direction`` returns P(the rule-chosen side wins the 60s contract).
* ``predict_filter`` returns the raw filter score; ``calibrate_filter`` maps it
  to a calibrated win probability used against the EV threshold.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple

from .contract import (
    EVENT_EXPIRY_SECONDS,
    SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS,
)
from .feature_schema import FEATURE_NAMES, FEATURE_SCHEMA_VERSION
from .filter_features import FILTER_FEATURES, FILTER_FEATURE_SCHEMA_VERSION
from .path_features import (
    MODEL_FEATURE_NAMES,
    PATH_MODEL_FEATURE_SCHEMA_VERSION,
)
from .trade_classification import (
    CANDIDATE_POLICIES,
    CANDIDATE_POLICY_FULL,
)

MODEL1_FEATURE_COLUMNS = ("m1_win_probability", "m1_margin")


@dataclass(frozen=True)
class DirectionPrediction:
    side: int
    up_score: float
    margin: float


class TrainedPackageEngine:
    """Immutable loaded package plus the calibrated filter curve."""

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
        self.version = str(metadata.get("version"))
        self.candidate_policy = str(
            metadata.get("candidate_policy") or CANDIDATE_POLICY_FULL
        )
        # v4 packages predate event-2 continuation and must keep the legacy
        # six-family universe; packages trained on the ten-family schema set
        # this flag explicitly.
        self.supports_event2_continuation = bool(
            metadata.get("event2_continuation", False)
        )
        self.assets = list(metadata.get("assets") or [metadata.get("asset", asset)])
        self.filter_threshold = float(metadata["filter"]["threshold"])
        self.payout_rate = float(metadata["filter"].get("payout_rate", 0.86))
        calibration = metadata["filter"].get("calibration") or {}
        self.calibration_x = [float(v) for v in calibration.get("x", [0.0, 1.0])]
        self.calibration_y = [float(v) for v in calibration.get("y", [0.0, 1.0])]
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
        self.directional_feature_schema_version = str(
            metadata.get("directional_feature_schema_version")
            or metadata.get("feature_schema_version")
            or ""
        )
        self.directional_feature_names = list(
            metadata.get("directional_feature_names")
            or metadata.get("feature_names")
            or MODEL_FEATURE_NAMES
        )
        self.filter_feature_names = list(
            metadata.get("filter_feature_names") or FILTER_FEATURES
        )
        self.filter_feature_schema_version = str(
            metadata.get("filter_feature_schema_version") or ""
        )
        self.direction_derived_features = list(
            metadata.get("directional_derived_features")
            or (metadata.get("directional") or {}).get("derived_features")
            or ()
        )
        self.directional_model = joblib.load(
            self.artifact_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
        )
        self.filter_model = joblib.load(self.artifact_path / "filter.joblib")

    @staticmethod
    def _validate(metadata: Mapping[str, object], asset: str) -> None:
        schema = metadata.get("artifact_schema_version")
        if schema not in SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS:
            raise ValueError(
                "Unsupported package artifact schema: rebuild the package"
            )
        if schema == 5:
            # Legacy v0-v2 packages predate the candidate policy and generated
            # every schema reading for every event.
            policy = str(metadata.get("candidate_policy") or CANDIDATE_POLICY_FULL)
        else:
            policy_value = metadata.get("candidate_policy")
            if not isinstance(policy_value, str) or not policy_value:
                raise ValueError("Schema 6 package has no candidate_policy")
            policy = policy_value
        if policy not in CANDIDATE_POLICIES:
            raise ValueError(f"Unsupported candidate policy: {policy!r}")
        if schema >= 7:
            if (
                metadata.get("directional_feature_schema_version")
                != PATH_MODEL_FEATURE_SCHEMA_VERSION
            ):
                raise ValueError("Package directional path feature contract is incompatible")
            if metadata.get("directional_feature_names") != list(MODEL_FEATURE_NAMES):
                raise ValueError("Package directional feature ordering is incompatible")
            if metadata.get("filter_feature_schema_version") != FILTER_FEATURE_SCHEMA_VERSION:
                raise ValueError("Package filter feature contract is incompatible")
            if metadata.get("filter_feature_names") != list(FILTER_FEATURES):
                raise ValueError("Package filter feature ordering is incompatible")
        else:
            raise ValueError(
                "Package artifact schema is older than the path-feature contract; retrain v4"
            )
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
        reading: str = "rotation",
        side: int = 1,
    ) -> DirectionPrediction:
        """P(the candidate's rule-chosen side wins the 60s contract)."""

        import numpy as np

        vector = []
        for name in self.directional_feature_names:
            vector.append(
                float(features[name])
                if name in features and features[name] is not None
                else float(self.direction_medians.get(name, 0.0))
            )
        vector.extend(1.0 if asset == column else 0.0 for column in self.asset_columns)
        matrix = np.asarray([vector], dtype=float)
        probability = float(self.directional_model.predict_proba(matrix)[0, 1])
        return DirectionPrediction(
            side=int(side),
            up_score=probability,
            margin=abs(probability - 0.5),
        )

    def regime_selection(
        self,
        timestamp: float,
        features: Mapping[str, object],
    ) -> Tuple[Optional[str], Optional[Mapping[str, object]]]:
        """Regime policy was removed; retained as a no-op for compatibility."""

        return None, None

    def regime_key(self, timestamp: float, features: Mapping[str, object]) -> Optional[str]:
        return None

    def regime_profile(
        self, timestamp: float, features: Mapping[str, object]
    ) -> Optional[Mapping[str, object]]:
        return None

    def location_adjustment(
        self,
        filter_features: Mapping[str, float],
        reading: str,
        policy: Optional[Mapping[str, object]] = None,
    ) -> float:
        """Location policy was removed; the filter sees location geometry."""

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
        for name in self.filter_feature_names:
            value = filter_features.get(name)
            values.append(
                float(value)
                if value is not None
                else float(self.filter_medians.get(name, 0.0))
            )
        values.append(float(up_score))
        values.append(float(margin))
        values.extend(
            1.0 if asset == column else 0.0 for column in self.asset_columns
        )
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


__all__ = ["DirectionPrediction", "TrainedPackageEngine"]
