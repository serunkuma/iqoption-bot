"""In-session learning, cadence guard and session archive for the event model.

The loaded package is immutable. Resolved candidates are buffered and both
models are periodically refit in memory. A session-end child package records the
updated models for explicit operator review; nothing is auto-adopted.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .contract import EVENT_EXPIRY_SECONDS, TRAINED_PACKAGE_SCHEMA_VERSION
from .feature_schema import FEATURE_NAMES

DEFAULT_REFIT_INTERVAL_SECONDS = 420.0
DEFAULT_MIN_SAMPLES = 40
DEFAULT_BUFFER_MAX = 500
DEFAULT_VALIDATION_FRACTION = 0.25
DEFAULT_TOLERANCE = 0.02
DEFAULT_IDLE_SECONDS = 300.0
DEFAULT_RELAX_STEP = 0.01
DEFAULT_MAX_RELAX = 0.15
DEFAULT_THRESHOLD_FLOOR = 0.30

SOURCES = ("placed", "ghost", "abstain", "other")


@dataclass(frozen=True)
class OnlineSample:
    candidate_id: str
    timestamp: float
    asset: str
    side: int
    up_score: float
    margin: float
    directional_features: Mapping[str, float]
    filter_features: Mapping[str, float]
    readiness: str
    source: str
    directional_correct: bool
    actual_direction: int
    win: bool


@dataclass
class _Pending:
    candidate_id: str
    timestamp: float
    asset: str
    side: int
    up_score: float
    margin: float
    entry_price: float
    expiry_time: float
    directional_features: Mapping[str, float]
    filter_features: Mapping[str, float]
    readiness: str
    source: str


@dataclass
class CadenceGuard:
    """Session-wide idle relax with a hard floor."""

    idle_seconds: float = DEFAULT_IDLE_SECONDS
    relax_step: float = DEFAULT_RELAX_STEP
    max_relax: float = DEFAULT_MAX_RELAX
    threshold_floor: float = DEFAULT_THRESHOLD_FLOOR
    last_trade_at: Optional[float] = None

    def record_trade(self, timestamp: float) -> None:
        self.last_trade_at = float(timestamp)

    def effective_threshold(
        self, base_threshold: float, timestamp: float
    ) -> Tuple[float, float]:
        if self.last_trade_at is None:
            return float(base_threshold), 0.0
        idle = max(0.0, float(timestamp) - self.last_trade_at)
        if idle < self.idle_seconds:
            return float(base_threshold), 0.0
        minutes = (idle - self.idle_seconds) / 60.0
        relaxation = min(self.max_relax, minutes * self.relax_step)
        effective = max(self.threshold_floor, float(base_threshold) - relaxation)
        relaxation = float(base_threshold) - effective
        return effective, relaxation


class SessionLearner:
    """Bounded sample buffer, ghost resolution and refit scheduling."""

    def __init__(
        self,
        *,
        session_id: str,
        asset: str,
        refit_interval_seconds: float = DEFAULT_REFIT_INTERVAL_SECONDS,
        min_samples: int = DEFAULT_MIN_SAMPLES,
        buffer_max: int = DEFAULT_BUFFER_MAX,
        validation_fraction: float = DEFAULT_VALIDATION_FRACTION,
        tolerance: float = DEFAULT_TOLERANCE,
        cadence: Optional[CadenceGuard] = None,
    ) -> None:
        if refit_interval_seconds <= 0 or min_samples < 1 or buffer_max < min_samples:
            raise ValueError("Invalid online learning limits")
        if not 0.0 < validation_fraction < 1.0:
            raise ValueError("validation_fraction must be in (0, 1)")
        self.session_id = session_id
        self.asset = asset
        self.refit_interval_seconds = float(refit_interval_seconds)
        self.min_samples = int(min_samples)
        self.buffer_max = int(buffer_max)
        self.validation_fraction = float(validation_fraction)
        self.tolerance = float(tolerance)
        self.cadence = cadence or CadenceGuard(last_trade_at=None)
        self.buffer: List[OnlineSample] = []
        self.pending: List[_Pending] = []
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.first_resolved_at: Optional[float] = None
        self.last_refit_at: Optional[float] = None
        self.resolved_since_refit = 0
        self.refit_count = 0
        self.accepted_refits = 0
        self.rejected_refits = 0
        self.placed_samples = 0
        self.ghost_samples = 0
        self.dropped_samples = 0
        self._sequence = 0

    def register_candidate(
        self,
        *,
        timestamp: float,
        asset: str,
        side: int,
        up_score: float,
        margin: float,
        entry_price: float,
        directional_features: Mapping[str, float],
        filter_features: Mapping[str, float],
        readiness: str,
        source: str,
        entry_delay_seconds: float = 0.0,
    ) -> str:
        if source not in SOURCES:
            raise ValueError(f"Unknown sample source: {source}")
        self._sequence += 1
        candidate_id = f"{self.session_id}-{self._sequence}"
        self.pending.append(
            _Pending(
                candidate_id=candidate_id,
                timestamp=float(timestamp),
                asset=asset,
                side=int(side),
                up_score=float(up_score),
                margin=float(margin),
                entry_price=float(entry_price),
                expiry_time=float(timestamp + entry_delay_seconds + EVENT_EXPIRY_SECONDS),
                directional_features=dict(directional_features),
                filter_features=dict(filter_features),
                readiness=readiness,
                source=source,
            )
        )
        if source == "placed":
            self.cadence.record_trade(timestamp)
        return candidate_id

    def resolve(self, price: float, timestamp: float) -> List[OnlineSample]:
        if not math.isfinite(price) or price <= 0:
            return []
        if not math.isfinite(timestamp):
            return []
        ready = [item for item in self.pending if item.expiry_time <= timestamp]
        if not ready:
            return []
        self.pending = [item for item in self.pending if item.expiry_time > timestamp]
        resolved: List[OnlineSample] = []
        for item in ready:
            move = float(price) - item.entry_price
            actual_direction = 1 if move > 0 else 0 if move < 0 else -1
            direction_correct = (move > 0 and item.side > 0) or (
                move < 0 and item.side < 0
            )
            win = direction_correct and move != 0
            sample = OnlineSample(
                candidate_id=item.candidate_id,
                timestamp=item.timestamp,
                asset=item.asset,
                side=item.side,
                up_score=item.up_score,
                margin=item.margin,
                directional_features=item.directional_features,
                filter_features=item.filter_features,
                readiness=item.readiness,
                source=item.source,
                directional_correct=bool(direction_correct),
                actual_direction=int(actual_direction),
                win=bool(win),
            )
            self.buffer.append(sample)
            resolved.append(sample)
            if sample.source == "placed":
                self.placed_samples += 1
            else:
                self.ghost_samples += 1
        if len(self.buffer) > self.buffer_max:
            self.buffer = self.buffer[-self.buffer_max :]
        self.resolved_since_refit += len(resolved)
        if resolved and self.first_resolved_at is None:
            self.first_resolved_at = float(timestamp)
        return resolved

    def should_refit(self, timestamp: float) -> bool:
        if len(self.buffer) < self.min_samples or self.first_resolved_at is None:
            return False
        reference = (
            self.last_refit_at
            if self.last_refit_at is not None
            else self.first_resolved_at
        )
        return float(timestamp) - float(reference) >= self.refit_interval_seconds

    def note_refit(self, accepted: bool, timestamp: float) -> None:
        self.refit_count += 1
        self.last_refit_at = float(timestamp)
        self.resolved_since_refit = 0
        if accepted:
            self.accepted_refits += 1
        else:
            self.rejected_refits += 1

    def summary(self) -> Dict[str, object]:
        return {
            "session_id": self.session_id,
            "asset": self.asset,
            "started_at": self.started_at,
            "refit_interval_seconds": self.refit_interval_seconds,
            "last_refit_at": self.last_refit_at,
            "buffer_samples": len(self.buffer),
            "pending_samples": len(self.pending),
            "placed_samples": self.placed_samples,
            "ghost_samples": self.ghost_samples,
            "refit_count": self.refit_count,
            "accepted_refits": self.accepted_refits,
            "rejected_refits": self.rejected_refits,
            "dropped_samples": self.dropped_samples,
        }


class OnlineModelUpdater:
    """Periodic in-memory refit of both package models with a safety gate."""

    def __init__(self, package_engine, learner: SessionLearner) -> None:
        self.package = package_engine
        self.learner = learner
        self.last_metrics: Dict[str, object] = {}

    def maybe_refit(self, timestamp: float):
        if not self.learner.should_refit(timestamp):
            return False
        try:
            import numpy as np
            from sklearn.ensemble import (
                HistGradientBoostingClassifier,
                RandomForestClassifier,
            )
            from sklearn.metrics import balanced_accuracy_score
        except ImportError:
            return False
        samples = self.learner.buffer
        split = max(1, int(len(samples) * (1.0 - self.learner.validation_fraction)))
        train_rows = samples[:split]
        validation_rows = samples[split:]
        if not validation_rows:
            return False
        directional_train = [
            sample for sample in train_rows if sample.actual_direction != -1
        ]
        directional_validation = [
            sample for sample in validation_rows if sample.actual_direction != -1
        ]
        directional_labels = [
            1 if sample.actual_direction > 0 else 0
            for sample in directional_train
        ]
        if len(set(directional_labels)) < 2 or not directional_validation:
            return False
        X_dir_train = self.package.directional_matrix(directional_train)
        X_dir_val = self.package.directional_matrix(directional_validation)
        candidate_direction = HistGradientBoostingClassifier(
            max_iter=80,
            learning_rate=0.05,
            max_leaf_nodes=15,
            l2_regularization=1.0,
            early_stopping=False,
            random_state=42,
        )
        candidate_direction.fit(
            X_dir_train, np.asarray(directional_labels, dtype=int)
        )
        direction_labels_val = [
            1 if sample.actual_direction > 0 else 0
            for sample in directional_validation
        ]
        current_direction = self.package.directional_score(X_dir_val)
        candidate_direction_score = candidate_direction.predict_proba(X_dir_val)[:, 1]

        filter_labels = [1 if sample.win else 0 for sample in train_rows]
        if len(set(filter_labels)) < 2:
            return False
        X_filter_train = self.package.filter_matrix(train_rows)
        X_filter_val = self.package.filter_matrix(validation_rows)
        candidate_filter = RandomForestClassifier(
            n_estimators=120,
            max_depth=6,
            min_samples_leaf=20,
            class_weight="balanced",
            random_state=42,
            n_jobs=-1,
        )
        candidate_filter.fit(X_filter_train, np.asarray(filter_labels, dtype=int))
        current_filter_score = self.package.filter_score(X_filter_val)
        candidate_filter_score = candidate_filter.predict_proba(X_filter_val)[:, 1]

        current_dir_acc = _balanced_accuracy(
            direction_labels_val, current_direction, balanced_accuracy_score
        )
        candidate_dir_acc = _balanced_accuracy(
            direction_labels_val, candidate_direction_score, balanced_accuracy_score
        )
        filter_labels_val = [1 if sample.win else 0 for sample in validation_rows]
        current_filter_acc = _accuracy(filter_labels_val, current_filter_score)
        candidate_filter_acc = _accuracy(
            filter_labels_val, candidate_filter_score
        )
        accepted = (
            candidate_dir_acc is not None
            and current_dir_acc is not None
            and candidate_dir_acc >= current_dir_acc - self.learner.tolerance
            and candidate_filter_acc is not None
            and current_filter_acc is not None
            and candidate_filter_acc >= current_filter_acc - self.learner.tolerance
        )
        self.last_metrics = {
            "validation_samples": len(validation_rows),
            "current_directional_balanced_accuracy": current_dir_acc,
            "candidate_directional_balanced_accuracy": candidate_dir_acc,
            "current_filter_accuracy": current_filter_acc,
            "candidate_filter_accuracy": candidate_filter_acc,
            "accepted": accepted,
        }
        if accepted:
            self.package.adopt(candidate_direction, candidate_filter)
        self.learner.note_refit(accepted, timestamp)
        return accepted


def _balanced_accuracy(labels, scores, metric) -> Optional[float]:
    if not labels or len(set(labels)) < 2:
        return None
    predictions = [1 if value >= 0.5 else 0 for value in scores]
    return float(metric(labels, predictions))


def _accuracy(labels, scores) -> Optional[float]:
    if not labels:
        return None
    predictions = [1 if value >= 0.5 else 0 for value in scores]
    return sum(
        1 for actual, predicted in zip(labels, predictions) if actual == predicted
    ) / len(labels)


def write_session_archive(
    *,
    package_engine,
    learner: SessionLearner,
    parent_metadata: Mapping[str, object],
    parent_path: Path,
    archive_root: Path,
    config: Mapping[str, object],
) -> Path:
    """Write an immutable child package for operator review."""
    session_dir = (
        Path(archive_root)
        / str(parent_metadata.get("asset", "unknown"))
        / str(parent_metadata.get("version", "unknown"))
        / "sessions"
        / learner.session_id
    )
    if session_dir.exists():
        raise FileExistsError(f"Session archive already exists: {session_dir}")
    session_dir.parent.mkdir(parents=True, exist_ok=True)
    metadata = dict(parent_metadata)
    metadata.update(
        {
            "artifact_schema_version": TRAINED_PACKAGE_SCHEMA_VERSION,
            "package_kind": "session_child",
            "parent_path": str(parent_path),
            "parent_hash": _hash_file(Path(parent_path) / "metadata.json"),
            "session": learner.summary(),
            "session_config": dict(config),
            "approval_status": "pending",
            "promotion_eligible": False,
            "promotion_scope": "none",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    with tempfile.TemporaryDirectory(
        prefix=f".{learner.session_id}.",
        dir=session_dir.parent,
    ) as temp_dir:
        temporary_path = Path(temp_dir) / "package"
        temporary_path.mkdir()
        import joblib

        joblib.dump(
            package_engine.directional_model,
            temporary_path / f"directional_{EVENT_EXPIRY_SECONDS}s.joblib",
        )
        joblib.dump(
            package_engine.filter_model,
            temporary_path / "filter.joblib",
        )
        with (temporary_path / "metadata.json").open("w", encoding="utf-8") as output:
            json.dump(metadata, output, indent=2, allow_nan=False)
            output.write("\n")
        os.replace(temporary_path, session_dir)
    return session_dir


def _hash_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


__all__ = [
    "CadenceGuard",
    "DEFAULT_BUFFER_MAX",
    "DEFAULT_IDLE_SECONDS",
    "DEFAULT_MAX_RELAX",
    "DEFAULT_MIN_SAMPLES",
    "DEFAULT_REFIT_INTERVAL_SECONDS",
    "DEFAULT_RELAX_STEP",
    "DEFAULT_THRESHOLD_FLOOR",
    "OnlineModelUpdater",
    "OnlineSample",
    "SOURCES",
    "SessionLearner",
    "write_session_archive",
]
