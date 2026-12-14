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
    symbol: str
    display_name: str = ""


@dataclass(frozen=True)
class SignalSettings:
    engine: str
    calibration_path: Path


@dataclass(frozen=True)
class BridgeSettings:
    """Where the extension bridge listens."""

    host: str
    port: int


@dataclass(frozen=True)
class ExecutionSettings:
    stake: float
    payout: Optional[float]
    max_open_trades: int
    settlement_grace_seconds: float
    cooldown_seconds: float
    settlement_timeout_seconds: float
    shutdown_settle_seconds: float
    min_payout: int
    demo_only: bool
    kill_switch_path: Path
    payout_refresh_seconds: float
    payout_max_age_seconds: float
    live_balance_id: Optional[int]
    live_journal_path: Path
    live_ledger_root: Path


@dataclass(frozen=True)
class StorageSettings:
    data_root: Path
    run_root: Path
    ledger_root: Path
    model_root: Path
    manifest_root: Path
    history_root: Path
    datasets_root: Path
    tick_root: Path
    payout_root: Path


@dataclass(frozen=True)
class TelemetrySettings:
    heartbeat_seconds: float


@dataclass(frozen=True)
class ReportingSettings:
    enabled: bool
    markdown: bool
    html: bool


@dataclass(frozen=True)
class Settings:
    schema_version: int
    mode: str
    asset: AssetSettings
    signal: SignalSettings
    bridge: BridgeSettings
    execution: ExecutionSettings
    storage: StorageSettings
    telemetry: TelemetrySettings
    reporting: ReportingSettings
    repo_root: Path
    source_path: Path

    def resolve(self, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else self.repo_root / path

    def validate_for_mode(self) -> None:
        if not self.asset.symbol:
            raise SettingsError("asset.symbol is required")
        if self.mode == "paper" and self.execution.payout is None:
            raise SettingsError(
                "execution.payout is required for paper settlement; set the "
                f"current {self.asset.symbol} payout in settings.json"
            )
        if self.mode == "demo":
            if not self.execution.demo_only:
                raise SettingsError(
                    "execution.demo_only must be true in demo mode"
                )
            if self.execution.min_payout < 1:
                raise SettingsError("execution.min_payout must be a percent")
        if self.mode == "live":
            if self.execution.demo_only:
                raise SettingsError(
                    "execution.demo_only must be false in live mode"
                )
            if self.execution.live_balance_id is None:
                raise SettingsError(
                    "execution.live_balance_id is required in live mode; "
                    "real orders must name the exact balance"
                )
            if self.execution.stake <= 0:
                raise SettingsError("execution.stake must be positive")
            if self.execution.min_payout < 1:
                raise SettingsError("execution.min_payout must be a percent")
            if not str(self.execution.kill_switch_path):
                raise SettingsError("execution.kill_switch_path is required in live mode")
        calibration = self.resolve(self.signal.calibration_path)
        if not calibration.is_file():
            raise SettingsError(f"signal.calibration_path is missing: {calibration}")

    def validate_for_paper(self) -> None:
        """Backwards-compatible alias; validates the configured mode."""

        self.validate_for_mode()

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
        for key in (
            "kill_switch_path",
            "live_journal_path",
            "live_ledger_root",
        ):
            payload["execution"][key] = str(payload["execution"][key])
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
    if schema_version != 3:
        raise SettingsError("settings.schema_version must be 3")
    mode = str(payload.get("mode", "")).strip()
    if mode not in ("paper", "demo", "live"):
        raise SettingsError(
            "settings.mode must be 'paper', 'demo', or 'live'"
        )

    asset_raw = _mapping(payload.get("asset"), "asset")
    symbol = str(
        asset_raw.get("symbol", asset_raw.get("pocket_asset", ""))
    ).strip()
    if not symbol:
        raise SettingsError("asset.symbol is required")
    active_id = asset_raw.get("active_id")
    if active_id is not None and not isinstance(active_id, (str, int)):
        raise SettingsError("asset.active_id must be a string, integer, or null")

    signal_raw = _mapping(payload.get("signal"), "signal")
    engine = str(signal_raw.get("engine", "cycle_driven")).strip()
    if engine not in ("event_driven", "cycle_driven"):
        raise SettingsError(
            "signal.engine must be 'event_driven' or 'cycle_driven'"
        )
    calibration_path = str(signal_raw.get("calibration_path", "")).strip()
    if not calibration_path:
        raise SettingsError("signal.calibration_path is required")

    bridge_raw = _mapping(payload.get("bridge"), "bridge")
    host = str(bridge_raw.get("host", "")).strip()
    if not host:
        raise SettingsError("bridge.host is required")
    try:
        port = int(bridge_raw.get("port", 0))
    except (TypeError, ValueError) as exc:
        raise SettingsError("bridge.port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SettingsError("bridge.port must be between 1 and 65535")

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
    settlement_timeout = _positive_float(
        execution_raw.get("settlement_timeout_seconds", 180.0),
        "execution.settlement_timeout_seconds",
    )
    shutdown_settle = _positive_float(
        execution_raw.get("shutdown_settle_seconds", 180.0),
        "execution.shutdown_settle_seconds",
    )
    try:
        min_payout = int(execution_raw.get("min_payout", 85))
    except (TypeError, ValueError) as exc:
        raise SettingsError("execution.min_payout must be an integer percent") from exc
    if not 1 <= min_payout < 100:
        raise SettingsError("execution.min_payout must be between 1 and 99")
    demo_only = execution_raw.get("demo_only", True)
    if not isinstance(demo_only, bool):
        raise SettingsError("execution.demo_only must be a boolean")
    live_balance_raw = execution_raw.get("live_balance_id")
    if live_balance_raw is None:
        live_balance_id = None
    else:
        try:
            live_balance_id = int(live_balance_raw)
        except (TypeError, ValueError) as exc:
            raise SettingsError(
                "execution.live_balance_id must be an integer"
            ) from exc
        if live_balance_id <= 0:
            raise SettingsError("execution.live_balance_id must be positive")
    live_journal_value = str(
        execution_raw.get("live_journal_path", "data/trade/live-orders.jsonl")
    ).strip()
    live_ledger_value = str(
        execution_raw.get("live_ledger_root", "data/trade/live-ledger")
    ).strip()
    kill_switch_value = str(
        execution_raw.get("kill_switch_path", "data/trade/KILL")
    ).strip()
    if not kill_switch_value:
        raise SettingsError("execution.kill_switch_path is required")
    payout_refresh = _positive_float(
        execution_raw.get("payout_refresh_seconds", 30.0),
        "execution.payout_refresh_seconds",
        allow_zero=True,
    )
    payout_max_age = _positive_float(
        execution_raw.get("payout_max_age_seconds", 90.0),
        "execution.payout_max_age_seconds",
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

    reporting_raw = payload.get("reporting")
    if reporting_raw is None:
        reporting_raw = {}
    if not isinstance(reporting_raw, Mapping):
        raise SettingsError("reporting must be an object")
    enabled = reporting_raw.get("enabled", True)
    markdown = reporting_raw.get("markdown", True)
    html = reporting_raw.get("html", True)
    for label, value in (
        ("reporting.enabled", enabled),
        ("reporting.markdown", markdown),
        ("reporting.html", html),
    ):
        if not isinstance(value, bool):
            raise SettingsError(f"{label} must be a boolean")

    return Settings(
        schema_version=3,
        mode=mode,
        asset=AssetSettings(
            active_id=active_id,
            symbol=symbol,
            display_name=str(asset_raw.get("display_name", "")),
        ),
        signal=SignalSettings(
            engine=engine,
            calibration_path=storage_path_like(calibration_path, root),
        ),
        bridge=BridgeSettings(host=host, port=port),
        execution=ExecutionSettings(
            stake=stake,
            payout=payout,
            max_open_trades=max_open_trades,
            settlement_grace_seconds=grace,
            cooldown_seconds=cooldown,
            settlement_timeout_seconds=settlement_timeout,
            shutdown_settle_seconds=shutdown_settle,
            min_payout=min_payout,
            demo_only=demo_only,
            kill_switch_path=storage_path_like(kill_switch_value, root),
            payout_refresh_seconds=payout_refresh,
            payout_max_age_seconds=payout_max_age,
            live_balance_id=live_balance_id,
            live_journal_path=storage_path_like(
                live_journal_value, root
            ),
            live_ledger_root=storage_path_like(live_ledger_value, root),
        ),
        storage=StorageSettings(
            data_root=storage_path("data_root"),
            run_root=storage_path("run_root"),
            ledger_root=storage_path("ledger_root"),
            model_root=storage_path("model_root"),
            manifest_root=storage_path("manifest_root"),
            history_root=storage_path("history_root", "data/history/assets"),
            datasets_root=storage_path("datasets_root", "data/event_datasets"),
            tick_root=storage_path("tick_root", "data/ticks"),
            payout_root=storage_path("payout_root", "data/payouts"),
        ),
        telemetry=TelemetrySettings(heartbeat_seconds=heartbeat),
        reporting=ReportingSettings(
            enabled=bool(enabled),
            markdown=bool(markdown),
            html=bool(html),
        ),
        repo_root=root,
        source_path=source_path,
    )


def storage_path_like(value: str, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path
