"""
CalibrationBase — shared calibration loader for all signal models.

    Loads calibration JSON from disk and supports programmatic overrides
    passed at construction (used by optimizer backtests). No settings.json
    runtime overrides — the system uses static calibrations only.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class CalibrationBase:
    """
    Base calibration loader.

    Subclasses call super().__init__() with a resolved Path and their model name.
    Programmatic overrides passed at construction support optimizer backtest injection.
    """

    def __init__(
        self,
        calibration_path: Path,
        model_name: str,
        overrides: Optional[Dict[str, Any]] = None,
    ):
        self._config: Dict[str, Any] = {}
        self._model_name = model_name
        self._overrides = overrides or {}

        if calibration_path.exists():
            with open(calibration_path) as f:
                self._config = json.load(f)
        elif calibration_path:
            logger.warning("Calibration file not found for %s: %s", model_name, calibration_path)

        if not self._config:
            logger.warning("Empty config after loading calibration for %s from %s", model_name, calibration_path)

        self._apply_overrides()

    @staticmethod
    def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> None:
        """Recursively merge overlay into base in-place."""
        for key, value in overlay.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                CalibrationBase._deep_merge(base[key], value)
            else:
                base[key] = value

    def _apply_overrides(self) -> None:
        """Merge programmatic overrides passed at construction.
        Supports arbitrary-depth dotted keys (e.g. "signal_gate.bb_location_learning.ewma_alpha")."""
        if not self._overrides:
            return
        for key, value in self._overrides.items():
            if key in self._config:
                if isinstance(self._config[key], dict) and isinstance(value, dict):
                    self._deep_merge(self._config[key], value)
                else:
                    self._config[key] = value
            else:
                parts = key.split(".")
                target = self._config
                for i, part in enumerate(parts):
                    if i == len(parts) - 1:
                        if isinstance(target, dict) and part in target:
                            target[part] = value
                    else:
                        if isinstance(target, dict) and part in target:
                            target = target[part]
                        else:
                            break

    def get(self, key: str, default: Any = None) -> Any:
        """Dotted-key accessor (e.g. get('probability.min_confidence', 0.35))."""
        keys = key.split(".")
        value: Any = self._config
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            else:
                return default
            if value is None:
                return default
        return value

    @property
    def config(self) -> Dict[str, Any]:
        return self._config
