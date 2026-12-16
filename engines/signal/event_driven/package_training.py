"""Logistic-regression training for the event two-model package.

Both models are logistic regressions over the shared causal 5-tick path
features plus zone/candidate identity:

* directional predicts P(the rule-chosen candidate side wins the 60s contract)
* filter predicts the same win target from the path/identity plus the
  directional model's probability and margin

The old broad filter feature block is gone.  Training is time-ordered; the
package records medians, feature ordering and model metadata so serving uses
the same feature vector.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import (
    EVENT_EXPIRY_SECONDS,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .dataset import read_training_records
from .feature_schema import FEATURE_NAMES, FEATURE_SCHEMA_VERSION
from .filter_features import (
    CORE_FILTER_FEATURES,
    FILTER_FEATURES,
    FILTER_FEATURE_SCHEMA_VERSION,
    PROXY_FILTER_FEATURES,
)
from .path_features import (
    MODEL_FEATURE_NAMES,
    PATH_MODEL_FEATURE_SCHEMA_VERSION,
    build_model_features,
)
from .trade_classification import (
    CANDIDATE_POLICIES,
    CANDIDATE_POLICY_FULL,
    candidate_direction,
    candidate_readings,
)

TIE_RULES: Tuple[str, ...] = ("loss", "push", "win")
MIN_META_SAMPLES = 10
MODEL1_FEATURE_COLUMNS = ("m1_win_probability", "m1_margin")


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
class _Candidate:
    event_index: int
    reading: str
    side: int
    timestamp: float
    asset: str
    win: bool
    is_tie: bool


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
    outer_test_starts: Sequence[float] = (0.60, 0.80),
    random_state: int = 42,
    payout_rate: float = 0.86,
    purge_seconds: Optional[float] = None,
    candidate_policy: str = CANDIDATE_POLICY_FULL,
) -> PackageTrainingResult:
    """Train one directional + filter logistic-regression package."""

    if not assets:
        raise ValueError("At least one asset is required")
    if len(set(assets)) != len(assets):
        raise ValueError("Asset list must not contain duplicates")
    if candidate_policy not in CANDIDATE_POLICIES:
        raise ValueError(f"Unknown candidate policy: {candidate_policy!r}")
    for asset in assets:
        if not asset or Path(asset).name != asset or asset in (".", ".."):
            raise ValueError("Asset must be a non-empty path-safe name")
    if not version or Path(version).name != version or version in (".", ".."):
        raise ValueError("Version must be a non-empty path-safe name")
    if tie_rule not in TIE_RULES:
        raise ValueError(f"tie_rule must be one of {TIE_RULES}")
    if not 0.0 < min_filter_coverage <= 1.0:
        raise ValueError("min_filter_coverage must be in (0, 1]")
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
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import balanced_accuracy_score, roc_auc_score
        from sklearn.pipeline import make_pipeline
        from sklearn.preprocessing import StandardScaler
    except ImportError as exc:
        raise RuntimeError(
            "Package training requires scikit-learn, numpy and joblib"
        ) from exc

    import numpy as np

    deltas = np.asarray(
        [
            float(row["delta_pips_by_expiry"][str(EVENT_EXPIRY_SECONDS)])
            for row in usable
        ],
        dtype=float,
    )
    candidates = _build_candidates(
        usable, deltas, tie_rule, candidate_policy=candidate_policy
    )
    if len(candidates) < minimum:
        raise ValueError(
            f"Insufficient candidates for {assets}: {len(candidates)} < {minimum}"
        )
    feature_cache = _build_feature_cache(usable, candidates)
    timestamps = np.asarray([c.timestamp for c in candidates], dtype=float)
    y_win = np.asarray(
        [1 if (c.win and not c.is_tie) else 0 for c in candidates], dtype=int
    )
    non_tie = [index for index, c in enumerate(candidates) if not c.is_tie]
    if len(non_tie) < minimum or len(set(int(y_win[i]) for i in non_tie)) < 2:
        raise ValueError("Directional training needs both outcomes on non-tie rows")
    purge_seconds = (
        max(
            300.0,
            float(EVENT_EXPIRY_SECONDS)
            + max(
                float(row.get("max_tick_delay_seconds", 0.0) or 0.0)
                for row in usable
            ),
        )
        if purge_seconds is None
        else float(purge_seconds)
    )

    def new_directional():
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

    def new_filter():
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

    folds = _fold_bounds(len(candidates), starts)
    fold_metrics: List[Dict[str, object]] = []
    evaluation_rows: List[_MetaRow] = []
    evaluation_raw_scores: List[float] = []

    for test_start, test_end in folds:
        test_first_ts = float(timestamps[test_start])
        train_indices = [
            index
            for index in non_tie
            if index < test_start
            and float(timestamps[index]) + purge_seconds <= test_first_ts
        ]
        if len(train_indices) < minimum or len(
            set(int(y_win[i]) for i in train_indices)
        ) < 2:
            continue
        train_oof = _oof_probabilities(
            usable,
            candidates,
            y_win,
            timestamps,
            train_indices,
            purge_seconds,
            new_directional,
            asset_columns,
            np,
            feature_cache=feature_cache,
        )
        meta_train = _build_meta_rows(
            train_oof, candidates, usable, feature_cache=feature_cache
        )
        if len(meta_train) < MIN_META_SAMPLES // 2:
            continue
        direction_model = new_directional()
        train_matrix, train_medians = _direction_matrix(
            usable,
            candidates,
            train_indices,
            asset_columns,
            np,
            feature_cache=feature_cache,
        )
        direction_model.fit(train_matrix, y_win[train_indices])
        test_indices = [
            index
            for index in range(test_start, test_end)
            if not candidates[index].is_tie
        ]
        if not test_indices:
            continue
        test_matrix = _direction_matrix_with_medians(
            usable,
            candidates,
            test_indices,
            train_medians,
            asset_columns,
            np,
            feature_cache=feature_cache,
        )
        test_prob = direction_model.predict_proba(test_matrix)[:, 1]
        test_meta = _build_meta_rows(
            dict(zip(test_indices, (float(v) for v in test_prob))),
            candidates,
            usable,
            feature_cache=feature_cache,
        )
        filter_model, preprocessor = _fit_filter(
            meta_train, new_filter, asset_columns, np
        )
        raw_scores = _score_meta_rows(filter_model, preprocessor, test_meta, np)
        evaluation_rows.extend(test_meta)
        evaluation_raw_scores.extend(float(value) for value in raw_scores)
        fold_metrics.append(
            {
                "test_rows": len(test_meta),
                "wins": sum(1 for row in test_meta if row.win),
                "raw_score_mean": float(np.mean(raw_scores)) if raw_scores else None,
            }
        )

    # Final directional model on every non-tie candidate.
    final_medians = _direction_medians(
        usable, candidates, non_tie, np, feature_cache=feature_cache
    )
    final_direction = new_directional()
    final_direction.fit(
        _direction_matrix_with_medians(
            usable,
            candidates,
            non_tie,
            final_medians,
            asset_columns,
            np,
            feature_cache=feature_cache,
        ),
        y_win[non_tie],
    )
    full_oof = _oof_probabilities(
        usable,
        candidates,
        y_win,
        timestamps,
        non_tie,
        purge_seconds,
        new_directional,
        asset_columns,
        np,
        feature_cache=feature_cache,
    )
    final_meta = _build_meta_rows(
        full_oof, candidates, usable, feature_cache=feature_cache
    )
    if len(final_meta) < MIN_META_SAMPLES // 2:
        raise ValueError(
            f"Insufficient meta-labelled rows for {assets}: {len(final_meta)}"
        )
    final_filter, preprocessor = _fit_filter(
        final_meta, new_filter, asset_columns, np
    )
    oof_meta, oof_raw_scores = _oof_filter_scores(
        final_meta, new_filter, asset_columns, np
    )
    if oof_meta and oof_raw_scores and len(oof_meta) >= MIN_META_SAMPLES // 2:
        calibration = {"x": [0.0, 1.0], "y": [0.0, 1.0]}
        calibrated_for_threshold = [float(v) for v in oof_raw_scores]
        threshold_rows = oof_meta
    else:
        calibration = {"x": [0.0, 1.0], "y": [0.0, 1.0]}
        filter_scores = _score_meta_rows(
            final_filter, preprocessor, final_meta, np
        )
        calibrated_for_threshold = [float(v) for v in filter_scores]
        threshold_rows = final_meta
    filter_threshold, pooled = _select_threshold(
        threshold_rows,
        calibrated_for_threshold,
        payout_rate=float(payout_rate),
        min_coverage=float(min_filter_coverage),
        allow_small=allow_small_dataset,
        roc_auc_score=roc_auc_score,
        np=np,
    )

    directional_metrics = _directional_metrics(
        full_oof, y_win, balanced_accuracy_score, roc_auc_score
    )
    directional_metrics["by_asset"] = {
        asset: _directional_metrics(
            {
                index: probability
                for index, probability in full_oof.items()
                if str(candidates[index].asset) == asset
            },
            y_win,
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
        "candidate_policy": candidate_policy,
        "event2_continuation": True,
        "package_kind": "asset_specific" if len(asset_columns) == 1 else "pooled",
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "event_feature_names": list(FEATURE_NAMES),
        "directional_feature_schema_version": PATH_MODEL_FEATURE_SCHEMA_VERSION,
        "directional_feature_names": list(MODEL_FEATURE_NAMES),
        "directional_derived_features": [],
        "filter_feature_schema_version": FILTER_FEATURE_SCHEMA_VERSION,
        "filter_feature_names": list(FILTER_FEATURES),
        "filter_core_features": list(CORE_FILTER_FEATURES),
        "filter_proxy_features": list(PROXY_FILTER_FEATURES),
        "directional_missing_policy": "median",
        "assets": list(asset_columns),
        "asset_columns": list(asset_columns),
        "unknown_asset_policy": "all_zero_one_hot",
        "version": version,
        "pip_sizes": pip_sizes,
        "fixed_expiry_seconds": EVENT_EXPIRY_SECONDS,
        "target": "rule_direction_win_probability",
        "label_rule": {
            "directional": "win_of_candidate_direction_over_60s; exact_ties_excluded_from_fit",
            "filter": "candidate_direction_wins_the_60s_contract",
            "tie_rule": tie_rule,
            "entry_delay_seconds": entry_delay_seconds,
            "settlement_source": "replay_proxy_entry_price_plus_measured_delay",
            "max_tick_delay_seconds": _single_value(
                usable, "max_tick_delay_seconds"
            ),
        },
        "directional": {
            "estimator": "LogisticRegression",
            "direction_rule": "candidate_direction(reading,event_direction,price,poc_3)",
            "derived_features": [],
            "preprocessor": {
                "medians": final_medians,
                "feature_columns": _direction_columns(asset_columns),
                "missing_policy": "median",
                "asset_columns": list(asset_columns),
                "unknown_asset_policy": "all_zero_one_hot",
            },
            "metrics": directional_metrics,
        },
        "filter": {
            "estimator": "LogisticRegression",
            "threshold": float(filter_threshold),
            "threshold_selection": "calibrated_ev_with_coverage_floor",
            "payout_rate": float(payout_rate),
            "min_filter_coverage": float(min_filter_coverage),
            "calibration": calibration,
            "preprocessor": preprocessor,
            "metrics": pooled,
        },
        "validation": {
            "purge_seconds": purge_seconds,
            "outer_test_starts": list(starts),
            "folds": fold_metrics,
            "pooled": pooled,
        },
        "training_samples": {
            "dataset_rows": total_rows,
            "usable_rows": len(usable),
            "candidates": len(candidates),
            "directional_fit": len(non_tie),
            "meta_labelled": len(final_meta),
            "excluded_exact_ties": int(sum(1 for c in candidates if c.is_tie)),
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
        directional_samples=len(non_tie),
        meta_samples=len(final_meta),
        dead_band=0.0,
        filter_threshold=float(filter_threshold),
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


def _build_candidates(
    rows: Sequence[Mapping[str, object]],
    deltas,
    tie_rule: str,
    candidate_policy: str = CANDIDATE_POLICY_FULL,
) -> List[_Candidate]:
    if candidate_policy not in CANDIDATE_POLICIES:
        raise ValueError(f"Unknown candidate policy: {candidate_policy!r}")
    candidates: List[_Candidate] = []
    for index, row in enumerate(rows):
        delta = float(deltas[index])
        price = float(row["event_price"])
        levels = row["levels"]
        event_id = int(row["event_id"])
        event_direction = int(row["event_direction"])
        trigger_level = str(row["trigger_level"])
        poc_3 = float(levels["poc_3"])
        for reading in candidate_readings(event_id, candidate_policy):
            side = candidate_direction(reading, event_direction, price, poc_3)
            if side == 0:
                continue
            win = _contract_win(delta, side, tie_rule)
            candidates.append(
                _Candidate(
                    event_index=index,
                    reading=reading,
                    side=int(side),
                    timestamp=float(row["timestamp"]),
                    asset=str(row["asset"]),
                    win=bool(win),
                    is_tie=(delta == 0.0),
                )
            )
    candidates.sort(key=lambda item: (item.timestamp, item.event_index, item.reading))
    return candidates


def _contract_win(delta: float, side: int, tie_rule: str) -> bool:
    if delta == 0:
        return tie_rule == "win"
    return (side > 0 and delta > 0) or (side < 0 and delta < 0)


def _candidate_features(
    row: Mapping[str, object], candidate: _Candidate
) -> Dict[str, float]:
    path_context = row.get("path_context") or {}
    levels = row.get("levels") or {}
    atr7 = float(
        path_context.get("atr7", levels.get("atr_7", 0.0)) or 0.0
    )
    range3 = float(
        path_context.get(
            "range3",
            float(levels.get("high_3", 0.0) or 0.0)
            - float(levels.get("low_3", 0.0) or 0.0),
        )
        or 0.0
    )
    atr3 = float(path_context.get("atr3", atr7) or atr7 or 1e-12)
    zone = float((row.get("features") or {}).get("zone_3", 0.0) or 0.0)
    return build_model_features(
        row.get("path_ticks") or [],
        side=int(candidate.side),
        event_direction=int(row["event_direction"]),
        event_id=int(row["event_id"]),
        reading=candidate.reading,
        trigger_level=str(row["trigger_level"]),
        zone_3=zone,
        atr3=atr3,
        atr7=atr7,
        range3=range3,
    )


def _build_feature_cache(
    rows: Sequence[Mapping[str, object]],
    candidates: Sequence[_Candidate],
) -> List[Dict[str, float]]:
    return [_candidate_features(rows[c.event_index], c) for c in candidates]


def _features_for(
    rows: Sequence[Mapping[str, object]],
    candidate: _Candidate,
    feature_cache: Optional[Sequence[Mapping[str, float]]],
    index: int,
) -> Mapping[str, float]:
    if feature_cache is not None:
        return feature_cache[index]
    return _candidate_features(rows[candidate.event_index], candidate)


def _direction_columns(asset_columns: Sequence[str]) -> List[str]:
    return list(MODEL_FEATURE_NAMES) + [f"asset::{name}" for name in asset_columns]


def _direction_medians(
    rows: Sequence[Mapping[str, object]],
    candidates: Sequence[_Candidate],
    indices: Sequence[int],
    np,
    *,
    feature_cache: Optional[Sequence[Mapping[str, float]]] = None,
) -> Dict[str, float]:
    medians: Dict[str, float] = {}
    for name in MODEL_FEATURE_NAMES:
        values = [
            float(_features_for(rows, candidates[index], feature_cache, index)[name])
            for index in indices
        ]
        medians[name] = float(median(values)) if values else 0.0
    return medians


def _direction_matrix_with_medians(
    rows: Sequence[Mapping[str, object]],
    candidates: Sequence[_Candidate],
    indices: Sequence[int],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    np,
    *,
    feature_cache: Optional[Sequence[Mapping[str, float]]] = None,
):
    matrix = []
    for index in indices:
        candidate = candidates[index]
        row = rows[candidate.event_index]
        features = _features_for(rows, candidate, feature_cache, index)
        vector = [float(features.get(name, medians.get(name, 0.0))) for name in MODEL_FEATURE_NAMES]
        asset = str(row["asset"])
        vector.extend(1.0 if asset == column else 0.0 for column in asset_columns)
        matrix.append(vector)
    return np.asarray(matrix, dtype=float)


def _direction_matrix(
    rows: Sequence[Mapping[str, object]],
    candidates: Sequence[_Candidate],
    indices: Sequence[int],
    asset_columns: Sequence[str],
    np,
    *,
    feature_cache: Optional[Sequence[Mapping[str, float]]] = None,
):
    medians = _direction_medians(
        rows, candidates, indices, np, feature_cache=feature_cache
    )
    return (
        _direction_matrix_with_medians(
            rows,
            candidates,
            indices,
            medians,
            asset_columns,
            np,
            feature_cache=feature_cache,
        ),
        medians,
    )


def _oof_probabilities(
    rows: Sequence[Mapping[str, object]],
    candidates: Sequence[_Candidate],
    y: Sequence[int],
    timestamps,
    indices: Sequence[int],
    purge_seconds: float,
    new_model,
    asset_columns: Sequence[str],
    np,
    *,
    feature_cache: Optional[Sequence[Mapping[str, float]]] = None,
) -> Dict[int, float]:
    block = sorted(int(i) for i in indices)
    if len(block) < 4:
        return {}
    result: Dict[int, float] = {}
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
            if not candidates[index].is_tie
            and float(timestamps[index]) + purge_seconds <= val_first_ts
        ]
        if len(fit_indices) < 4 or len(
            set(int(y[i]) for i in fit_indices)
        ) < 2:
            continue
        model = new_model()
        X_fit, medians = _direction_matrix(
            rows,
            candidates,
            fit_indices,
            asset_columns,
            np,
            feature_cache=feature_cache,
        )
        model.fit(X_fit, [int(y[i]) for i in fit_indices])
        X_val = _direction_matrix_with_medians(
            rows,
            candidates,
            val_indices,
            medians,
            asset_columns,
            np,
            feature_cache=feature_cache,
        )
        probabilities = model.predict_proba(X_val)[:, 1]
        for index, probability in zip(val_indices, probabilities):
            result[int(index)] = float(probability)
    return result


def _build_meta_rows(
    oof: Mapping[int, float],
    candidates: Sequence[_Candidate],
    rows: Sequence[Mapping[str, object]],
    *,
    feature_cache: Optional[Sequence[Mapping[str, float]]] = None,
) -> List[_MetaRow]:
    meta: List[_MetaRow] = []
    for index, probability in sorted(
        oof.items(), key=lambda item: (candidates[item[0]].timestamp, item[0])
    ):
        candidate = candidates[index]
        if candidate.is_tie:
            continue
        row = rows[candidate.event_index]
        filter_values = dict(
            _features_for(rows, candidate, feature_cache, index)
        )
        meta.append(
            _MetaRow(
                timestamp=float(row["timestamp"]),
                asset=str(row["asset"]),
                side=int(candidate.side),
                up_score=float(probability),
                margin=abs(float(probability) - 0.5),
                filter_values=filter_values,
                readiness=str(row.get("filter_readiness", "core")),
                direction_correct=bool(candidate.win),
                win=bool(candidate.win),
                reading=candidate.reading,
                event_id=int(row["event_id"]),
                event_direction=int(row["event_direction"]),
                trigger_level=str(row["trigger_level"]),
                activity_value=float(
                    (row.get("features") or {}).get("atr_7_pct_price", float("nan"))
                ),
            )
        )
    return meta


def _filter_matrix(
    rows: Sequence[_MetaRow],
    medians: Mapping[str, float],
    asset_columns: Sequence[str],
    np,
):
    matrix = []
    for row in rows:
        values = [
            float(row.filter_values.get(name, medians.get(name, 0.0)))
            for name in FILTER_FEATURES
        ]
        values.append(float(row.up_score))
        values.append(float(row.margin))
        values.extend(1.0 if row.asset == column else 0.0 for column in asset_columns)
        matrix.append(values)
    return np.asarray(matrix, dtype=float)


def _feature_columns(asset_columns: Sequence[str]) -> List[str]:
    return (
        list(FILTER_FEATURES)
        + list(MODEL1_FEATURE_COLUMNS)
        + [f"asset::{name}" for name in asset_columns]
    )


def _fit_filter(
    rows: Sequence[_MetaRow],
    new_filter,
    asset_columns,
    np,
):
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


def _oof_filter_scores(rows, new_filter, asset_columns, np):
    """Time-ordered out-of-fold filter probabilities for threshold selection."""

    if len(rows) < 20:
        return [], []
    scored_rows: List[_MetaRow] = []
    scored: List[float] = []
    bounds = (0.35, 0.55, 0.75, 1.0)
    for start_fraction, end_fraction in zip(bounds[:-1], bounds[1:]):
        fit_end = int(len(rows) * start_fraction)
        val_start = fit_end
        val_end = int(len(rows) * end_fraction)
        if fit_end < 10 or val_end <= val_start:
            continue
        fit_rows = rows[:fit_end]
        val_rows = rows[val_start:val_end]
        if len(set(1 if r.win else 0 for r in fit_rows)) < 2:
            continue
        model, preprocessor = _fit_filter(fit_rows, new_filter, asset_columns, np)
        scores = _score_meta_rows(model, preprocessor, val_rows, np)
        scored_rows.extend(val_rows)
        scored.extend(float(v) for v in scores)
    return scored_rows, scored


def _score_filter(model, preprocessor, rows, np):
    X = _filter_matrix(
        rows,
        preprocessor["medians"],
        preprocessor.get("asset_columns", []),
        np,
    )
    return model.predict_proba(X)[:, 1]


def _score_meta_rows(model, preprocessor, rows, np):
    return [float(value) for value in _score_filter(model, preprocessor, rows, np)]


def _calibrate(scores: Sequence[float], calibration: Mapping[str, object], np):
    x = np.asarray(calibration.get("x") or [0.0, 1.0], dtype=float)
    y = np.asarray(calibration.get("y") or [0.0, 1.0], dtype=float)
    values = np.asarray([float(v) for v in scores], dtype=float)
    if values.size == 0:
        return values
    if len(x) == 0 or len(x) != len(y):
        return values
    return np.interp(values, x, y)


def _select_threshold(
    rows: Sequence[_MetaRow],
    scores: Sequence[float],
    *,
    payout_rate: float,
    min_coverage: float,
    allow_small: bool,
    roc_auc_score,
    np,
):
    minimum_trades = 3 if allow_small else 10
    wins = np.asarray([1 if row.win else 0 for row in rows], dtype=float)
    values = np.asarray([float(v) for v in scores], dtype=float)
    base_rate = float(wins.mean()) if len(wins) else 0.0
    threshold = None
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
            len(values),
            max(minimum_trades, int(math.ceil(min_coverage * len(values)))),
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
    if len(set(int(v) for v in wins)) > 1:
        try:
            auc = float(roc_auc_score(wins, values))
        except ValueError:
            auc = None
    metrics = {
        "candidates": len(rows),
        "passed": count,
        "coverage": (count / len(rows)) if rows else 0.0,
        "win_rate": win_rate,
        "base_win_rate": base_rate,
        "win_lift": (
            None if win_rate is None else win_rate - base_rate
        ),
        "expected_value": (
            None
            if win_rate is None
            else round(win_rate * payout_rate - (1.0 - win_rate), 6)
        ),
        "payout_rate": payout_rate,
        "filter_auc": auc,
    }
    return threshold, metrics


def _directional_metrics(oof, y, balanced_accuracy_score, roc_auc_score):
    if not oof:
        return {"samples": 0}
    indices = list(oof.keys())
    scores = [float(oof[i]) for i in indices]
    labels = [int(y[i]) for i in indices]
    result: Dict[str, object] = {"samples": len(indices)}
    try:
        result["accuracy"] = sum(
            1 for s, l in zip(scores, labels) if (s >= 0.5) == (l == 1)
        ) / len(indices)
    except ZeroDivisionError:
        result["accuracy"] = None
    if len(set(labels)) > 1:
        try:
            result["auc"] = float(roc_auc_score(labels, scores))
        except ValueError:
            result["auc"] = None
        try:
            result["balanced_accuracy"] = float(
                balanced_accuracy_score(labels, [1 if s >= 0.5 else 0 for s in scores])
            )
        except ValueError:
            result["balanced_accuracy"] = None
    else:
        result["auc"] = None
        result["balanced_accuracy"] = None
    return result


def _dump(model, path: Path) -> None:
    import joblib

    joblib.dump(model, path)


def _publish_directory(source: Path, destination: Path) -> None:
    try:
        os.replace(source, destination)
    except OSError:
        shutil.copytree(source, destination)


__all__ = [
    "PackageTrainingResult",
    "TIE_RULES",
    "train_two_model_package",
]
