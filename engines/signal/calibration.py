"""Resolve the calibration overlay for the configured signal engine.

Two engines exist, and exactly one is active per run:

- ``event_driven``: an event stream plus a weighted decision (manual) or a
  trained package (trained).
- ``cycle_driven``: a streak condition, a seven-candle cycle, and a measured or
  bar-close entry (rule), optionally plus a trained package.

The lane switch is ``settings.signal.engine``. The two engines are exclusive;
they never stack.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Union

from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.event_driven.calibration import EventDrivenCalibration

from settings import Settings, SettingsError

Calibration = Union[EventDrivenCalibration, CycleDrivenCalibration]


def resolve_calibration(settings: Settings) -> Calibration:
    path = calibration_path(settings)
    if not path.is_file():
        raise SettingsError(f"signal calibration is missing: {path}")
    if settings.signal.engine == "event_driven":
        return _resolve_event(settings, path)
    return _resolve_cycle(settings, path)


def _resolve_event(settings: Settings, path: Path) -> EventDrivenCalibration:
    try:
        calibration = EventDrivenCalibration.load(str(path))
    except (OSError, ValueError) as exc:
        raise SettingsError(f"invalid event calibration {path}: {exc}") from exc
    chain = replace(
        calibration.chain,
        seed_directory=str(settings.storage.chain_root),
    )
    calibration = replace(calibration, chain=chain)
    if calibration.trained_manifest:
        manifest_path = settings.resolve(calibration.trained_manifest)
        calibration = replace(
            calibration,
            trained_manifest=str(manifest_path),
        )
    asset = settings.asset.symbol
    try:
        calibration.min_tick_size(asset)
        calibration.pip_size(asset)
    except ValueError as exc:
        raise SettingsError(f"event calibration {path}: {exc}") from exc
    return calibration


def _resolve_cycle(settings: Settings, path: Path) -> CycleDrivenCalibration:
    try:
        calibration = CycleDrivenCalibration.load(str(path))
    except (OSError, ValueError) as exc:
        raise SettingsError(f"invalid cycle calibration {path}: {exc}") from exc
    if calibration.mode == "trained":
        if not calibration.model_path:
            raise SettingsError("trained cycle calibration has no model_path")
        calibration = replace(
            calibration,
            model_path=str(settings.resolve(calibration.model_path)),
        )
    return calibration


def calibration_path(settings: Settings) -> Path:
    return settings.resolve(settings.signal.calibration_path)


def tick_size(calibration: Calibration, asset: str) -> float:
    """Price quantum for either calibration shape."""
    cycle_method = getattr(calibration, "tick_size", None)
    if callable(cycle_method):
        return float(cycle_method(asset))
    return float(calibration.min_tick_size(asset))
