"""Typed IQ Option paper settings.

All relative paths resolve against the repository root, not the process CWD.
The paper settings are intentionally narrow: one asset, one fixed stake, and one
paper execution mode.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Optional


class SettingsError(ValueError):
    """Raised when settings are missing or unsafe for paper mode."""


@dataclass(frozen=True)
class AssetSettings:
    active_id: Optional[Any]
    pocket_asset: str
    display_name: str = ""


@dataclass(frozen=True)
class SignalSettings:
    calibration_path: Path


@dataclass(frozen=True)
class ReceiverSettings:
    host: str
    port: int


@dataclass(frozen=True)
class ExecutionSettings:
    stake: float
    payout: Optional[float]
    max_open_trades: int
    settlement_grace_seconds: float
    cooldown_seconds: float


@dataclass(frozen=True)
class StorageSettings:
    data_root: Path
    run_root: Path
    ledger_root: Path
    chain_root: Path
    model_root: Path
    manifest_root: Path
    history_root: Path
    datasets_root: Path


@dataclass(frozen=True)
class TelemetrySettings:
    heartbeat_seconds: float


@dataclass(frozen=True)
class Settings:
    schema_version: int
    mode: str
    asset: AssetSettings
    signal: SignalSettings
    receiver: ReceiverSettings
    execution: ExecutionSettings
    storage: StorageSettings
    telemetry: TelemetrySettings
    repo_root: Path
    source_path: Path

    def resolve(self, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.repo_root / path

    def validate_for_paper(self) -> None:
        if self.asset.active_id is None:
            raise SettingsError(
                "asset.active_id is not set; run `python runner.py asset-discover` "
                "and pin the BTCUSD_otc active_id"
            )
        if self.execution.payout is None:
            raise SettingsError(
                "execution.payout is required for paper settlement; set the "
                "current BTCUSD_otc payout in settings.json"
            )
        calibration = self.resolve(self.signal.calibration_path)
        if not calibration.is_file():
            raise SettingsError(f"signal.calibration_path is missing: {calibration}")

    def settings_hash(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.source_path.read_bytes())
        calibration = self.resolve(self.signal.calibration_path)
        if calibration.is_file():
            digest.update(calibration.read_bytes())
        return digest.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["repo_root"] = str(self.repo_root)
        payload["source_path"] = str(self.source_path)
        for key in ("calibration_path",):
            payload["signal"][key] = str(payload["signal"][key])
        for key, value in payload["storage"].items():
            payload["storage"][key] = str(value)
        return payload


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SettingsError(f"{label} must be an object")
    return value


def _positive_float(value: Any, label: str, *, allow_zero: bool = False) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{label} must be numeric") from exc
    if parsed < 0 or (parsed == 0 and not allow_zero):
        raise SettingsError(f"{label} must be positive")
    return parsed


def load_settings(
    path: str | Path = "settings.json",
    *,
    repo_root: Optional[Path] = None,
) -> Settings:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    root = root.resolve()
    source_path = Path(path)
    if not source_path.is_absolute():
        source_path = root / source_path
    try:
        raw = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(f"Cannot read {source_path}: {exc}") from exc
    payload = _mapping(raw, "settings")

    schema_version = payload.get("schema_version")
    if schema_version != 1:
        raise SettingsError("settings.schema_version must be 1")
    mode = str(payload.get("mode", "")).strip()
    if mode != "paper":
        raise SettingsError("settings.mode must be 'paper' in this slice")

    asset_raw = _mapping(payload.get("asset"), "asset")
    pocket_asset = str(asset_raw.get("pocket_asset", "")).strip()
    if not pocket_asset:
        raise SettingsError("asset.pocket_asset is required")
    active_id = asset_raw.get("active_id")
    if active_id is not None and not isinstance(active_id, (str, int)):
        raise SettingsError("asset.active_id must be a string, integer, or null")

    signal_raw = _mapping(payload.get("signal"), "signal")
    calibration_path = str(signal_raw.get("calibration_path", "")).strip()
    if not calibration_path:
        raise SettingsError("signal.calibration_path is required")

    receiver_raw = _mapping(payload.get("receiver"), "receiver")
    host = str(receiver_raw.get("host", "")).strip()
    if not host:
        raise SettingsError("receiver.host is required")
    try:
        port = int(receiver_raw.get("port", 0))
    except (TypeError, ValueError) as exc:
        raise SettingsError("receiver.port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SettingsError("receiver.port must be between 1 and 65535")

    execution_raw = _mapping(payload.get("execution"), "execution")
    stake = _positive_float(execution_raw.get("stake"), "execution.stake")
    payout_value = execution_raw.get("payout")
    payout = (
        None
        if payout_value is None
        else _positive_float(payout_value, "execution.payout")
    )
    if payout is not None and payout >= 5.0:
        raise SettingsError("execution.payout must be less than 5.0")
    try:
        max_open_trades = int(execution_raw.get("max_open_trades", 1))
    except (TypeError, ValueError) as exc:
        raise SettingsError("execution.max_open_trades must be an integer") from exc
    if max_open_trades != 1:
        raise SettingsError("This paper slice supports exactly one open trade")
    grace = _positive_float(
        execution_raw.get("settlement_grace_seconds", 5.0),
        "execution.settlement_grace_seconds",
        allow_zero=True,
    )
    cooldown = _positive_float(
        execution_raw.get("cooldown_seconds", 0.0),
        "execution.cooldown_seconds",
        allow_zero=True,
    )

    storage_raw = _mapping(payload.get("storage"), "storage")
    def storage_path(key: str, default: str = "") -> Path:
        value = str(storage_raw.get(key, default)).strip()
        if not value:
            raise SettingsError(f"storage.{key} is required")
        path_value = Path(value)
        return path_value if path_value.is_absolute() else root / path_value

    telemetry_raw = _mapping(payload.get("telemetry"), "telemetry")
    heartbeat = _positive_float(
        telemetry_raw.get("heartbeat_seconds", 5.0),
        "telemetry.heartbeat_seconds",
    )

    return Settings(
        schema_version=1,
        mode=mode,
        asset=AssetSettings(
            active_id=active_id,
            pocket_asset=pocket_asset,
            display_name=str(asset_raw.get("display_name", "")),
        ),
        signal=SignalSettings(
            calibration_path=storage_path_like(calibration_path, root),
        ),
        receiver=ReceiverSettings(host=host, port=port),
        execution=ExecutionSettings(
            stake=stake,
            payout=payout,
            max_open_trades=max_open_trades,
            settlement_grace_seconds=grace,
            cooldown_seconds=cooldown,
        ),
        storage=StorageSettings(
            data_root=storage_path("data_root"),
            run_root=storage_path("run_root"),
            ledger_root=storage_path("ledger_root"),
            chain_root=storage_path("chain_root"),
            model_root=storage_path("model_root"),
            manifest_root=storage_path("manifest_root"),
            history_root=storage_path("history_root", "data/history"),
            datasets_root=storage_path("datasets_root", "data/event_datasets"),
        ),
        telemetry=TelemetrySettings(heartbeat_seconds=heartbeat),
        repo_root=root,
        source_path=source_path,
    )


def storage_path_like(value: str, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path
