"""Pinned-artifact inference for signed future-price-delta forecasts."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Tuple

from .contract import (
    EVENT_EXPIRY_SECONDS,
    SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS,
    TRAINED_ARTIFACT_SCHEMA_VERSION,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .feature_schema import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    EventSnapshot,
    validate_market_feature_values,
)
from .labels import EXPIRY_SECONDS


@dataclass(frozen=True)
class PriceDeltaForecast:
    expiry_seconds: int
    predicted_delta_pips: float
    direction: str
    calibrated_probability: float


class TrainedSignalEngine:
    """Load one immutable per-asset artifact and forecast the fixed 60-second horizon."""

    def __init__(self, artifact_path: Path, asset: str) -> None:
        metadata_path = artifact_path / "metadata.json"
        with metadata_path.open("r", encoding="utf-8") as source:
            metadata = json.load(source)
        schema = metadata.get("artifact_schema_version")
        if schema in SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS:
            raise ValueError(
                "Two-model training packages are served by TrainedPackageEngine, "
                "not TrainedSignalEngine"
            )
        if schema != TRAINED_ARTIFACT_SCHEMA_VERSION:
            raise ValueError(
                "Unsupported trained signal artifact schema; the runtime "
                f"accepts schema {TRAINED_ARTIFACT_SCHEMA_VERSION}, while "
                f"schema {TRAINED_PACKAGE_SCHEMA_VERSION} is the offline "
                "two-model package"
            )
        if metadata.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
            raise ValueError("Trained artifact feature schema is incompatible")
        if metadata.get("feature_names") != list(FEATURE_NAMES):
            raise ValueError("Trained artifact feature ordering is incompatible")
        if metadata.get("target_units") != "asset_pips":
            raise ValueError("Trained artifact does not predict asset-specific pips")
        pip_size = metadata.get("pip_size")
        if (
            isinstance(pip_size, bool)
            or not isinstance(pip_size, (int, float))
            or not math.isfinite(pip_size)
            or pip_size <= 0
        ):
            raise ValueError("Trained artifact has no valid asset pip size")
        if metadata.get("asset") != asset:
            raise ValueError(
                f"Artifact asset {metadata.get('asset')!r} does not match requested asset {asset!r}"
            )
        expiries = metadata.get("expiries_seconds")
        if not isinstance(expiries, list) or not expiries:
            raise ValueError("Trained artifact has no expiry models")
        if any(expiry not in EXPIRY_SECONDS for expiry in expiries):
            raise ValueError("Trained artifact contains an unsupported expiry")
        if list(expiries) != list(EXPIRY_SECONDS):
            raise ValueError(
                "Trained artifact must contain exactly the fixed "
                f"{EVENT_EXPIRY_SECONDS}-second event model; got {expiries}"
            )
        if metadata.get("fixed_expiry_seconds") != EVENT_EXPIRY_SECONDS:
            raise ValueError(
                "Trained artifact does not declare the fixed "
                f"{EVENT_EXPIRY_SECONDS}-second event contract"
            )

        try:
            import joblib
            import numpy as np
        except ImportError as exc:
            raise RuntimeError(
                "Trained signal inference requires the project's joblib and numpy dependencies"
            ) from exc

        self._numpy = np
        self.asset = asset
        self.version = metadata["version"]
        self.artifact_path = artifact_path
        self.metadata = metadata
        self._walk_forward_metrics = metadata.get("walk_forward_metrics", {}) or {}
        self._models: Dict[int, object] = {}
        for expiry in expiries:
            model_path = artifact_path / f"delta_{expiry}s.joblib"
            if not model_path.is_file():
                raise FileNotFoundError(f"Trained model file is missing: {model_path}")
            self._models[int(expiry)] = joblib.load(model_path)

    def forecast(self, event: EventSnapshot) -> Tuple[PriceDeltaForecast, ...]:
        self._validate_event(event)
        vector = self._feature_vector(event)
        forecasts = []
        for expiry, model in sorted(self._models.items()):
            predicted_delta = float(model.predict(vector)[0])
            if not math.isfinite(predicted_delta):
                raise ValueError(f"Model produced a non-finite forecast for {expiry}s")
            direction = "CALL" if predicted_delta > 0 else "PUT" if predicted_delta < 0 else "ABSTAIN"
            metrics = self._walk_forward_metrics.get(str(expiry), {}) or {}
            accuracy = float(metrics.get("directional_accuracy", 0.5) or 0.5)
            confidence = max(0.5, min(0.99, accuracy))
            forecasts.append(
                PriceDeltaForecast(
                    expiry_seconds=expiry,
                    predicted_delta_pips=predicted_delta,
                    direction=direction,
                    calibrated_probability=confidence,
                )
            )
        return tuple(forecasts)

    def _validate_event(self, event: EventSnapshot) -> None:
        if event.asset != self.asset:
            raise ValueError(
                f"Event asset {event.asset!r} does not match loaded model asset {self.asset!r}"
            )
        if event.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise ValueError("Event feature schema is incompatible with the loaded artifact")
        validate_market_feature_values(event.features)

    def _feature_vector(self, event: EventSnapshot):
        missing = [name for name in FEATURE_NAMES if name not in event.features]
        if missing:
            raise ValueError(
                "Trained inference requires every schema value; missing="
                + ", ".join(sorted(missing))
            )
        return self._numpy.asarray(
            [[float(event.features[name]) for name in FEATURE_NAMES]],
            dtype=float,
        )


__all__ = ["PriceDeltaForecast", "TrainedSignalEngine"]
