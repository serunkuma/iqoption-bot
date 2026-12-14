"""Cross-asset honesty test over candidate ledgers.

The question is narrow: can a model fitted on the recorded features predict the
signed 60-second move on an asset it has never seen, better than simple fixed
rules?

Two tests are reported:

* leave-one-asset-out: fit on all other assets, predict the held-out asset;
* time split: fit on the first part of the session, predict the last part with a
  purge band between them.

Everything uses one observation per asset-minute so overlapping windows do not
inflate the result.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .feature_schema import FEATURE_NAMES
from .ledger import wilson_interval
from .stats import dedupe_per_asset_minute, load_ledger_rows

PURGE_SECONDS = 180.0
MIN_COVERAGE = 0.95


@dataclass(frozen=True)
class Outcome:
    name: str
    decided: int
    wins: int
    accuracy: Optional[float]
    low: Optional[float]
    high: Optional[float]

    @classmethod
    def build(cls, name: str, wins: int, decided: int) -> "Outcome":
        low, high = wilson_interval(wins, decided)
        return cls(
            name=name,
            decided=decided,
            wins=wins,
            accuracy=wins / decided if decided else None,
            low=None if decided == 0 else low,
            high=None if decided == 0 else high,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "decided": self.decided,
            "wins": self.wins,
            "accuracy": self.accuracy,
            "low": self.low,
            "high": self.high,
        }


def _usable_columns(rows: Sequence[Mapping[str, Any]]) -> List[int]:
    columns = []
    total = len(rows)
    if total == 0:
        return columns
    for index in range(len(FEATURE_NAMES)):
        present = sum(
            1
            for row in rows
            if index < len(row["features"]) and row["features"][index] is not None
        )
        if present / total >= MIN_COVERAGE:
            columns.append(index)
    return columns


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else 0.0


def _matrix(
    rows: Sequence[Mapping[str, Any]],
    columns: Sequence[int],
    medians: Mapping[int, float],
):
    import numpy as np

    matrix = np.empty((len(rows), len(columns)), dtype=float)
    for row_index, row in enumerate(rows):
        for column_index, feature_index in enumerate(columns):
            value = (
                row["features"][feature_index]
                if feature_index < len(row["features"])
                else None
            )
            matrix[row_index, column_index] = (
                float(value) if value is not None else medians[feature_index]
            )
    return matrix


def _fit_predict(
    train: Sequence[Mapping[str, Any]],
    test: Sequence[Mapping[str, Any]],
    columns: Sequence[int],
):
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingRegressor

    medians = {}
    for index in columns:
        values = [
            float(row["features"][index])
            for row in train
            if index < len(row["features"]) and row["features"][index] is not None
        ]
        medians[index] = _median(values)
    y_train = np.asarray([float(row["delta_pips"]) for row in train], dtype=float)
    model = HistGradientBoostingRegressor(
        max_iter=80,
        max_leaf_nodes=15,
        min_samples_leaf=10,
        l2_regularization=1.0,
        early_stopping=False,
        random_state=42,
    )
    model.fit(_matrix(train, columns, medians), y_train)
    predictions = model.predict(_matrix(test, columns, medians))
    return predictions


def _accuracy(predictions: Sequence[float], rows: Sequence[Mapping[str, Any]]) -> Outcome:
    wins = decided = 0
    for prediction, row in zip(predictions, rows):
        actual = float(row["delta_pips"])
        if prediction == 0 or actual == 0:
            continue
        decided += 1
        if (prediction > 0) == (actual > 0):
            wins += 1
    return Outcome.build("model", wins, decided)


def _rule_accuracy(
    name: str,
    rows: Sequence[Mapping[str, Any]],
    feature_name: str,
    sign: int,
) -> Outcome:
    try:
        index = FEATURE_NAMES.index(feature_name)
    except ValueError:
        return Outcome.build(name, 0, 0)
    wins = decided = 0
    for row in rows:
        value = row["features"][index] if index < len(row["features"]) else None
        actual = float(row["delta_pips"])
        if value is None or value == 0 or actual == 0:
            continue
        decided += 1
        prediction = sign * (1 if float(value) > 0 else -1)
        if (prediction > 0) == (actual > 0):
            wins += 1
    return Outcome.build(name, wins, decided)


def _up_share(rows: Sequence[Mapping[str, Any]]) -> Outcome:
    wins = sum(1 for row in rows if float(row["delta_pips"]) > 0)
    decided = sum(1 for row in rows if float(row["delta_pips"]) != 0)
    return Outcome.build("always_up", wins, decided)


def _mae(predictions: Sequence[float], rows: Sequence[Mapping[str, Any]]) -> Tuple[float, float]:
    import numpy as np

    errors = [
        abs(float(prediction) - float(row["delta_pips"]))
        for prediction, row in zip(predictions, rows)
    ]
    zero = [abs(float(row["delta_pips"])) for row in rows]
    if not errors:
        return 0.0, 0.0
    return float(np.mean(errors)), float(np.mean(zero))


def leave_one_asset_out(
    rows: Sequence[Mapping[str, Any]],
    *,
    min_train: int = 200,
    min_test: int = 30,
) -> List[Dict[str, Any]]:
    assets = sorted({row["asset"] for row in rows})
    results: List[Dict[str, Any]] = []
    for held_out in assets:
        train = [row for row in rows if row["asset"] != held_out]
        test = [row for row in rows if row["asset"] == held_out]
        if len(train) < min_train or len(test) < min_test:
            results.append(
                {
                    "asset": held_out,
                    "skipped": True,
                    "reason": f"train={len(train)} test={len(test)}",
                }
            )
            continue
        columns = _usable_columns(train)
        if not columns:
            results.append(
                {"asset": held_out, "skipped": True, "reason": "no usable features"}
            )
            continue
        predictions = _fit_predict(train, test, columns)
        model = _accuracy(predictions, test)
        rotation = _rule_accuracy("rotation", test, "dist_poc_3_atr", -1)
        momentum = _rule_accuracy("momentum", test, "roc_3", 1)
        up = _up_share(test)
        mae, zero_mae = _mae(predictions, test)
        results.append(
            {
                "asset": held_out,
                "skipped": False,
                "train_rows": len(train),
                "test_rows": len(test),
                "model": model.to_dict(),
                "rotation": rotation.to_dict(),
                "momentum": momentum.to_dict(),
                "always_up": up.to_dict(),
                "mae_pips": mae,
                "zero_baseline_mae_pips": zero_mae,
                "features_used": [FEATURE_NAMES[index] for index in columns],
            }
        )
    return results


def time_split(
    rows: Sequence[Mapping[str, Any]],
    *,
    train_fraction: float = 0.6,
    min_train: int = 200,
    min_test: int = 30,
) -> Dict[str, Any]:
    timestamps = sorted(float(row["timestamp"]) for row in rows)
    if len(timestamps) < min_train + min_test:
        return {"skipped": True, "reason": f"rows={len(timestamps)}"}
    cut = timestamps[int(len(timestamps) * train_fraction)]
    train = [row for row in rows if float(row["timestamp"]) < cut - PURGE_SECONDS]
    test = [row for row in rows if float(row["timestamp"]) >= cut]
    if len(train) < min_train or len(test) < min_test:
        return {
            "skipped": True,
            "reason": f"train={len(train)} test={len(test)} after purge",
        }
    columns = _usable_columns(train)
    if not columns:
        return {"skipped": True, "reason": "no usable features"}
    predictions = _fit_predict(train, test, columns)
    model = _accuracy(predictions, test)
    rotation = _rule_accuracy("rotation", test, "dist_poc_3_atr", -1)
    momentum = _rule_accuracy("momentum", test, "roc_3", 1)
    mae, zero_mae = _mae(predictions, test)
    return {
        "skipped": False,
        "cut_timestamp": cut,
        "purge_seconds": PURGE_SECONDS,
        "train_rows": len(train),
        "test_rows": len(test),
        "model": model.to_dict(),
        "rotation": rotation.to_dict(),
        "momentum": momentum.to_dict(),
        "always_up": _up_share(test).to_dict(),
        "mae_pips": mae,
        "zero_baseline_mae_pips": zero_mae,
        "features_used": [FEATURE_NAMES[index] for index in columns],
    }


def build_cross_asset(
    directories: Sequence[Path],
    horizon: int,
    *,
    min_train: int = 200,
    min_test: int = 30,
) -> Dict[str, Any]:
    rows = load_ledger_rows(directories, horizon)
    deduped = dedupe_per_asset_minute(rows)
    return {
        "directories": [str(path) for path in directories],
        "horizon_seconds": horizon,
        "candidates": len(rows),
        "independent_observations": len(deduped),
        "assets": sorted({row["asset"] for row in deduped}),
        "leave_one_asset_out": leave_one_asset_out(
            deduped, min_train=min_train, min_test=min_test
        ),
        "time_split": time_split(deduped, min_train=min_train, min_test=min_test),
        "warnings": [
            "assets captured in the same session share market time; leave-one-asset-out does not remove that correlation",
            "one observation per asset-minute; effects smaller than a few points need far more sessions",
        ],
    }


def render_markdown(payload: Mapping[str, Any]) -> str:
    lines = [
        "# Cross-Asset Honesty Test",
        "",
        f"- Ledgers: {', '.join(payload['directories'])}",
        f"- Horizon: {payload['horizon_seconds']}s",
        f"- Independent observations: {payload['independent_observations']}",
        f"- Assets: {', '.join(payload['assets'])}",
        "",
        "## Leave one asset out",
        "",
        "| Held out | Test rows | Model | Rotation | Momentum | Always up |",
        "|---|---:|---|---|---|---|",
    ]
    for item in payload["leave_one_asset_out"]:
        if item.get("skipped"):
            lines.append(f"| {item['asset']} | — | skipped: {item['reason']} | | | |")
            continue
        lines.append(
            f"| {item['asset']} | {item['test_rows']} | "
            f"{_fmt(item['model'])} | {_fmt(item['rotation'])} | "
            f"{_fmt(item['momentum'])} | {_fmt(item['always_up'])} |"
        )
    split = payload.get("time_split") or {}
    lines += ["", "## Time split", ""]
    if split.get("skipped"):
        lines.append(f"Skipped: {split.get('reason')}")
    else:
        lines += [
            f"- Train rows: {split['train_rows']}",
            f"- Test rows: {split['test_rows']}",
            f"- Model: {_fmt(split['model'])}",
            f"- Rotation: {_fmt(split['rotation'])}",
            f"- Momentum: {_fmt(split['momentum'])}",
            f"- Always up: {_fmt(split['always_up'])}",
            f"- MAE: {split['mae_pips']:.4f} pips (zero baseline {split['zero_baseline_mae_pips']:.4f})",
        ]
    if payload.get("warnings"):
        lines += ["", "## Warnings", ""]
        lines.extend(f"- {warning}" for warning in payload["warnings"])
    lines.append("")
    return "\n".join(lines)


def _fmt(outcome: Mapping[str, Any]) -> str:
    if not outcome or not outcome.get("decided"):
        return "—"
    low = outcome.get("low")
    high = outcome.get("high")
    interval = f" [{low:.2f}, {high:.2f}]" if low is not None else ""
    return f"{outcome['accuracy']:.3f} ({outcome['wins']}/{outcome['decided']}){interval}"


__all__ = [
    "build_cross_asset",
    "leave_one_asset_out",
    "render_markdown",
    "time_split",
]
