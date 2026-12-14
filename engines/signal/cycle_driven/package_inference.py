"""Load a trained cycle-driven package.

The package is a frozen artifact: one model plus metadata. The engine loads it
once and never refits in session.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np


class CycleModel:
    """A fitted cycle model loaded from a package directory."""

    def __init__(self, package_path: str | Path) -> None:
        self.path = Path(package_path)
        metadata_path = self.path / "metadata.json"
        model_path = self.path / "model.joblib"
        if not metadata_path.is_file() or not model_path.is_file():
            raise FileNotFoundError(
                f"Cycle package is incomplete: {self.path}"
            )
        with metadata_path.open("r", encoding="utf-8") as handle:
            self.metadata: dict[str, Any] = json.load(handle)
        self.feature_names = tuple(self.metadata["feature_names"])
        self.interactions = bool(self.metadata.get("interactions", False))
        import joblib

        self.model = joblib.load(model_path)

    def predict(self, features: Mapping[str, float]) -> float:
        vector = [
            float(features.get(name, 0.0)) for name in self.feature_names
        ]
        if self.interactions:
            index = {
                name: position
                for position, name in enumerate(self.feature_names)
            }
            vector.extend(
                [
                    vector[index["streak_len"]] * vector[index["trigger_state"]],
                    vector[index["cycle_position"]] * vector[index["trigger_state"]],
                    vector[index["cycle_position"]] * vector[index["streak_len"]],
                ]
            )
        probability = self.model.predict_proba(
            np.asarray([vector], dtype=float)
        )[0, 1]
        return float(probability)


__all__ = ["CycleModel"]
