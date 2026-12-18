"""Train v5 two-model event packages from v5 candidate datasets.

The v5 package holds two logistic models over the canonical v5 feature registry:

* directional: predicts P(the rule-chosen candidate side wins 60s)
* filter: critic consuming the selected v5 features plus out-of-fold
  directional probability/margin, calibrated and thresholded for admission

Training is chronological with purge gaps; the filter model is fitted only on
out-of-fold directional outputs to avoid stacked-model leakage.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import EVENT_EXPIRY_SECONDS, TRAINED_PACKAGE_SCHEMA_VERSION_V5
from .feature_schema import FEATURE_SCHEMA_VERSION
from .trade_classification import CANDIDATE_POLICY_FULL
from .v5_dataset import read_v5_training_records
from .v5_features import (
    V5_FEATURE_BLOCKS,
    V5_FEATURE_NAMES,
    V5_FEATURE_SCHEMA_VERSION,
    playbook_context_metadata,
)

MODEL1_FEATURE_COLUMNS = ("m1_win_probability", "m1_margin")


@dataclass(frozen=True)
class V5PackageTrainingResult:
    asset: str
    version: str
    artifact_path: Path
    directional_samples: int
    meta_samples: int
    filter_threshold: float
    metrics: Mapping[str, Any]


def _single_value(rows: Sequence[Mapping[str, Any]], field: str) -> float:
    values = {float(row[field]) for row in rows}
    if len(values) != 1:
        raise ValueError(f"An asset's records must use one consistent {field}")
    return next(iter(values))


def _feature_medians(
    rows: Sequence[Mapping[str, Any]], feature_names: Sequence[str]
) -> Dict[str, float]:
    medians: Dict[str, float] = {}
    for name in feature_names:
        values = []
        for row in rows:
            value = (row.get("v5_features") or {}).get(name)
            if value is not None and not isinstance(value, bool):
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(number):
                    values.append(number)
        medians[name] = float(median(values)) if values else 0.0
    return medians


def _matrix(
    rows: Sequence[Mapping[str, Any]],
    feature_names: Sequence[str],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    *,
    directional: Optional[Sequence[float]] = None,
):
    import numpy as np

    matrix = []
    for index, row in enumerate(rows):
        features = row.get("v5_features") or {}
        values = []
        for name in feature_names:
            value = features.get(name)
            if value is None or isinstance(value, bool):
                number = float(medians.get(name, 0.0))
            else:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    number = float(medians.get(name, 0.0))
                if not math.isfinite(number):
                    number = float(medians.get(name, 0.0))
            values.append(number)
        if directional is not None:
            probability = float(directional[index])
            values.append(probability)
            values.append(abs(probability - 0.5))
        asset = str(row.get("asset") or "")
        values.extend(1.0 if asset == column else 0.0 for column in asset_columns)
        matrix.append(values)
    return np.asarray(matrix, dtype=float)


def _direction_columns(
    feature_names: Sequence[str], asset_columns: Sequence[str]
) -> List[str]:
    return list(feature_names) + [f"asset::{name}" for name in asset_columns]


def _filter_columns(
    feature_names: Sequence[str], asset_columns: Sequence[str]
) -> List[str]:
    return (
        list(feature_names)
        + list(MODEL1_FEATURE_COLUMNS)
        + [f"asset::{name}" for name in asset_columns]
    )


def _new_logistic(random_state: int):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    return make_pipeline(
        StandardScaler(),
        LogisticRegression(
            C=0.5,
            max_iter=2000,
            class_weight="balanced",
            random_state=random_state,
            solver="lbfgs",
        ),
    )


def _fold_bounds(count: int, starts: Sequence[float]) -> List[Tuple[int, int]]:
    bounds: List[Tuple[int, int]] = []
    for index, fraction in enumerate(starts):
        start = int(count * fraction)
        end = int(count * starts[index + 1]) if index + 1 < len(starts) else count
        if end > start:
            bounds.append((start, end))
    return bounds


def _time_oof_directional(
    rows: Sequence[Mapping[str, Any]],
    y: Sequence[int],
    timestamps: Sequence[float],
    feature_names: Sequence[str],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    *,
    purge_seconds: float,
    random_state: int,
) -> Dict[int, float]:
    block = list(range(len(rows)))
    if len(block) < 4:
        return {}
    result: Dict[int, float] = {}
    # Expanding-window chronological OOF: fold 1 validates 50-80% using rows
    # before 50% (minus purge), fold 2 validates 80-100% using rows before 80%.
    # The first 50% is never in OOF because it has no earlier training data;
    # directional metrics and filter training therefore use only the last 50%
    # of usable rows (``filter_rows`` ≈ ``usable_rows / 2`` in metadata). Treat
    # those metrics as last-half time-OOF evidence, not full-dataset OOS.
    splits = (0.50, 0.80)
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
        val_first_ts = float(timestamps[val_indices[0]])
        fit_indices = [
            index
            for index in block[:val_start]
            if float(timestamps[index]) + purge_seconds <= val_first_ts
        ]
        if len(fit_indices) < 2 or len({int(y[i]) for i in fit_indices}) < 2:
            continue
        model = _new_logistic(random_state)
        fit_rows = [rows[i] for i in fit_indices]
        fit_medians = _feature_medians(fit_rows, feature_names)
        X_fit = _matrix(fit_rows, feature_names, fit_medians, asset_columns)
        model.fit(X_fit, [int(y[i]) for i in fit_indices])
        val_rows = [rows[i] for i in val_indices]
        X_val = _matrix(val_rows, feature_names, fit_medians, asset_columns)
        probabilities = model.predict_proba(X_val)[:, 1]
        for index, probability in zip(val_indices, probabilities):
            result[int(index)] = float(probability)
    return result


def _fit_filter(
    rows: Sequence[Mapping[str, Any]],
    y: Sequence[int],
    directional: Sequence[float],
    feature_names: Sequence[str],
    asset_columns: Sequence[str],
    *,
    random_state: int,
):
    medians = _feature_medians(rows, feature_names)
    X = _matrix(
        rows,
        feature_names,
        medians,
        asset_columns,
        directional=directional,
    )
    if len(set(int(v) for v in y)) < 2:
        raise ValueError("Filter training needs winning and losing examples")
    model = _new_logistic(random_state)
    model.fit(X, [int(v) for v in y])
    return model, medians


def _score_filter(
    rows: Sequence[Mapping[str, Any]],
    directional: Sequence[float],
    feature_names: Sequence[str],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    model,
) -> List[float]:
    X = _matrix(
        rows,
        feature_names,
        medians,
        asset_columns,
        directional=directional,
    )
    return [float(value) for value in model.predict_proba(X)[:, 1]]


def _time_oof_filter(
    rows: Sequence[Mapping[str, Any]],
    y: Sequence[int],
    directional: Sequence[float],
    feature_names: Sequence[str],
    asset_columns: Sequence[str],
    *,
    random_state: int,
) -> Tuple[List[float], List[int]]:
    if len(rows) < 12:
        return [], []
    scores: List[float] = []
    labels: List[int] = []
    bounds = (0.35, 0.55, 0.75, 1.0)
    for start_fraction, end_fraction in zip(bounds[:-1], bounds[1:]):
        fit_end = int(len(rows) * start_fraction)
        val_start = fit_end
        val_end = int(len(rows) * end_fraction)
        if fit_end < 4 or val_end <= val_start:
            continue
        fit_rows = list(rows[:fit_end])
        fit_y = list(y[:fit_end])
        if len(set(int(v) for v in fit_y)) < 2:
            continue
        fit_dir = list(directional[:fit_end])
        model, medians = _fit_filter(
            fit_rows,
            fit_y,
            fit_dir,
            feature_names,
            asset_columns,
            random_state=random_state,
        )
        val_rows = list(rows[val_start:val_end])
        val_dir = list(directional[val_start:val_end])
        val_scores = _score_filter(
            val_rows,
            val_dir,
            feature_names,
            medians,
            asset_columns,
            model,
        )
        scores.extend(val_scores)
        labels.extend(int(v) for v in y[val_start:val_end])
    return scores, labels


def _fit_calibration(raw_scores: Sequence[float], y: Sequence[int]) -> Dict[str, Any]:
    if len(raw_scores) >= 8 and len(set(int(v) for v in y)) >= 2:
        try:
            from sklearn.isotonic import IsotonicRegression

            values = sorted((float(s), int(label)) for s, label in zip(raw_scores, y))
            x_unique = sorted({value[0] for value in values})
            if len(x_unique) >= 2:
                xs = [value[0] for value in values]
                ys = [value[1] for value in values]
                model = IsotonicRegression(out_of_bounds="clip")
                model.fit(xs, ys)
                thresholds = [float(v) for v in model.X_thresholds_]
                calibrated = [float(v) for v in model.y_thresholds_]
                if len(thresholds) >= 2 and all(
                    thresholds[i] <= thresholds[i + 1]
                    for i in range(len(thresholds) - 1)
                ):
                    return {
                        "method": "isotonic",
                        "x": thresholds,
                        "y": calibrated,
                    }
        except Exception:
            pass
    return {"method": "identity", "x": [0.0, 1.0], "y": [0.0, 1.0]}


def _calibrated(scores: Sequence[float], calibration: Mapping[str, Any]) -> List[float]:
    import numpy as np

    x = np.asarray(calibration.get("x") or [0.0, 1.0], dtype=float)
    y = np.asarray(calibration.get("y") or [0.0, 1.0], dtype=float)
    if len(x) == 0 or len(x) != len(y):
        return [max(0.0, min(1.0, float(v))) for v in scores]
    values = np.interp(np.asarray([float(v) for v in scores], dtype=float), x, y)
    return [max(0.0, min(1.0, float(v))) for v in values]


def _select_threshold(
    y: Sequence[int],
    calibrated_scores: Sequence[float],
    *,
    payout_rate: float,
    min_coverage: float,
    allow_small: bool,
) -> Tuple[float, Dict[str, Any]]:
    import numpy as np

    minimum_trades = 2 if allow_small else 10
    wins = np.asarray([1 if int(v) else 0 for v in y], dtype=float)
    values = np.asarray([float(v) for v in calibrated_scores], dtype=float)
    base_rate = float(wins.mean()) if len(wins) else 0.0
    threshold: Optional[float] = None
    best_key = None
    for candidate in [round(0.30 + 0.005 * i, 4) for i in range(101)]:
        passed = values >= candidate
        count = int(passed.sum())
        if count < minimum_trades:
            continue
        coverage = count / max(len(values), 1)
        if coverage < min_coverage:
            continue
        win_rate = float(wins[passed].mean()) if count else 0.0
        expected_value = win_rate * payout_rate - (1.0 - win_rate)
        key = (expected_value, win_rate, coverage)
        if best_key is None or key > best_key:
            best_key = key
            threshold = float(candidate)
    if threshold is None:
        target_count = min(
            len(values), max(minimum_trades, int(math.ceil(min_coverage * len(values))))
        )
        if target_count > 0 and len(values):
            ordered = sorted((float(v) for v in values), reverse=True)
            threshold = ordered[target_count - 1]
        else:
            threshold = 0.5
    passed = values >= threshold
    count = int(passed.sum())
    win_rate = float(wins[passed].mean()) if count else None
    auc = None
    if len(set(int(v) for v in y)) > 1 and len(values) > 1:
        try:
            from sklearn.metrics import roc_auc_score

            auc = float(roc_auc_score([int(v) for v in y], values))
        except ValueError:
            auc = None
    metrics = {
        "candidates": len(y),
        "passed": count,
        "coverage": (count / len(y)) if y else 0.0,
        "win_rate": win_rate,
        "base_win_rate": base_rate,
        "win_lift": (None if win_rate is None else win_rate - base_rate),
        "expected_value": (
            None
            if win_rate is None
            else round(win_rate * payout_rate - (1.0 - win_rate), 6)
        ),
        "payout_rate": payout_rate,
        "filter_auc": auc,
    }
    return float(threshold), metrics


def _directional_metrics(
    y: Sequence[int], probabilities: Sequence[float], indices: Sequence[int]
) -> Dict[str, Any]:
    if not indices:
        return {"samples": 0}
    labels = [int(y[index]) for index in indices]
    scores = [float(probabilities[index]) for index in indices]
    result: Dict[str, Any] = {
        "samples": len(indices),
        "accuracy": sum(
            1 for score, label in zip(scores, labels) if (score >= 0.5) == (label == 1)
        )
        / len(indices),
    }
    if len(set(labels)) > 1:
        try:
            from sklearn.metrics import balanced_accuracy_score, roc_auc_score

            result["auc"] = float(roc_auc_score(labels, scores))
            result["balanced_accuracy"] = float(
                balanced_accuracy_score(labels, [1 if s >= 0.5 else 0 for s in scores])
            )
        except ValueError:
            result["auc"] = None
            result["balanced_accuracy"] = None
    else:
        result["auc"] = None
        result["balanced_accuracy"] = None
    return result


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def train_v5_package(
    dataset_paths: Sequence[Path],
    output_root: Path,
    assets: Sequence[str],
    version: str,
    *,
    feature_names: Optional[Sequence[str]] = None,
    payout_rate: float = 0.86,
    min_samples: int = 10,
    allow_small_dataset: bool = False,
    min_filter_coverage: float = 0.05,
    purge_seconds: Optional[float] = None,
    random_state: int = 42,
    repo_root: Optional[Path | str] = None,
) -> V5PackageTrainingResult:
    if not assets:
        raise ValueError("At least one asset is required")
    if len(set(assets)) != len(assets):
        raise ValueError("Asset list must not contain duplicates")
    for asset in assets:
        if not asset or Path(asset).name != asset or asset in (".", ".."):
            raise ValueError("Asset must be a non-empty path-safe name")
    if not version or Path(version).name != version or version in (".", ".."):
        raise ValueError("Version must be a non-empty path-safe name")
    selected = list(feature_names) if feature_names is not None else list(V5_FEATURE_NAMES)
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("feature_names must be a non-empty unique list")
    unknown = [name for name in selected if name not in set(V5_FEATURE_NAMES)]
    if unknown:
        raise ValueError(f"Unknown v5 feature names: {unknown[:5]}")

    allowed_assets = set(assets)
    records: List[Dict[str, Any]] = []
    for path in dataset_paths:
        records.extend(
            row
            for row in read_v5_training_records(Path(path))
            if str(row["asset"]) in allowed_assets
        )
    usable = [
        row for row in records if str(row.get("outcome") or "") in ("win", "loss")
    ]
    usable.sort(key=lambda row: (float(row["timestamp"]), str(row.get("asset"))))
    minimum = 4 if allow_small_dataset else max(10, min_samples)
    if len(usable) < minimum:
        raise ValueError(
            f"Insufficient v5 training rows for {assets}: {len(usable)} < {minimum}"
        )
    y = [1 if row.get("outcome") == "win" else 0 for row in usable]
    if len(set(y)) < 2:
        raise ValueError("V5 training needs both winning and losing examples")
    timestamps = [float(row["timestamp"]) for row in usable]
    asset_columns = sorted({str(row["asset"]) for row in usable})
    sessions = sorted(
        {
            str((row.get("provenance") or {}).get("source_session", "unknown"))
            for row in records
        }
    )
    if purge_seconds is None:
        max_delay = max(
            float(row.get("max_tick_delay_seconds", 0.0) or 0.0) for row in usable
        )
        purge_seconds = max(300.0, float(EVENT_EXPIRY_SECONDS) + max_delay)
    else:
        purge_seconds = float(purge_seconds)

    import numpy as np

    full_medians = _feature_medians(usable, selected)
    X_full = _matrix(usable, selected, full_medians, asset_columns)
    full_direction = _new_logistic(random_state)
    full_direction.fit(X_full, y)

    oof = _time_oof_directional(
        usable,
        y,
        timestamps,
        selected,
        full_medians,
        asset_columns,
        purge_seconds=purge_seconds,
        random_state=random_state,
    )
    oof_fallback = False
    if not oof:
        oof_fallback = True
        full_probabilities = full_direction.predict_proba(X_full)[:, 1]
        oof = {index: float(value) for index, value in enumerate(full_probabilities)}
    directional_metrics = _directional_metrics(
        y, [float(oof.get(i, 0.5)) for i in range(len(usable))], sorted(oof)
    )
    directional_metrics["oof_fallback"] = oof_fallback
    by_asset = {}
    for asset in asset_columns:
        indices = sorted(
            index
            for index in oof
            if str(usable[index]["asset"]) == asset
        )
        by_asset[asset] = _directional_metrics(
            y, [float(oof.get(i, 0.5)) for i in range(len(usable))], indices
        )
    directional_metrics["by_asset"] = by_asset

    filter_indices = sorted(oof)
    filter_rows = [usable[index] for index in filter_indices]
    filter_y = [int(y[index]) for index in filter_indices]
    filter_directional = [float(oof[index]) for index in filter_indices]
    if len(set(filter_y)) < 2:
        raise ValueError("Filter training needs winning and losing out-of-fold rows")
    filter_model, filter_medians = _fit_filter(
        filter_rows,
        filter_y,
        filter_directional,
        selected,
        asset_columns,
        random_state=random_state,
    )
    oof_filter_rows, oof_filter_labels = _time_oof_filter(
        filter_rows,
        filter_y,
        filter_directional,
        selected,
        asset_columns,
        random_state=random_state,
    )
    if len(oof_filter_rows) >= 8 and len(set(oof_filter_labels)) >= 2:
        calibration = _fit_calibration(oof_filter_rows, oof_filter_labels)
        calibration_scores = _calibrated(oof_filter_rows, calibration)
        threshold_source_labels = oof_filter_labels
    else:
        calibration = {"method": "identity", "x": [0.0, 1.0], "y": [0.0, 1.0]}
        calibration_scores = _score_filter(
            filter_rows,
            filter_directional,
            selected,
            filter_medians,
            asset_columns,
            filter_model,
        )
        threshold_source_labels = filter_y
    threshold, filter_metrics = _select_threshold(
        threshold_source_labels,
        calibration_scores,
        payout_rate=float(payout_rate),
        min_coverage=float(min_filter_coverage),
        allow_small=bool(allow_small_dataset),
    )
    filter_metrics = dict(filter_metrics)
    filter_metrics["calibration_method"] = calibration.get("method")
    filter_metrics["threshold_rows"] = len(threshold_source_labels)

    pip_sizes = {
        asset: _single_value(
            [row for row in usable if str(row["asset"]) == asset], "pip_size"
        )
        for asset in asset_columns
    }
    artifact_paths: List[Path] = []
    for asset in asset_columns:
        path = Path(output_root) / asset / version
        if path.exists():
            raise FileExistsError(f"V5 model package already exists: {path}")
        artifact_paths.append(path)

    metadata: Dict[str, Any] = {
        "artifact_schema_version": TRAINED_PACKAGE_SCHEMA_VERSION_V5,
        "model_generation": "v5",
        "model_id": f"v5:{artifact_paths[0].parent.name}:{version}",
        "package_kind": "asset_specific" if len(asset_columns) == 1 else "pooled",
        "version": version,
        "assets": list(asset_columns),
        "asset_columns": list(asset_columns),
        "unknown_asset_policy": "all_zero_one_hot",
        "candidate_policy": CANDIDATE_POLICY_FULL,
        "event2_continuation": True,
        "event_feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_schema_version": V5_FEATURE_SCHEMA_VERSION,
        "feature_blocks": list(V5_FEATURE_BLOCKS),
        "feature_names": selected,
        "missing_policy": "median",
        "directional_missing_policy": "median",
        "filter_missing_policy": "median",
        "target": "win_60s",
        "fixed_expiry_seconds": EVENT_EXPIRY_SECONDS,
        "payout_rate": float(payout_rate),
        "label_rule": {
            "directional": "win_of_candidate_direction_over_60s; exact_ties_excluded_from_fit",
            "filter": "candidate_direction_wins_the_60s_contract",
            "tie_rule": "draw_excluded",
            "entry_delay_seconds": 0.0,
            "settlement_source": "forward_tick_at_60s",
            "max_tick_delay_seconds": max(
                float(row.get("max_tick_delay_seconds", 0.0) or 0.0)
                for row in usable
            ),
        },
        "directional": {
            "estimator": "LogisticRegression",
            "direction_rule": "candidate_direction(reading,event_direction,price,poc_3)",
            "feature_names": selected,
            "preprocessor": {
                "medians": full_medians,
                "feature_columns": _direction_columns(selected, asset_columns),
                "missing_policy": "median",
                "asset_columns": list(asset_columns),
                "unknown_asset_policy": "all_zero_one_hot",
            },
            "metrics": directional_metrics,
        },
        "filter": {
            "estimator": "LogisticRegression",
            "feature_names": selected,
            "threshold": float(threshold),
            "threshold_selection": "calibrated_ev_with_coverage_floor",
            "payout_rate": float(payout_rate),
            "min_filter_coverage": float(min_filter_coverage),
            "calibration": calibration,
            "preprocessor": {
                "medians": filter_medians,
                "feature_columns": _filter_columns(selected, asset_columns),
                "missing_policy": "median",
                "asset_columns": list(asset_columns),
                "unknown_asset_policy": "all_zero_one_hot",
            },
            "metrics": filter_metrics,
        },
        "validation": {
            "purge_seconds": purge_seconds,
            "purge_mode": "time_ordered_oof",
            "oof_fallback": oof_fallback,
            "fold_policy": "chronological_fractions",
        },
        "training_samples": {
            "dataset_rows": len(records),
            "usable_rows": len(usable),
            "draws_excluded": len(records) - len(usable),
            "directional_fit": len(usable),
            "filter_rows": len(filter_rows),
        },
        "sessions": sessions,
        "session_count": len(sessions),
        "evidence_ready": False,
        "sample_limited": bool(
            allow_small_dataset or len(usable) < max(min_samples, 10)
        ),
        "playbook_context": playbook_context_metadata(repo_root=repo_root),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    base_parent = Path(output_root)
    base_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{version}.", dir=str(base_parent)) as temp_dir:
        for asset, artifact_path in zip(asset_columns, artifact_paths):
            package_temp = Path(temp_dir) / f"package-{asset}"
            package_temp.mkdir(parents=True)
            import joblib

            joblib.dump(
                full_direction,
                package_temp / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib",
            )
            joblib.dump(filter_model, package_temp / "filter.joblib")
            asset_metadata = json.loads(json.dumps(metadata))
            asset_metadata["asset"] = asset
            asset_metadata["pip_size"] = pip_sizes[asset]
            asset_metadata["model_id"] = f"v5:{asset}:{version}"
            asset_metadata["directional"]["artifact"] = (
                f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
            )
            asset_metadata["directional"]["artifact_sha256"] = _sha256(
                package_temp / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib"
            )
            asset_metadata["filter"]["artifact"] = "filter.joblib"
            asset_metadata["filter"]["artifact_sha256"] = _sha256(
                package_temp / "filter.joblib"
            )
            with (package_temp / "metadata.json").open("w", encoding="utf-8") as output:
                json.dump(asset_metadata, output, indent=2, sort_keys=True, allow_nan=False)
                output.write("\n")
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            _publish_directory(package_temp, artifact_path)

    return V5PackageTrainingResult(
        asset=",".join(asset_columns),
        version=version,
        artifact_path=artifact_paths[0],
        directional_samples=len(usable),
        meta_samples=len(filter_rows),
        filter_threshold=float(threshold),
        metrics={
            "directional": directional_metrics,
            "filter": filter_metrics,
        },
    )


def _publish_directory(source: Path, destination: Path) -> None:
    try:
        os.replace(source, destination)
    except OSError:
        shutil.copytree(source, destination)


__all__ = [
    "V5PackageTrainingResult",
    "train_v5_package",
]
