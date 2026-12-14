"""Static calibration for the cycle-driven signal model.

The default file lives beside this module; an instance may override it at
``instances/{name}/cycle_driven/calibration.json``. The rule lane trades the
streak, cycle and C8 trigger; the trained lane adds a pinned model.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from .c8_trigger import TriggerConfig
from .cycle import CycleConfig
from .streak import StreakConfig

DEFAULT_CALIBRATION_PATH = Path(__file__).with_name("calibration.json")
ALLOWED_MODES: Tuple[str, ...] = ("rule", "trained")
ALLOWED_EXPIRIES: Tuple[int, ...] = (60,)


@dataclass(frozen=True)
class CycleDrivenCalibration:
    mode: str = "rule"
    expiry_seconds: int = 60
    signal_valid_for_seconds: int = 8
    payout_floor: float = 0.87
    min_probability: float = 0.5208
    rule_probability: float = 0.55
    streak: StreakConfig = field(default_factory=StreakConfig)
    cycle: CycleConfig = field(default_factory=CycleConfig)
    trigger: TriggerConfig = field(default_factory=TriggerConfig)
    trigger_mode: str = "c8"
    min_tick_size: float = 0.00001
    model_path: Optional[str] = None
    sources: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in ALLOWED_MODES:
            raise ValueError(f"cycle_driven mode must be one of {ALLOWED_MODES}")
        if self.trigger_mode not in ("c8", "bar"):
            raise ValueError(
                "cycle_driven trigger_mode must be 'c8' or 'bar'"
            )
        if not math.isfinite(float(self.min_tick_size)) or self.min_tick_size <= 0:
            raise ValueError("cycle_driven min_tick_size must be positive")
        if self.expiry_seconds not in ALLOWED_EXPIRIES:
            raise ValueError(
                f"cycle_driven expiry_seconds is fixed at 60; got {self.expiry_seconds}"
            )
        if not 1 <= int(self.signal_valid_for_seconds) <= int(self.expiry_seconds):
            raise ValueError(
                "cycle_driven signal_valid_for_seconds must be between 1 and expiry"
            )
        for name in ("payout_floor", "min_probability", "rule_probability"):
            value = float(getattr(self, name))
            if not math.isfinite(value) or not 0.0 < value < 1.0:
                raise ValueError(f"cycle_driven {name} must be in (0, 1)")
        if self.mode == "trained" and not self.model_path:
            raise ValueError("trained cycle_driven requires model_path")

    @classmethod
    def load(
        cls,
        override_path: Optional[str] = None,
        default_path: Optional[Path] = None,
    ) -> "CycleDrivenCalibration":
        default_path = default_path or DEFAULT_CALIBRATION_PATH
        base = _read_mapping(default_path) if default_path.is_file() else {}
        sources = [str(default_path)] if default_path.is_file() else []
        if override_path and Path(override_path).is_file():
            override = _read_mapping(Path(override_path))
            base = _merge(base, override)
            sources.append(str(override_path))
        return cls.from_mapping(base, sources=tuple(sources))

    @classmethod
    def from_mapping(
        cls,
        config: Mapping[str, Any],
        sources: Tuple[str, ...] = (),
    ) -> "CycleDrivenCalibration":
        known = {
            "mode",
            "expiry_seconds",
            "signal_valid_for_seconds",
            "payout_floor",
            "min_probability",
            "rule_probability",
            "streak",
            "cycle",
            "trigger",
            "trigger_mode",
            "min_tick_size",
            "model_path",
        }
        unknown = set(config) - known
        if unknown:
            raise ValueError(f"Unknown cycle_driven calibration keys: {sorted(unknown)}")

        streak_raw = config.get("streak", {}) or {}
        if not isinstance(streak_raw, Mapping):
            raise ValueError("cycle_driven streak settings must be an object")
        cycle_raw = config.get("cycle", {}) or {}
        if not isinstance(cycle_raw, Mapping):
            raise ValueError("cycle_driven cycle settings must be an object")
        trigger_raw = config.get("trigger", {}) or {}
        if not isinstance(trigger_raw, Mapping):
            raise ValueError("cycle_driven trigger settings must be an object")

        return cls(
            mode=str(config.get("mode", "rule")),
            expiry_seconds=int(config.get("expiry_seconds", 60)),
            signal_valid_for_seconds=int(config.get("signal_valid_for_seconds", 8)),
            payout_floor=float(config.get("payout_floor", 0.87)),
            min_probability=float(config.get("min_probability", 0.5348)),
            rule_probability=float(config.get("rule_probability", 0.55)),
            streak=StreakConfig.from_mapping(streak_raw),
            cycle=CycleConfig.from_mapping(cycle_raw),
            trigger=TriggerConfig.from_mapping(trigger_raw),
            trigger_mode=str(config.get("trigger_mode", "c8")),
            min_tick_size=float(config.get("min_tick_size", 0.00001)),
            model_path=(
                str(config["model_path"])
                if config.get("model_path") is not None
                else None
            ),
            sources=sources,
        )

    def tick_size(self, asset: str) -> float:
        """Return the price quantum used for profile bins."""
        del asset
        return float(self.min_tick_size)

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "expiry_seconds": self.expiry_seconds,
            "signal_valid_for_seconds": self.signal_valid_for_seconds,
            "payout_floor": self.payout_floor,
            "min_probability": self.min_probability,
            "rule_probability": self.rule_probability,
            "streak": {
                name: getattr(self.streak, name)
                for name in self.streak.__dataclass_fields__
            },
            "cycle": {
                name: getattr(self.cycle, name)
                for name in self.cycle.__dataclass_fields__
            },
            "trigger": {
                name: getattr(self.trigger, name)
                for name in self.trigger.__dataclass_fields__
            },
            "trigger_mode": self.trigger_mode,
            "min_tick_size": self.min_tick_size,
            "model_path": self.model_path,
        }


def _read_mapping(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"cycle_driven calibration must be a JSON object: {path}")
    return payload


def _merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


__all__ = [
    "ALLOWED_EXPIRIES",
    "ALLOWED_MODES",
    "DEFAULT_CALIBRATION_PATH",
    "CycleDrivenCalibration",
]
