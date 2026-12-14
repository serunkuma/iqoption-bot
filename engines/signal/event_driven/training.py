"""Offline per-asset regression training for auction event price deltas."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Dict, List, Mapping, Sequence

from .contract import EVENT_EXPIRY_SECONDS, TRAINED_ARTIFACT_SCHEMA_VERSION
from .dataset import read_training_records
from .feature_schema import FEATURE_NAMES, FEATURE_SCHEMA_VERSION
from .labels import EXPIRY_SECONDS

MIN_WALK_FORWARD_TRAIN_SAMPLES = 20


@dataclass(frozen=True)
class TrainingResult:
    asset: str
    version: str
    artifact_path: Path
    samples_by_expiry: Mapping[int, int]
    metrics_by_expiry: Mapping[int, Mapping[str, float]]


def train_signal_models(
    dataset_path: Path,
    output_root: Path,
    asset: str,
    version: str,
    min_samples: int = 100,
    expiries: Sequence[int] = EXPIRY_SECONDS,
    allow_small_dataset: bool = False,
) -> TrainingResult:
    """Train one regressor per expiry after purged chronological validation."""
    if not asset or Path(asset).name != asset or asset in (".", ".."):
        raise ValueError("Asset must be a non-empty path-safe name")
    if not version or Path(version).name != version or version in (".", ".."):
        raise ValueError("Version must be a non-empty path-safe name")
    minimum_samples = 3 if allow_small_dataset else MIN_WALK_FORWARD_TRAIN_SAMPLES
    if min_samples < minimum_samples:
        raise ValueError(f"min_samples must be at least {minimum_samples}")
    selected_expiries = tuple(expiries)
    if selected_expiries != EXPIRY_SECONDS:
        raise ValueError(
            "Event training serves a fixed "
            f"{EVENT_EXPIRY_SECONDS}-second horizon; expiries must be "
            f"{list(EXPIRY_SECONDS)}"
        )

    purge_min_samples = 3 if allow_small_dataset else MIN_WALK_FORWARD_TRAIN_SAMPLES
    records = [
        row
        for row in read_training_records(dataset_path)
        if row["asset"] == asset and set(FEATURE_NAMES) <= set(row["features"])
    ]
    if not records:
        raise ValueError(
            f"No complete training records found for asset {asset}; "
            "every value in the schema must be present"
        )
    pip_sizes = {float(row["pip_size"]) for row in records}
    if len(pip_sizes) != 1:
        raise ValueError("An asset's training records must use one consistent pip size")
    label_delays = {float(row["max_tick_delay_seconds"]) for row in records}
    if len(label_delays) != 1:
        raise ValueError("Training records must use one consistent forward-label tick delay")

    try:
        import joblib
        import numpy as np
        from sklearn.ensemble import HistGradientBoostingRegressor
    except ImportError as exc:
        raise RuntimeError(
            "Signal training requires the project's scikit-learn, numpy, and joblib dependencies"
        ) from exc

    models = {}
    samples_by_expiry: Dict[int, int] = {}
    metrics_by_expiry: Dict[int, Mapping[str, float]] = {}
    for expiry in selected_expiries:
        eligible = [
            row
            for row in records
            if str(expiry) in row["delta_pips_by_expiry"]
        ]
        eligible.sort(key=lambda row: float(row["timestamp"]))
        if len(eligible) < min_samples:
            raise ValueError(
                f"Insufficient {expiry}s labels for {asset}: {len(eligible)} < {min_samples}"
            )

        X = np.asarray(
            [
                [float(row["features"][name]) for name in FEATURE_NAMES]
                for row in eligible
            ],
            dtype=float,
        )
        y = np.asarray(
            [float(row["delta_pips_by_expiry"][str(expiry)]) for row in eligible],
            dtype=float,
        )
        timestamps = np.asarray([float(row["timestamp"]) for row in eligible], dtype=float)
        metrics = _walk_forward_metrics(
            X,
            y,
            timestamps,
            expiry,
            HistGradientBoostingRegressor,
            purge_min_samples=purge_min_samples,
        )
        final_model = _new_regressor(HistGradientBoostingRegressor)
        final_model.fit(X, y)
        models[expiry] = (final_model, metrics)
        samples_by_expiry[expiry] = len(eligible)
        metrics_by_expiry[expiry] = metrics

    output_root.mkdir(parents=True, exist_ok=True)
    artifact_path = output_root / asset / version
    if artifact_path.exists():
        raise FileExistsError(f"Model artifact already exists: {artifact_path}")
    artifact_path.parent.mkdir(parents=True, exist_ok=True)

    metadata = {
        "artifact_schema_version": TRAINED_ARTIFACT_SCHEMA_VERSION,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "asset": asset,
        "version": version,
        "pip_size": next(iter(pip_sizes)),
        "target": "signed_future_price_delta",
        "target_units": "asset_pips",
        "label_rule": "first_tick_at_or_after_expiry_within_max_tick_delay_seconds",
        "max_tick_delay_seconds": next(iter(label_delays)),
        # The event contract serves exactly one horizon; it is recorded so an
        # artifact cannot be silently reused for a different duration.
        "fixed_expiry_seconds": EVENT_EXPIRY_SECONDS,
        "expiries_seconds": list(selected_expiries),
        "training_samples": samples_by_expiry,
        "walk_forward_metrics": {
            str(expiry): dict(metrics)
            for expiry, metrics in metrics_by_expiry.items()
        },
        "sample_limited": bool(
            allow_small_dataset
            or any(count < MIN_WALK_FORWARD_TRAIN_SAMPLES for count in samples_by_expiry.values())
        ),
        "walk_forward_purge_min_samples": purge_min_samples,
        "estimator": "HistGradientBoostingRegressor",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    with tempfile.TemporaryDirectory(prefix=f".{version}.", dir=artifact_path.parent) as temp_dir:
        temporary_path = Path(temp_dir) / "artifact"
        temporary_path.mkdir()
        for expiry, (model, _) in models.items():
            joblib.dump(model, temporary_path / f"delta_{expiry}s.joblib")
        with (temporary_path / "metadata.json").open("w", encoding="utf-8") as output:
            json.dump(metadata, output, indent=2, allow_nan=False)
            output.write("\n")
        os.replace(temporary_path, artifact_path)

    return TrainingResult(
        asset=asset,
        version=version,
        artifact_path=artifact_path,
        samples_by_expiry=samples_by_expiry,
        metrics_by_expiry=metrics_by_expiry,
    )


def _walk_forward_metrics(
    X,
    y,
    timestamps,
    expiry: int,
    estimator_class,
    *,
    purge_min_samples: int = MIN_WALK_FORWARD_TRAIN_SAMPLES,
) -> Mapping[str, float]:
    count = len(y)
    first_test_start = int(count * 0.60)
    second_test_start = int(count * 0.80)
    folds = (
        (first_test_start, second_test_start),
        (second_test_start, count),
    )
    all_actual = []
    all_predicted = []
    for test_start_index, test_end_index in folds:
        if test_end_index - test_start_index < 2:
            raise ValueError("Insufficient test samples for two walk-forward folds")
        test_start_time = timestamps[test_start_index]
        train_indices = [
            index
            for index in range(test_start_index)
            if timestamps[index] + expiry < test_start_time
        ]
        if len(train_indices) < purge_min_samples:
            raise ValueError(
                f"Purging leaves fewer than {purge_min_samples} "
                f"training samples for {expiry}s walk-forward fold"
            )
        model = _new_regressor(estimator_class)
        model.fit(X[train_indices], y[train_indices])
        predicted = model.predict(X[test_start_index:test_end_index])
        all_actual.extend(y[test_start_index:test_end_index].tolist())
        all_predicted.extend(predicted.tolist())

    residuals = [actual - predicted for actual, predicted in zip(all_actual, all_predicted)]
    absolute_errors = [abs(error) for error in residuals]
    squared_errors = [error * error for error in residuals]
    directional_matches = [
        (actual > 0) == (predicted > 0)
        for actual, predicted in zip(all_actual, all_predicted)
        if actual != 0 and predicted != 0
    ]
    return {
        "mae_pips": mean(absolute_errors),
        "rmse_pips": math.sqrt(mean(squared_errors)),
        "zero_delta_baseline_mae_pips": mean(abs(actual) for actual in all_actual),
        "directional_accuracy": (
            sum(directional_matches) / len(directional_matches)
            if directional_matches
            else 0.0
        ),
        "directional_samples": float(len(directional_matches)),
        "walk_forward_test_samples": float(len(all_actual)),
    }


def _new_regressor(estimator_class):
    return estimator_class(
        max_iter=100,
        max_leaf_nodes=15,
        min_samples_leaf=10,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=42,
    )


__all__ = [
    "MIN_WALK_FORWARD_TRAIN_SAMPLES",
    "TRAINED_ARTIFACT_SCHEMA_VERSION",
    "TrainingResult",
    "train_signal_models",
]
