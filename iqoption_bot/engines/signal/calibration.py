"""Load and validate the IQ event calibration overlay."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from pocket_core.signal.event_driven.calibration import EventDrivenCalibration

from iqoption_bot.settings import Settings, SettingsError


def resolve_calibration(settings: Settings) -> EventDrivenCalibration:
    path = settings.resolve(settings.signal.calibration_path)
    if not path.is_file():
        raise SettingsError(f"event calibration is missing: {path}")
    calibration = EventDrivenCalibration.load(str(path))
    if calibration.mode != "trained":
        raise SettingsError(
            "paper mode requires a trained event calibration; "
            f"{path} resolved to mode={calibration.mode!r}"
        )
    if not calibration.trained_manifest:
        raise SettingsError("trained event calibration has no trained_manifest")
    manifest_path = settings.resolve(calibration.trained_manifest)
    chain = replace(
        calibration.chain,
        seed_directory=str(settings.storage.chain_root),
    )
    calibration = replace(
        calibration,
        trained_manifest=str(manifest_path),
        chain=chain,
    )
    asset = settings.asset.pocket_asset
    calibration.min_tick_size(asset)
    calibration.pip_size(asset)
    return calibration


def calibration_path(settings: Settings) -> Path:
    return settings.resolve(settings.signal.calibration_path)
