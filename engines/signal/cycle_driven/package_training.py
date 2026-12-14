"""Train and package the cycle-driven model.

The target is the trade outcome: whether the trigger's direction was correct.
The trigger picks the side; the model decides whether to take it. This is the
meta-labeling structure, with a small regularized logistic regression.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from .dataset import CycleSample
from .features import FEATURE_NAMES, FEATURE_SCHEMA_VERSION

ASSUMED_PAYOUT = 0.86
TRAINING_GATE = 1.0 / (1.0 + ASSUMED_PAYOUT)
INTERACTION_NAMES = (
    "ix_streak_trigger",
    "ix_cycle_trigger",
    "ix_cycle_streak",
)


def _matrix(samples: Sequence[CycleSample], interactions: bool) -> np.ndarray:
    index = {name: position for position, name in enumerate(FEATURE_NAMES)}
    rows = []
    for sample in samples:
        row = [float(sample.features[name]) for name in FEATURE_NAMES]
        if interactions:
            row.extend(
                [
                    row[index["streak_len"]] * row[index["trigger_state"]],
                    row[index["cycle_position"]] * row[index["trigger_state"]],
                    row[index["cycle_position"]] * row[index["streak_len"]],
                ]
            )
        rows.append(row)
    return np.asarray(rows, dtype=float)


def _wilson(wins: int, n: int, z: float = 1.96) -> tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denominator = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    margin = (
        z
        * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
        / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _unique_minutes(samples: Sequence[CycleSample]) -> int:
    return len({(sample.session, sample.decision_time) for sample in samples})


def train_cycle_package(
    train_samples: Sequence[CycleSample],
    test_samples: Sequence[CycleSample],
    output_dir: str | Path,
    *,
    payout: float = ASSUMED_PAYOUT,
    version: str = "v1",
    seed: int = 42,
    interactions: bool = False,
    asset: Optional[str] = None,
    pooled_assets: Sequence[str] = (),
) -> Dict[str, Any]:
    """Fit, evaluate and write a candidate package."""

    import joblib
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import brier_score_loss, log_loss
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler

    if not train_samples or not test_samples:
        raise ValueError("Both train and test samples are required")

    def matrix(samples: Sequence[CycleSample]) -> np.ndarray:
        return _matrix(samples, interactions)

    def target(samples: Sequence[CycleSample]) -> np.ndarray:
        return np.asarray([1 if sample.win else 0 for sample in samples], dtype=int)

    x_train = matrix(train_samples)
    y_train = target(train_samples)
    x_test = matrix(test_samples)
    y_test = target(test_samples)

    model = Pipeline(
        [
            ("scale", StandardScaler()),
            (
                "logit",
                LogisticRegression(
                    C=0.5,
                    class_weight="balanced",
                    max_iter=1000,
                    random_state=seed,
                ),
            ),
        ]
    )
    model.fit(x_train, y_train)

    probabilities = model.predict_proba(x_test)[:, 1]
    gate = TRAINING_GATE
    selected = [
        (sample, float(probability))
        for sample, probability in zip(test_samples, probabilities)
        if float(probability) >= gate
    ]
    wins = sum(1 for sample, _ in selected if sample.win)
    n = len(selected)
    rate = wins / n if n else None
    low, high = _wilson(wins, n) if n else (None, None)
    by_session: Dict[str, List[int]] = {}
    for sample, _ in selected:
        bucket = by_session.setdefault(sample.session, [0, 0])
        bucket[0] += 1
        bucket[1] += 1 if sample.win else 0
    positive_sessions = sum(
        1
        for values in by_session.values()
        if values[0] >= 20 and values[1] / values[0] > gate
    )

    coefficients = dict(
        zip(
            list(FEATURE_NAMES) + (list(INTERACTION_NAMES) if interactions else []),
            [float(value) for value in model.named_steps["logit"].coef_[0]],
        )
    )
    ordered = sorted(coefficients.items(), key=lambda item: -abs(item[1]))

    metadata: Dict[str, Any] = {
        "version": version,
        "asset": asset,
        "pooled_assets": list(pooled_assets) or ([asset] if asset else []),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "feature_names": list(FEATURE_NAMES),
        "interactions": bool(interactions),
        "model": "logistic_regression",
        "payout": float(payout),
        "gate": gate,
        "train_samples": len(train_samples),
        "test_samples": len(test_samples),
        "train_minutes": _unique_minutes(train_samples),
        "test_minutes": _unique_minutes(test_samples),
        "selected_n": n,
        "coverage": n / len(test_samples) if test_samples else None,
        "win_rate": rate,
        "wilson95_low": low,
        "wilson95_high": high,
        "positive_sessions": positive_sessions,
        "brier": float(brier_score_loss(y_test, probabilities)),
        "log_loss": float(log_loss(y_test, probabilities)),
        "coefficients": coefficients,
        "top_features": ordered[:8],
        "sessions": {
            name: {
                "n": values[0],
                "wins": values[1],
                "rate": values[1] / values[0] if values[0] else None,
            }
            for name, values in sorted(by_session.items())
        },
    }

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, output / "model.joblib")
    with (output / "metadata.json").open("w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2, allow_nan=False)
        handle.write("\n")

    lines = [
        f"# Cycle Model {version}",
        "",
        f"- Train samples: {metadata['train_samples']} ({metadata['train_minutes']} minutes)",
        f"- Test samples: {metadata['test_samples']} ({metadata['test_minutes']} minutes)",
        f"- Payout: {payout} (gate {gate:.4f})",
        f"- Brier: {metadata['brier']:.4f}",
        f"- Log loss: {metadata['log_loss']:.4f}",
        "",
        "## Holdout",
        "",
        f"- Selected N: {n}",
        f"- Coverage: {metadata['coverage']:.3f}" if metadata["coverage"] is not None else "- Coverage: -",
        f"- Win rate: {rate:.4f}" if rate is not None else "- Win rate: -",
        f"- Wilson 95% low: {low:.4f}" if low is not None else "- Wilson 95% low: -",
        f"- Positive sessions: {positive_sessions}",
        "",
        "## Top coefficients",
        "",
        "| Feature | Coefficient |",
        "|---|---:|",
    ]
    for name, value in ordered:
        lines.append(f"| {name} | {value:+.4f} |")
    (output / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return metadata


__all__ = ["train_cycle_package"]
