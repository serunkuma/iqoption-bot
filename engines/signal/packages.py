"""Resolve and preflight an optional trained signal package.

Rule and manual modes need no artifact. Trained modes resolve a pinned package
and validate it before the lane starts; any mismatch fails closed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from engines.signal.cycle_driven.calibration import CycleDrivenCalibration
from engines.signal.cycle_driven.package_inference import CycleModel
from engines.signal.event_driven.calibration import EventDrivenCalibration
from engines.signal.event_driven.contract import (
    TRAINED_PACKAGE_SCHEMA_VERSION_V5,
)
from engines.signal.event_driven.package_inference import TrainedPackageEngine

from settings import Settings, SettingsError


@dataclass(frozen=True)
class TrainedPackageInfo:
    engine: str
    manifest_path: Path
    artifact_path: Path
    asset: str
    version: str
    promotion_scope: str
    manifest: Mapping[str, Any]
    observation_grid: str = "tick"
    artifact_schema_version: Optional[int] = None
    model_generation: str = ""
    feature_schema_version: str = ""
    payout_rate: Optional[float] = None
    filter_threshold: Optional[float] = None


def resolve_trained_package(
    settings: Settings,
    calibration: Any,
) -> Optional[TrainedPackageInfo]:
    if isinstance(calibration, EventDrivenCalibration):
        if calibration.mode != "trained":
            return None
        return _resolve_event(settings, calibration)
    if isinstance(calibration, CycleDrivenCalibration):
        if calibration.mode != "trained":
            return None
        return _resolve_cycle(settings, calibration)
    raise SettingsError(f"unsupported calibration type: {type(calibration).__name__}")


def _resolve_event(
    settings: Settings,
    calibration: EventDrivenCalibration,
) -> TrainedPackageInfo:
    if not calibration.trained_manifest:
        raise SettingsError("trained event calibration has no manifest path")
    manifest_path = Path(calibration.trained_manifest)
    if not manifest_path.is_absolute():
        manifest_path = settings.repo_root / manifest_path
    if not manifest_path.is_file():
        raise SettingsError(
            f"trained event manifest is missing: {manifest_path}; "
            "train or import an IQ artifact before running a trained lane"
        )
    manifest = _load_manifest(manifest_path)
    asset = str(manifest.get("asset", ""))
    expected_asset = settings.asset.symbol
    if asset != expected_asset:
        raise SettingsError(
            f"trained event manifest asset {asset!r} does not match "
            f"{expected_asset!r}"
        )
    scope = str(manifest.get("promotion_scope", ""))
    account_kind = (
        str(getattr(settings, "account_kind", "") or "").strip()
        or ("live" if settings.mode == "live" else "demo")
    )
    expected_scope = "live" if account_kind == "live" else "paper"
    if scope != expected_scope:
        raise SettingsError(
            f"account kind {account_kind!r} requires "
            f"promotion_scope={expected_scope!r}; got {scope!r}. Promote the "
            "package before starting this lane."
        )
    artifact_value = manifest.get("artifact_path")
    if not isinstance(artifact_value, str) or not artifact_value:
        raise SettingsError("trained event manifest has no artifact_path")
    artifact_path = Path(artifact_value)
    if not artifact_path.is_absolute():
        artifact_path = settings.repo_root / artifact_path
    if not artifact_path.is_dir():
        raise SettingsError(f"trained event package directory is missing: {artifact_path}")
    metadata_path = artifact_path / "metadata.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(
            f"trained event package metadata is unreadable at {metadata_path}: {exc}"
        ) from exc
    if not isinstance(metadata, dict):
        raise SettingsError("trained event package metadata must be a JSON object")
    schema = metadata.get("artifact_schema_version")
    if schema == TRAINED_PACKAGE_SCHEMA_VERSION_V5:
        from engines.signal.event_driven.v5_package import TrainedPackageEngineV5

        engine_cls = TrainedPackageEngineV5
        model_generation = "v5"
    else:
        engine_cls = TrainedPackageEngine
        model_generation = "v4"
    try:
        engine_cls(artifact_path, expected_asset)
    except Exception as exc:  # package validation must fail closed
        raise SettingsError(
            f"trained event package failed preflight at {artifact_path}: {exc}"
        ) from exc
    filter_meta = metadata.get("filter")
    filter_meta = filter_meta if isinstance(filter_meta, Mapping) else {}
    raw_threshold = filter_meta.get("threshold")
    raw_payout = (
        metadata.get("payout_rate")
        or filter_meta.get("payout_rate")
        or manifest.get("payout_rate")
    )
    try:
        filter_threshold = (
            float(raw_threshold) if raw_threshold is not None else None
        )
        payout_rate = float(raw_payout) if raw_payout is not None else None
    except (TypeError, ValueError):
        filter_threshold = None
        payout_rate = None
    return TrainedPackageInfo(
        engine="event_driven",
        manifest_path=manifest_path,
        artifact_path=artifact_path,
        asset=asset,
        version=str(manifest.get("version", "")),
        promotion_scope=scope,
        manifest=manifest,
        observation_grid=str(manifest.get("observation_grid") or "tick"),
        artifact_schema_version=int(schema) if isinstance(schema, int) else None,
        model_generation=model_generation,
        feature_schema_version=str(
            metadata.get("feature_schema_version")
            or metadata.get("directional_feature_schema_version")
            or ""
        ),
        payout_rate=payout_rate,
        filter_threshold=filter_threshold,
    )


def _resolve_cycle(
    settings: Settings,
    calibration: CycleDrivenCalibration,
) -> TrainedPackageInfo:
    if not calibration.model_path:
        raise SettingsError("trained cycle calibration has no model_path")
    package_path = settings.resolve(calibration.model_path)
    if not package_path.is_dir():
        raise SettingsError(f"trained cycle package directory is missing: {package_path}")
    metadata_path = package_path / "metadata.json"
    manifest = _load_manifest(metadata_path)
    expected_asset = settings.asset.symbol
    asset = str(manifest.get("asset") or "")
    pooled = manifest.get("pooled_assets") or []
    if asset != expected_asset and expected_asset not in pooled:
        raise SettingsError(
            f"trained cycle package asset {asset!r} does not match "
            f"{expected_asset!r} and is not in pooled_assets"
        )
    try:
        CycleModel(package_path)
    except Exception as exc:
        raise SettingsError(
            f"trained cycle package failed preflight at {package_path}: {exc}"
        ) from exc
    return TrainedPackageInfo(
        engine="cycle_driven",
        manifest_path=metadata_path,
        artifact_path=package_path,
        asset=asset,
        version=str(manifest.get("version", "")),
        promotion_scope=str(manifest.get("promotion_scope", "paper")),
        manifest=manifest,
    )


def _load_manifest(path: Path) -> Mapping[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(f"Cannot read trained manifest {path}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SettingsError("Trained manifest must be a JSON object")
    return manifest
