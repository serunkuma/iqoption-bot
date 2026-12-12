"""Resolve and preflight the trained event package."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from pocket_core.signal.event_driven.calibration import EventDrivenCalibration
from pocket_core.signal.event_driven.package_inference import TrainedPackageEngine

from iqoption_bot.settings import Settings, SettingsError


@dataclass(frozen=True)
class TrainedPackageInfo:
    manifest_path: Path
    artifact_path: Path
    asset: str
    version: str
    promotion_scope: str
    manifest: Mapping[str, Any]


def resolve_trained_package(
    settings: Settings,
    calibration: EventDrivenCalibration,
) -> TrainedPackageInfo:
    if not calibration.trained_manifest:
        raise SettingsError("trained calibration has no manifest path")
    manifest_path = Path(calibration.trained_manifest)
    if not manifest_path.is_absolute():
        manifest_path = settings.repo_root / manifest_path
    if not manifest_path.is_file():
        raise SettingsError(
            f"trained package manifest is missing: {manifest_path}; "
            "run `python -m tools.sync_pocket --source <pocket> --models`"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(f"Cannot read trained manifest {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SettingsError("Trained manifest must be a JSON object")
    asset = str(manifest.get("asset", ""))
    expected_asset = settings.asset.pocket_asset
    if asset != expected_asset:
        raise SettingsError(
            f"Trained manifest asset {asset!r} does not match {expected_asset!r}"
        )
    scope = str(manifest.get("promotion_scope", ""))
    if scope != "paper":
        raise SettingsError(
            "This paper slice requires promotion_scope='paper'; "
            f"got {scope!r}"
        )
    artifact_value = manifest.get("artifact_path")
    if not isinstance(artifact_value, str) or not artifact_value:
        raise SettingsError("Trained manifest has no artifact_path")
    artifact_path = Path(artifact_value)
    if not artifact_path.is_absolute():
        artifact_path = settings.repo_root / artifact_path
    if not artifact_path.is_dir():
        raise SettingsError(f"Trained package directory is missing: {artifact_path}")
    try:
        TrainedPackageEngine(artifact_path, expected_asset)
    except Exception as exc:  # package validation must fail closed
        raise SettingsError(
            f"Trained package failed preflight at {artifact_path}: {exc}"
        ) from exc
    return TrainedPackageInfo(
        manifest_path=manifest_path,
        artifact_path=artifact_path,
        asset=asset,
        version=str(manifest.get("version", "")),
        promotion_scope=scope,
        manifest=manifest,
    )
