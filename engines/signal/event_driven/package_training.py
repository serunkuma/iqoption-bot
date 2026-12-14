"""Offline training for the event two-model package.

Model 1 is a directional classifier. Model 2 is a regime filter trained only on
out-of-fold Model 1 predictions and graded against the 60-second contract
outcome. The output is one package:

    data/signal_models/{asset}/{version}/
        metadata.json
        directional_60s.joblib
        filter.joblib

Nothing here touches the runtime. Serving the package is a separate contract.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import (
    EVENT_EXPIRY_SECONDS,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .dataset import read_training_records
from .feature_schema import (
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    READINGS_BY_EVENT,
)
from .filter_features import (
    CORE_FILTER_FEATURES,
    FILTER_FEATURES,
    FILTER_FEATURE_SCHEMA_VERSION,
    LOCATION_FILTER_FEATURES,
    PROXY_FILTER_FEATURES,
)
from .location_features import (
    DIRECTION_LOCATION_FEATURES,
    direction_location_values,
    filter_location_values,
)
from .regimes import (
    ACTIVITY_BUCKETS,
    ACTIVITY_FEATURE,
    REGIME_SCHEMA_VERSION,
    WEEKEND_PREFIX,
    activity_thresholds,
    is_weekend,
    regime_key,
)
from .trade_classification import candidate_direction

TIE_RULES: Tuple[str, ...] = ("loss", "push", "win")
DEFAULT_DEAD_BAND_GRID: Tuple[float, ...] = (0.0, 0.02, 0.05, 0.08)
DEFAULT_FILTER_GRID: Tuple[float, ...] = (0.0, 0.50, 0.55, 0.60, 0.65)
LOCATION_PENALTIES: Tuple[float, ...] = (0.0, 0.05, 0.10, 0.15, 0.20)
LOCATION_BOOSTS: Tuple[float, ...] = (0.0, 0.05, 0.10)
DEFAULT_LOCATION_POLICY: Dict[str, float] = {
    "continuation_penalty": 0.0,
    "rotation_boost": 0.0,
    "extension_min": 0.10,
    "rotation_max": 0.25,
}
MIN_META_SAMPLES = 10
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
MODEL1_FEATURE_COLUMNS = ("m1_side", "m1_up_score", "m1_margin")


@dataclass(frozen=True)
class PackageTrainingResult:
    asset: str
    version: str
    artifact_path: Path
    artifact_paths: Tuple[Path, ...]
    directional_samples: int
    meta_samples: int
    dead_band: float
    filter_threshold: float
    metrics: Mapping[str, object]


@dataclass(frozen=True)
class _MetaRow:
    timestamp: float
    asset: str
    side: int
    up_score: float
    margin: float
    filter_values: Mapping[str, float]
    readiness: str
    direction_correct: bool
    win: bool
    reading: str
    event_id: int
    event_direction: int
    trigger_level: str
    activity_value: float = 0.0


def train_two_model_package(
    dataset_paths: Sequence[Path],
    output_root: Path,
    assets: Sequence[str],
    version: str,
    *,
    tie_rule: str = "push",
    min_samples: int = 100,
    allow_small_dataset: bool = False,
    min_filter_coverage: float = 0.05,
    regime_min_samples: int = 200,
    regime_weekend: bool = True,
    outer_test_starts: Sequence[float] = (0.60, 0.80),
    random_state: int = 42,
    payout_rate: float = 0.86,
    purge_seconds: Optional[float] = None,
) -> PackageTrainingResult:
    """Train one pooled directional + filter package for the given assets."""
    if not assets:
        raise ValueError("At least one asset is required")
    if len(set(assets)) != len(assets):
        raise ValueError("Asset list must not contain duplicates")
    for asset in assets:
        if not asset or Path(asset).name != asset or asset in (".", ".."):
            raise ValueError("Asset must be a non-empty path-safe name")
    if not version or Path(version).name != version or version in (".", ".."):
        raise ValueError("Version must be a non-empty path-safe name")
    if tie_rule not in TIE_RULES:
        raise ValueError(f"tie_rule must be one of {TIE_RULES}")
    if not 0.0 < min_filter_coverage <= 1.0:
        raise ValueError("min_filter_coverage must be in (0, 1]")
    if regime_min_samples < 4:
        raise ValueError("regime_min_samples must be at least 4")
    starts = tuple(float(value) for value in outer_test_starts)
    if not starts or any(not 0.0 < value < 1.0 for value in starts):
        raise ValueError("outer_test_starts must be fractions in (0, 1)")
    if list(starts) != sorted(starts):
        raise ValueError("outer_test_starts must be ascending")

    minimum = 3 if allow_small_dataset else max(MIN_META_SAMPLES, min_samples)
    records = _load_records(dataset_paths, assets)
    total_rows = len(records)
    usable = [
        row
        for row in records
        if str(EVENT_EXPIRY_SECONDS) in row["delta_pips_by_expiry"]
    ]
    usable.sort(key=lambda row: float(row["timestamp"]))
    if len(usable) < minimum:
        raise ValueError(
            f"Insufficient 60-second rows for {assets}: {len(usable)} < {minimum}"
        )
    asset_columns = sorted({str(row["asset"]) for row in usable})
    sessions = sorted(
        {
            str((row.get("provenance") or {}).get("session_id", "unknown"))
            for row in usable
        }
    )
    entry_delays = {
        float(row.get("entry_delay_seconds", 0.0) or 0.0) for row in usable
    }
    if len(entry_delays) != 1:
        raise ValueError("Training rows must use one consistent entry delay")
    entry_delay_seconds = next(iter(entry_delays))

    try:
        from sklearn.ensemble import (
            HistGradientBoostingClassifier,
            RandomForestClassifier,
        )
        from sklearn.metrics import balanced_accuracy_score, roc_auc_score
    except ImportError as exc:
        raise RuntimeError(
            "Package training requires scikit-learn, numpy and joblib"
        ) from exc

    import numpy as np

    timestamps = np.asarray(
        [float(row["timestamp"]) for row in usable], dtype=float
    )
    deltas = np.asarray(
        [float(row["delta_pips_by_expiry"][str(EVENT_EXPIRY_SECONDS)]) for row in usable],
        dtype=float,
    )
    y_direction = np.asarray(
        [1 if delta > 0 else 0 if delta < 0 else -1 for delta in deltas],
        dtype=int,
    )
    direction_medians_all = _direction_medians(
        usable,
        [index for index in range(len(usable)) if y_direction[index] != -1],
        np,
    )
    purge_seconds = (
        max(300.0, float(EVENT_EXPIRY_SECONDS) + max(
            float(row.get("max_tick_delay_seconds", 0.0) or 0.0) for row in usable
        ))
        if purge_seconds is None
        else float(purge_seconds)
    )

    def new_directional():
        return HistGradientBoostingClassifier(
            max_iter=100,
            learning_rate=0.05,
            max_leaf_nodes=15,
            l2_regularization=1.0,
            early_stopping=False,
            random_state=random_state,
        )

    def new_filter():
        return RandomForestClassifier(
            n_estimators=200,
            max_depth=6,
            min_samples_leaf=20,
            class_weight="balanced",
            random_state=random_state,
            n_jobs=-1,
        )

    folds = _fold_bounds(len(usable), starts)
    fold_metrics: List[Dict[str, object]] = []
    pooled_rows: List[Dict[str, object]] = []
    chosen_bands: List[float] = []
    chosen_thresholds: List[float] = []
    chosen_policies: List[Dict[str, float]] = []
    evaluation_rows: List[_MetaRow] = []
    evaluation_scores: List[float] = []

    for test_start, test_end in folds:
        test_first_ts = timestamps[test_start]
        train_indices = [
            index
            for index in range(test_start)
            if timestamps[index] + purge_seconds <= test_first_ts
        ]
        train_non_tie = [index for index in train_indices if y_direction[index] != -1]
        if len(train_non_tie) < minimum or len(set(y_direction[train_non_tie])) < 2:
            continue
        oof = _oof_probabilities(
            usable,
            y_direction,
            timestamps,
            train_indices,
            purge_seconds,
            new_directional,
            asset_columns,
            np,
        )
        if len(oof) < MIN_META_SAMPLES // 2:
            continue
        meta_all = _build_meta_rows(
            oof,
            usable,
            deltas,
            tie_rule=tie_rule,
        )
        if len(meta_all) < MIN_META_SAMPLES // 2:
            continue

        direction_model = new_directional()
        train_matrix, train_medians = _direction_matrix(
            usable, train_non_tie, asset_columns, np
        )
        direction_model.fit(
            train_matrix, y_direction[train_non_tie]
        )
        test_indices = list(range(test_start, test_end))
        if not test_indices:
            continue
        test_matrix = _direction_matrix_with_medians(
            usable, test_indices, train_medians, asset_columns, np
        )
        up_scores = direction_model.predict_proba(test_matrix)[:, 1]

        dead_band, filter_threshold, location_policy = _select_thresholds(
            meta_all,
            min_coverage=min_filter_coverage,
            allow_small=allow_small_dataset,
            new_filter=new_filter,
            asset_columns=asset_columns,
            np=np,
            payout_rate=payout_rate,
        )
        chosen_bands.append(dead_band)
        chosen_thresholds.append(filter_threshold)
        chosen_policies.append(location_policy)
        filter_model, preprocessor = _fit_filter(
            meta_all, new_filter, asset_columns, np
        )

        # Evaluate the frozen fold models on the untouched test block.
        test_meta = _meta_for_test(
            test_indices,
            up_scores,
            usable,
            deltas,
            tie_rule,
        )
        test_filter_scores = _score_meta_rows(
            filter_model, preprocessor, test_meta, np
        )
        evaluation_rows.extend(test_meta)
        evaluation_scores.extend(float(score) for score in test_filter_scores)
        test_adjusted_scores = [
            float(score)
            + _location_adjustment(
                row,
                location_policy["continuation_penalty"],
                location_policy["rotation_boost"],
            )
            for row, score in zip(test_meta, test_filter_scores)
        ]
        fold_metrics.append(
            _evaluate(
                test_meta,
                test_adjusted_scores,
                dead_band=dead_band,
                threshold=filter_threshold,
            )
        )
        for meta_row, filter_score in zip(test_meta, test_adjusted_scores):
            pooled_rows.append(
                {
                    "timestamp": meta_row.timestamp,
                    "asset": meta_row.asset,
                    "side": meta_row.side,
                    "margin": meta_row.margin,
                    "filter_score": float(filter_score),
                    "win": meta_row.win,
                }
            )

    training_end = max(1, int(len(usable) * 0.60))
    training_activity_values = [
        float(row["features"].get(ACTIVITY_FEATURE))
        for row in usable[:training_end]
        if ACTIVITY_FEATURE in row["features"]
    ]
    activity_cutoffs = activity_thresholds(training_activity_values)
    weekend_enabled = False
    if regime_weekend and activity_cutoffs is not None:
        weekend_rows = sum(
            1 for row in usable[:training_end] if is_weekend(row["timestamp"])
        )
        weekday_rows = training_end - weekend_rows
        weekend_enabled = (
            weekend_rows >= regime_min_samples
            and weekday_rows >= regime_min_samples
        )
    regime_profiles = _build_regime_profiles(
        evaluation_rows,
        evaluation_scores,
        thresholds=activity_cutoffs,
        weekend_enabled=weekend_enabled,
        min_samples=regime_min_samples,
        min_coverage=min_filter_coverage,
        allow_small=allow_small_dataset,
        payout_rate=payout_rate,
    )

    dead_band = _conservative_snap(chosen_bands, DEFAULT_DEAD_BAND_GRID, 0.0)
    location_policy = _median_location_policy(chosen_policies)
    if evaluation_rows:
        adjusted_evaluation = [
            float(score)
            + _location_adjustment(
                row,
                location_policy["continuation_penalty"],
                location_policy["rotation_boost"],
            )
            for row, score in zip(evaluation_rows, evaluation_scores)
        ]
        filter_threshold = _select_global_threshold(
            evaluation_rows,
            adjusted_evaluation,
            dead_band=dead_band,
            min_coverage=min_filter_coverage,
            allow_small=allow_small_dataset,
            payout_rate=payout_rate,
        )
    else:
        filter_threshold = _conservative_snap(
            chosen_thresholds, DEFAULT_FILTER_GRID, 0.5
        )

    # Final models: directional on all labelled rows, filter on full-history OOF.
    final_direction_indices = [
        index for index in range(len(usable)) if y_direction[index] != -1
    ]
    if len(final_direction_indices) < minimum or len(
        set(y_direction[final_direction_indices])
    ) < 2:
        raise ValueError(
            "Directional training needs at least two classes and enough rows"
        )
    final_direction = new_directional()
    final_direction.fit(
        _direction_matrix_with_medians(
            usable,
            final_direction_indices,
            direction_medians_all,
            asset_columns,
            np,
        ),
        y_direction[final_direction_indices],
    )
    full_oof = _oof_probabilities(
        usable,
        y_direction,
        timestamps,
        list(range(len(usable))),
        purge_seconds,
        new_directional,
        asset_columns,
        np,
    )
    final_meta = _build_meta_rows(
        full_oof, usable, deltas, tie_rule=tie_rule
    )
    if len(final_meta) < MIN_META_SAMPLES // 2:
        raise ValueError(
            f"Insufficient meta-labelled rows for {assets}: {len(final_meta)}"
        )
    final_filter, preprocessor = _fit_filter(
        final_meta, new_filter, asset_columns, np
    )

    pooled = _aggregate_pooled(
        pooled_rows,
        dead_band=dead_band,
        threshold=filter_threshold,
        roc_auc_score=roc_auc_score,
    )

    directional_metrics = _directional_metrics(
        full_oof, y_direction, balanced_accuracy_score, roc_auc_score
    )
    directional_metrics["by_asset"] = {
        asset: _directional_metrics(
            {
                index: probability
                for index, probability in full_oof.items()
                if str(usable[index]["asset"]) == asset
            },
            y_direction,
            balanced_accuracy_score,
            roc_auc_score,
        )
        for asset in asset_columns
    }

    output_root.mkdir(parents=True, exist_ok=True)
    artifact_paths: List[Path] = []
    for asset in asset_columns:
        path = output_root / asset / version
        if path.exists():
            raise FileExistsError(f"Model package already exists: {path}")
        artifact_paths.append(path)

    pip_sizes = {
        asset: _single_value(
            [row for row in usable if row["asset"] == asset], "pip_size"
        )
        for asset in asset_columns
    }
    metadata = {
        "artifact_schema_version": TRAINED_PACKAGE_SCHEMA_VERSION,
        "package_kind": "asset_specific" if len(asset_columns) == 1 else "pooled",
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "directional_derived_features": list(DIRECTION_LOCATION_FEATURES),
        "filter_feature_schema_version": FILTER_FEATURE_SCHEMA_VERSION,
        "filter_feature_names": list(FILTER_FEATURES),
        "filter_core_features": list(CORE_FILTER_FEATURES),
        "filter_location_features": list(LOCATION_FILTER_FEATURES),
        "filter_proxy_features": list(PROXY_FILTER_FEATURES),
        "directional_missing_policy": "median_with_availability_indicator",
        "assets": list(asset_columns),
        "asset_columns": list(asset_columns),
        "unknown_asset_policy": "all_zero_one_hot",
        "version": version,
        "pip_sizes": pip_sizes,
        "fixed_expiry_seconds": EVENT_EXPIRY_SECONDS,
        "target": "two_reading_filter_with_location_geometry",
        "label_rule": {
            "directional": "sign_of_60s_price_delta_from_entry; exact_ties_excluded_from_fit",
            "filter": "rotation_and_continuation_candidates_win_the_60s_contract",
            "tie_rule": tie_rule,
            "entry_delay_seconds": entry_delay_seconds,
            "settlement_source": "replay_proxy_entry_price_plus_measured_delay",
            "max_tick_delay_seconds": _single_value(
                usable, "max_tick_delay_seconds"
            ),
        },
        "directional": {
            "estimator": "HistGradientBoostingClassifier",
            "direction_rule": "argmax_class_scores",
            "dead_band": dead_band,
            "derived_features": list(DIRECTION_LOCATION_FEATURES),
            "preprocessor": {
                "medians": direction_medians_all,
                "feature_columns": _direction_columns(asset_columns),
                "missing_policy": "median_with_availability_indicator",
                "asset_columns": list(asset_columns),
                "unknown_asset_policy": "all_zero_one_hot",
            },
            "metrics": directional_metrics,
        },
        "filter": {
            "estimator": "RandomForestClassifier",
            "threshold": filter_threshold,
            "threshold_selection": "expected_value_with_coverage_floor",
            "payout_rate": float(payout_rate),
            "min_filter_coverage": float(min_filter_coverage),
            "location_policy": location_policy,
            "preprocessor": preprocessor,
            "metrics": pooled,
        },
        "regime_profiles": regime_profiles,
        "validation": {
            "purge_seconds": purge_seconds,
            "outer_test_starts": list(starts),
            "folds": fold_metrics,
            "pooled": pooled,
            "regime_summary": regime_profiles.get("summary", {}),
        },
        "training_samples": {
            "dataset_rows": total_rows,
            "usable_rows": len(usable),
            "directional_fit": len(final_direction_indices),
            "meta_labelled": len(final_meta),
            "excluded_exact_ties": int((y_direction == -1).sum()),
        },
        "sessions": sessions,
        "session_count": len(sessions),
        "evidence_ready": len(sessions) >= 3,
        "sample_limited": bool(
            allow_small_dataset
            or len(usable) < max(min_samples, MIN_META_SAMPLES)
        ),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    base_temp = output_root / ".package-build"
    base_temp.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix=f".{version}.", dir=base_temp) as temp_dir:
        template = Path(temp_dir) / "template"
        template.mkdir()
        _dump(
            final_direction,
            template / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib",
        )
        _dump(final_filter, template / "filter.joblib")
        for index, artifact_path in enumerate(artifact_paths):
            package_temp = Path(temp_dir) / f"package-{index}"
            package_temp.mkdir()
            for name in (
                f"directional_{EVENT_EXPIRY_SECONDS}s.joblib",
                "filter.joblib",
            ):
                shutil.copy2(template / name, package_temp / name)
            asset_metadata = dict(metadata)
            asset_metadata["asset"] = artifact_path.parent.name
            asset_metadata["pip_size"] = pip_sizes[artifact_path.parent.name]
            with (package_temp / "metadata.json").open(
                "w", encoding="utf-8"
            ) as output:
                json.dump(asset_metadata, output, indent=2, allow_nan=False)
                output.write("\n")
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            _publish_directory(package_temp, artifact_path)

    return PackageTrainingResult(
        asset=asset_columns[0] if len(asset_columns) == 1 else ",".join(asset_columns),
        version=version,
        artifact_path=artifact_paths[0],
        artifact_paths=tuple(artifact_paths),
        directional_samples=len(final_direction_indices),
        meta_samples=len(final_meta),
        dead_band=dead_band,
        filter_threshold=filter_threshold,
        metrics={"directional": directional_metrics, "filter": pooled},
    )


def _load_records(
    dataset_paths: Sequence[Path], assets: Sequence[str]
) -> List[Dict[str, object]]:
    allowed = set(assets)
    records: List[Dict[str, object]] = []
    for path in dataset_paths:
        records.extend(
            row
            for row in read_training_records(path)
            if row["asset"] in allowed
        )
    return records


def _single_value(rows: Sequence[Mapping[str, object]], field: str) -> float:
    values = {float(row[field]) for row in rows}
    if len(values) != 1:
        raise ValueError(f"An asset's records must use one consistent {field}")
    return next(iter(values))


def _fold_bounds(count: int, starts: Sequence[float]) -> List[Tuple[int, int]]:
    bounds = []
    for index, fraction in enumerate(starts):
        start = int(count * fraction)
        end = int(count * starts[index + 1]) if index + 1 < len(starts) else count
        if end > start:
            bounds.append((start, end))
    return bounds


def _snap_to_grid(
    values: Sequence[float], grid: Sequence[float], fallback: float
) -> float:
    if not values:
        return float(fallback)
    center = float(median(values))
    return float(min(grid, key=lambda candidate: abs(candidate - center)))


def _conservative_snap(
    values: Sequence[float], grid: Sequence[float], fallback: float
) -> float:
    if not values:
        return float(fallback)
    target = float(min(values))
    return float(min(grid, key=lambda candidate: abs(candidate - target)))


def _direction_columns(asset_columns: Sequence[str]) -> List[str]:
    return (
        list(FEATURE_NAMES)
        + list(DIRECTION_LOCATION_FEATURES)
        + [f"{name}__available" for name in FEATURE_NAMES]
        + [f"asset::{name}" for name in asset_columns]
    )


def _direction_location_values(row: Mapping[str, object]) -> Dict[str, float]:
    return direction_location_values(
        features=row["features"],
        levels=row["levels"],
        price=float(row["event_price"]),
        event_id=int(row["event_id"]),
        event_direction=int(row["event_direction"]),
        trigger_level=str(row["trigger_level"]),
        timestamp=float(row["timestamp"]),
    )


def _direction_medians(rows, indices: Sequence[int], np) -> Dict[str, float]:
    medians: Dict[str, float] = {}
    for name in FEATURE_NAMES:
        values = [
            float(rows[index]["features"][name])
            for index in indices
            if name in rows[index]["features"]
        ]
        medians[name] = float(median(values)) if values else 0.0
    for name in DIRECTION_LOCATION_FEATURES:
        values = [
            float(_direction_location_values(rows[index])[name])
            for index in indices
        ]
        medians[name] = float(median(values)) if values else 0.0
    return medians


def _direction_matrix_with_medians(
    rows, indices: Sequence[int], medians, asset_columns: Sequence[str], np
):
    matrix = []
    for index in indices:
        row = rows[index]
        features = row["features"]
        location = _direction_location_values(row)
        vector = []
        for name in FEATURE_NAMES:
            if name in features:
                vector.append(float(features[name]))
            else:
                vector.append(float(medians[name]))
        for name in DIRECTION_LOCATION_FEATURES:
            vector.append(float(location[name]))
        vector.extend(
            1.0 if name in features else 0.0 for name in FEATURE_NAMES
        )
        asset = str(row["asset"])
        vector.extend(
            1.0 if asset == column else 0.0 for column in asset_columns
        )
        matrix.append(vector)
    return np.asarray(matrix, dtype=float)


def _direction_matrix(rows, indices: Sequence[int], asset_columns, np):
    medians = _direction_medians(rows, indices, np)
    return (
        _direction_matrix_with_medians(
            rows, indices, medians, asset_columns, np
        ),
        medians,
    )


def _oof_probabilities(
    rows,
    y,
    timestamps,
    indices: Sequence[int],
    purge_seconds: float,
    new_model,
    asset_columns,
    np,
) -> Dict[int, float]:
    block = [index for index in indices]
    if len(block) < 4:
        return {}
    result: Dict[int, float] = {}
    splits = (0.40, 0.60, 0.80)
    for position, fraction in enumerate(splits):
        val_start = int(len(block) * fraction)
        val_end = (
            int(len(block) * splits[position + 1])
            if position + 1 < len(splits)
            else len(block)
        )
        val_indices = block[val_start:val_end]
        if not val_indices:
            continue
        val_first_ts = timestamps[val_indices[0]]
        fit_indices = [
            index
            for index in block[:val_start]
            if y[index] != -1 and timestamps[index] + purge_seconds <= val_first_ts
        ]
        if len(fit_indices) < 4:
            continue
        classes = set(int(value) for value in y[fit_indices])
        if len(classes) < 2:
            continue
        model = new_model()
        X_fit, medians = _direction_matrix(
            rows, fit_indices, asset_columns, np
        )
        model.fit(X_fit, y[fit_indices])
        X_val = _direction_matrix_with_medians(
            rows, val_indices, medians, asset_columns, np
        )
        probabilities = model.predict_proba(X_val)[:, 1]
        for index, probability in zip(val_indices, probabilities):
            result[int(index)] = float(probability)
    return result


def _build_meta_rows(
    oof: Mapping[int, float],
    rows: Sequence[Mapping[str, object]],
    deltas,
    *,
    tie_rule: str,
) -> List[_MetaRow]:
    meta: List[_MetaRow] = []
    for index, up_score in sorted(
        oof.items(), key=lambda item: float(rows[item[0]]["timestamp"])
    ):
        row = rows[index]
        delta = float(deltas[index])
        price = float(row["event_price"])
        levels = row["levels"]
        event_id = int(row["event_id"])
        event_direction = int(row["event_direction"])
        trigger_level = str(row["trigger_level"])
        poc_3 = float(levels["poc_3"])
        for reading in READINGS_BY_EVENT.get(event_id, ()):
            side = candidate_direction(reading, event_direction, price, poc_3)
            if side == 0:
                continue
            filter_values = dict(row["filter_features"])
            filter_values.update(
                filter_location_values(
                    event_features=row["features"],
                    levels=levels,
                    price=price,
                    event_id=event_id,
                    event_direction=event_direction,
                    trigger_level=trigger_level,
                    reading=reading,
                    side=side,
                    timestamp=float(row["timestamp"]),
                )
            )
            meta.append(
                _MetaRow(
                    timestamp=float(row["timestamp"]),
                    asset=str(row["asset"]),
                    side=side,
                    up_score=float(up_score),
                    margin=abs(float(up_score) - 0.5),
                    filter_values=filter_values,
                    readiness=str(row["filter_readiness"]),
                    direction_correct=(delta > 0 and side > 0)
                    or (delta < 0 and side < 0),
                    win=_contract_win(delta, side, tie_rule),
                    reading=reading,
                    event_id=event_id,
                    event_direction=event_direction,
                    trigger_level=trigger_level,
                    activity_value=float(
                        row["features"].get(ACTIVITY_FEATURE, float("nan"))
                    ),
                )
            )
    return meta


def _meta_for_test(
    indices: Sequence[int],
    up_scores,
    rows: Sequence[Mapping[str, object]],
    deltas,
    tie_rule: str,
) -> List[_MetaRow]:
    meta: List[_MetaRow] = []
    for index, up_score in zip(indices, up_scores):
        row = rows[index]
        delta = float(deltas[index])
        price = float(row["event_price"])
        levels = row["levels"]
        event_id = int(row["event_id"])
        event_direction = int(row["event_direction"])
        trigger_level = str(row["trigger_level"])
        poc_3 = float(levels["poc_3"])
        for reading in READINGS_BY_EVENT.get(event_id, ()):
            side = candidate_direction(reading, event_direction, price, poc_3)
            if side == 0:
                continue
            filter_values = dict(row["filter_features"])
            filter_values.update(
                filter_location_values(
                    event_features=row["features"],
                    levels=levels,
                    price=price,
                    event_id=event_id,
                    event_direction=event_direction,
                    trigger_level=trigger_level,
                    reading=reading,
                    side=side,
                    timestamp=float(row["timestamp"]),
                )
            )
            meta.append(
                _MetaRow(
                    timestamp=float(row["timestamp"]),
                    asset=str(row["asset"]),
                    side=side,
                    up_score=float(up_score),
                    margin=abs(float(up_score) - 0.5),
                    filter_values=filter_values,
                    readiness=str(row["filter_readiness"]),
                    direction_correct=(delta > 0 and side > 0)
                    or (delta < 0 and side < 0),
                    win=_contract_win(delta, side, tie_rule),
                    reading=reading,
                    event_id=event_id,
                    event_direction=event_direction,
                    trigger_level=trigger_level,
                    activity_value=float(
                        row["features"].get(ACTIVITY_FEATURE, float("nan"))
                    ),
                )
            )
    return meta


def _contract_win(delta: float, side: int, tie_rule: str) -> bool:
    if delta == 0:
        return tie_rule == "win"
    return (side > 0 and delta > 0) or (side < 0 and delta < 0)


def _filter_matrix(
    rows: Sequence[_MetaRow],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    np,
):
    matrix = []
    for row in rows:
        values = []
        for name in FILTER_FEATURES:
            value = row.filter_values.get(name)
            values.append(
                float(value) if value is not None else float(medians[name])
            )
        values.append(
            1.0
            if any(name in row.filter_values for name in TICK_WINDOW_FEATURES)
            else 0.0
        )
        values.append(1.0 if row.readiness == "proxy" else 0.0)
        values.append(float(row.side))
        values.append(float(row.up_score))
        values.append(float(row.margin))
        values.extend(
            1.0 if row.asset == column else 0.0 for column in asset_columns
        )
        matrix.append(values)
    return np.asarray(matrix, dtype=float)


def _feature_columns(asset_columns: Sequence[str]) -> List[str]:
    return (
        list(FILTER_FEATURES)
        + [
            "available_tick_window",
            "available_proxy",
            *MODEL1_FEATURE_COLUMNS,
        ]
        + [f"asset::{name}" for name in asset_columns]
    )


def _fit_filter(rows: Sequence[_MetaRow], new_filter, asset_columns, np):
    medians = {}
    for name in FILTER_FEATURES:
        values = [
            float(row.filter_values[name])
            for row in rows
            if name in row.filter_values
        ]
        medians[name] = float(median(values)) if values else 0.0
    X = _filter_matrix(rows, medians, asset_columns, np)
    y = np.asarray([1 if row.win else 0 for row in rows], dtype=int)
    if len(set(int(value) for value in y)) < 2:
        raise ValueError(
            "Filter training needs winning and losing meta-label examples"
        )
    model = new_filter()
    model.fit(X, y)
    return model, {
        "medians": medians,
        "feature_columns": _feature_columns(asset_columns),
        "asset_columns": list(asset_columns),
        "unknown_asset_policy": "all_zero_one_hot",
    }


def _score_filter(model, preprocessor, rows: Sequence[_MetaRow], np):
    X = _filter_matrix(
        rows,
        preprocessor["medians"],
        preprocessor.get("asset_columns", []),
        np,
    )
    return model.predict_proba(X)[:, 1]


def _score_meta_rows(model, preprocessor, rows: Sequence[_MetaRow], np):
    return [float(value) for value in _score_filter(model, preprocessor, rows, np)]


def _location_adjustment(
    row: _MetaRow,
    continuation_penalty: float,
    rotation_boost: float,
) -> float:
    extension = float(
        row.filter_values.get("loc_breakout_extension_atr", 0.0) or 0.0
    )
    if row.reading == "continuation" and extension > 0.10:
        return -float(continuation_penalty)
    if row.reading == "rotation" and 0.10 < extension <= 0.25:
        return float(rotation_boost)
    return 0.0


def _median_location_policy(
    policies: Sequence[Mapping[str, float]],
) -> Dict[str, float]:
    if not policies:
        return dict(DEFAULT_LOCATION_POLICY)
    return {
        "continuation_penalty": _snap_to_grid(
            [float(item.get("continuation_penalty", 0.0)) for item in policies],
            LOCATION_PENALTIES,
            0.0,
        ),
        "rotation_boost": _snap_to_grid(
            [float(item.get("rotation_boost", 0.0)) for item in policies],
            LOCATION_BOOSTS,
            0.0,
        ),
        "extension_min": 0.10,
        "rotation_max": 0.25,
    }


def _select_thresholds(
    meta: Sequence[_MetaRow],
    *,
    min_coverage: float,
    allow_small: bool,
    new_filter,
    asset_columns,
    np,
    payout_rate: float = 0.86,
) -> Tuple[float, float, Dict[str, float]]:
    fallback = (0.0, 0.5, dict(DEFAULT_LOCATION_POLICY))
    if len(meta) < 4:
        return fallback
    ordered = sorted(meta, key=lambda row: row.timestamp)
    split = max(1, int(len(ordered) * 0.75))
    train_rows = ordered[:split]
    validation_rows = ordered[split:]
    if not validation_rows or len(train_rows) < 2:
        return fallback
    try:
        model, preprocessor = _fit_filter(
            train_rows, new_filter, asset_columns, np
        )
    except ValueError:
        return fallback
    scores = _score_meta_rows(model, preprocessor, validation_rows, np)
    minimum_trades = 3 if allow_small else 10
    best: Optional[Tuple[float, ...]] = None
    for dead_band in DEFAULT_DEAD_BAND_GRID:
        eligible = [
            (row, score)
            for row, score in zip(validation_rows, scores)
            if row.margin >= dead_band
        ]
        if not eligible:
            continue
        for penalty in LOCATION_PENALTIES:
            for boost in LOCATION_BOOSTS:
                adjusted = [
                    (
                        row,
                        float(score)
                        + _location_adjustment(row, penalty, boost),
                    )
                    for row, score in eligible
                ]
                for threshold in DEFAULT_FILTER_GRID:
                    passed = [
                        row for row, score in adjusted if score >= threshold
                    ]
                    if len(passed) < minimum_trades:
                        continue
                    coverage = len(passed) / max(len(validation_rows), 1)
                    if coverage < min_coverage:
                        continue
                    win_rate = mean(1.0 if row.win else 0.0 for row in passed)
                    expected_value = (
                        win_rate * payout_rate - (1.0 - win_rate)
                    )
                    candidate = (
                        expected_value,
                        win_rate,
                        coverage,
                        -dead_band,
                        -threshold,
                        -penalty,
                        -boost,
                    )
                    if best is None or candidate > best:
                        best = candidate
    if best is None:
        return fallback
    _, _, _, dead_band, threshold, penalty, boost = best
    return (
        float(-dead_band),
        float(-threshold),
        {
            "continuation_penalty": float(-penalty),
            "rotation_boost": float(-boost),
            "extension_min": 0.10,
            "rotation_max": 0.25,
        },
    )


def _select_global_threshold(
    rows: Sequence[_MetaRow],
    scores: Sequence[float],
    *,
    dead_band: float,
    min_coverage: float,
    allow_small: bool,
    payout_rate: float,
) -> float:
    if not rows:
        return 0.5
    minimum_trades = 3 if allow_small else 10
    eligible = [
        (row, score)
        for row, score in zip(rows, scores)
        if row.margin >= dead_band
    ]
    if not eligible:
        return 0.5
    best: Optional[Tuple[float, ...]] = None
    for threshold in DEFAULT_FILTER_GRID:
        passed = [row for row, score in eligible if score >= threshold]
        if len(passed) < minimum_trades:
            continue
        coverage = len(passed) / max(len(rows), 1)
        if coverage < min_coverage:
            continue
        win_rate = mean(1.0 if row.win else 0.0 for row in passed)
        expected_value = win_rate * payout_rate - (1.0 - win_rate)
        candidate = (expected_value, win_rate, coverage, -threshold)
        if best is None or candidate > best:
            best = candidate
    if best is None:
        return 0.5
    return float(-best[3])


def _select_regime_profile(
    rows: Sequence[_MetaRow],
    scores: Sequence[float],
    *,
    min_coverage: float,
    allow_small: bool,
    payout_rate: float,
    min_samples: int,
) -> Optional[Dict[str, object]]:
    if len(rows) < max(4, min_samples) or len(rows) != len(scores):
        return None
    minimum_trades = 3 if allow_small else 10
    best: Optional[Tuple[float, ...]] = None
    for dead_band in DEFAULT_DEAD_BAND_GRID:
        eligible = [
            (row, float(score))
            for row, score in zip(rows, scores)
            if row.margin >= dead_band
        ]
        if not eligible:
            continue
        for penalty in LOCATION_PENALTIES:
            for boost in LOCATION_BOOSTS:
                adjusted = [
                    (
                        row,
                        float(score)
                        + _location_adjustment(row, penalty, boost),
                    )
                    for row, score in eligible
                ]
                for threshold in DEFAULT_FILTER_GRID:
                    passed = [
                        row for row, score in adjusted if score >= threshold
                    ]
                    if len(passed) < minimum_trades:
                        continue
                    coverage = len(passed) / max(len(rows), 1)
                    if coverage < min_coverage:
                        continue
                    win_rate = mean(1.0 if row.win else 0.0 for row in passed)
                    expected_value = (
                        win_rate * payout_rate - (1.0 - win_rate)
                    )
                    candidate = (
                        expected_value,
                        win_rate,
                        coverage,
                        -dead_band,
                        -threshold,
                        -penalty,
                        -boost,
                    )
                    if best is None or candidate > best:
                        best = candidate
    if best is None:
        return None
    expected_value, win_rate, coverage, dead_band, threshold, penalty, boost = best
    return {
        "enabled": bool(expected_value > 0.0),
        "dead_band": float(-dead_band),
        "filter_threshold": float(-threshold),
        "location_policy": {
            "continuation_penalty": float(-penalty),
            "rotation_boost": float(-boost),
            "extension_min": 0.10,
            "rotation_max": 0.25,
        },
        "expected_value": float(expected_value),
        "win_rate": float(win_rate),
        "coverage": float(coverage),
        "samples": len(rows),
    }


def _build_regime_profiles(
    evaluation_rows: Sequence[_MetaRow],
    evaluation_scores: Sequence[float],
    *,
    thresholds: Optional[Tuple[float, float]],
    weekend_enabled: bool,
    min_samples: int,
    min_coverage: float,
    allow_small: bool,
    payout_rate: float,
) -> Dict[str, object]:
    base: Dict[str, object] = {
        "schema_version": REGIME_SCHEMA_VERSION,
        "activity_feature": ACTIVITY_FEATURE,
        "enabled": False,
        "weekend_enabled": bool(weekend_enabled),
        "min_samples": int(min_samples),
        "min_coverage": float(min_coverage),
        "payout_rate": float(payout_rate),
        "profiles": {},
    }
    if thresholds is None or not evaluation_rows:
        base["reason"] = "activity threshold unavailable"
        return base
    base["thresholds"] = {
        "low": float(thresholds[0]),
        "high": float(thresholds[1]),
    }
    keys = list(ACTIVITY_BUCKETS)
    if weekend_enabled:
        keys.extend(f"{WEEKEND_PREFIX}{bucket}" for bucket in ACTIVITY_BUCKETS)
    grouped: Dict[str, List[Tuple[_MetaRow, float]]] = {key: [] for key in keys}
    for row, score in zip(evaluation_rows, evaluation_scores):
        key = regime_key(
            row.timestamp,
            row.activity_value,
            thresholds,
            weekend_enabled=weekend_enabled,
            available_keys=keys,
        )
        if key is not None:
            grouped[key].append((row, float(score)))
    profiles: Dict[str, object] = {}
    summary: Dict[str, object] = {}
    for key in keys:
        entries = grouped[key]
        wins = sum(1 for row, _ in entries if row.win)
        summary[key] = {
            "samples": len(entries),
            "win_rate": (wins / len(entries)) if entries else None,
        }
        profile = _select_regime_profile(
            [row for row, _ in entries],
            [score for _, score in entries],
            min_coverage=min_coverage,
            allow_small=allow_small,
            payout_rate=payout_rate,
            min_samples=min_samples,
        )
        if profile is not None:
            profiles[key] = profile
    base["profiles"] = profiles
    base["summary"] = summary
    base["enabled"] = bool(profiles)
    if not profiles:
        base["reason"] = "no regime met the sample and coverage floors"
    return base


def _evaluate(
    rows: Sequence[_MetaRow],
    scores: Sequence[float],
    *,
    dead_band: float,
    threshold: float,
) -> Dict[str, object]:
    candidates = [row for row in rows if row.margin >= dead_band]
    passed = [
        row
        for row, score in zip(rows, scores)
        if row.margin >= dead_band and score >= threshold
    ]
    directional_correct = sum(1 for row in candidates if row.direction_correct)
    directional_accuracy = (
        directional_correct / len(candidates) if candidates else None
    )
    coverage = len(passed) / max(len(candidates), 1) if candidates else 0.0
    win_rate = mean([1.0 if row.win else 0.0 for row in passed]) if passed else None
    base_win_rate = (
        mean([1.0 if row.win else 0.0 for row in candidates])
        if candidates
        else None
    )
    return {
        "test_rows": len(rows),
        "directional_candidates": len(candidates),
        "directional_accuracy": directional_accuracy,
        "filter_passed": len(passed),
        "filter_coverage": coverage,
        "filter_win_rate": win_rate,
        "base_win_rate": base_win_rate,
        "filter_win_lift": (
            None
            if win_rate is None or base_win_rate is None
            else win_rate - base_win_rate
        ),
        "blocked_winners": sum(
            1
            for row, score in zip(rows, scores)
            if row.margin >= dead_band and score < threshold and row.win
        ),
        "blocked_losers": sum(
            1
            for row, score in zip(rows, scores)
            if row.margin >= dead_band and score < threshold and not row.win
        ),
        "dead_band": dead_band,
        "filter_threshold": threshold,
    }


def _aggregate_pooled(
    rows: Sequence[Mapping[str, object]],
    *,
    dead_band: float,
    threshold: float,
    roc_auc_score,
) -> Dict[str, object]:
    overall = _filter_segment(rows, dead_band, threshold, roc_auc_score)
    by_asset = {}
    for asset in sorted({str(row.get("asset", "unknown")) for row in rows}):
        subset = [row for row in rows if str(row.get("asset", "unknown")) == asset]
        by_asset[asset] = _filter_segment(
            subset, dead_band, threshold, roc_auc_score
        )
    overall["by_asset"] = by_asset
    return overall


def _filter_segment(
    rows: Sequence[Mapping[str, object]],
    dead_band: float,
    threshold: float,
    roc_auc_score,
) -> Dict[str, object]:
    candidates = [row for row in rows if float(row["margin"]) >= dead_band]
    passed = [
        row
        for row in candidates
        if float(row["filter_score"]) >= threshold
    ]
    win_rate = (
        mean([1.0 if row["win"] else 0.0 for row in passed]) if passed else None
    )
    base_win_rate = (
        mean([1.0 if row["win"] else 0.0 for row in candidates])
        if candidates
        else None
    )
    auc = None
    if candidates:
        labels = [1 if row["win"] else 0 for row in candidates]
        scores = [float(row["filter_score"]) for row in candidates]
        if len(set(labels)) > 1:
            auc = float(roc_auc_score(labels, scores))
    return {
        "candidates": len(candidates),
        "passed": len(passed),
        "coverage": len(passed) / max(len(candidates), 1) if candidates else 0.0,
        "win_rate": win_rate,
        "base_win_rate": base_win_rate,
        "win_lift": (
            None
            if win_rate is None or base_win_rate is None
            else win_rate - base_win_rate
        ),
        "filter_auc": auc,
        "blocked_winners": sum(
            1
            for row in candidates
            if float(row["filter_score"]) < threshold and row["win"]
        ),
        "blocked_losers": sum(
            1
            for row in candidates
            if float(row["filter_score"]) < threshold and not row["win"]
        ),
    }


def _directional_metrics(
    oof: Mapping[int, float], y, balanced_accuracy_score, roc_auc_score
) -> Dict[str, object]:
    labels = []
    predictions = []
    scores = []
    for index, probability in sorted(oof.items()):
        if int(y[index]) == -1:
            continue
        labels.append(int(y[index]))
        predictions.append(1 if float(probability) >= 0.5 else 0)
        scores.append(float(probability))
    if not labels:
        return {"samples": 0, "accuracy": None, "balanced_accuracy": None, "auc": None}
    accuracy = sum(
        1 for actual, predicted in zip(labels, predictions) if actual == predicted
    ) / len(labels)
    balanced = (
        float(balanced_accuracy_score(labels, predictions))
        if len(set(labels)) > 1
        else None
    )
    auc = (
        float(roc_auc_score(labels, scores)) if len(set(labels)) > 1 else None
    )
    return {
        "samples": len(labels),
        "accuracy": accuracy,
        "balanced_accuracy": balanced,
        "auc": auc,
    }


def _dump(model, path: Path) -> None:
    import joblib

    joblib.dump(model, path)


def _publish_directory(source: Path, destination: Path) -> None:
    """Publish a built package directory with a Windows-safe fallback.

    Antivirus or an open handle can make a directory rename fail transiently.
    Retry the rename, then fall back to a copy if it still fails.
    """
    last_error: Optional[Exception] = None
    for _ in range(6):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            last_error = exc
            time.sleep(0.25)
    try:
        shutil.copytree(source, destination)
    except Exception:
        if last_error is not None:
            raise last_error
        raise
    shutil.rmtree(source, ignore_errors=True)


__all__ = [
    "DEFAULT_DEAD_BAND_GRID",
    "DEFAULT_FILTER_GRID",
    "MIN_META_SAMPLES",
    "PackageTrainingResult",
    "TIE_RULES",
    "train_two_model_package",
]
