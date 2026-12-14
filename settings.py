"""Typed IQ Option settings.

All relative paths resolve against the repository root, not the process CWD.
One document describes the account: bridge, fixed stake, execution mode, and one
*lane* per asset (asset + signal engine). ``runner.py`` fans a lane out into a
tick subscription, a signal runtime, and an execution engine; everything
account-level (bridge, guard, ledger) stays shared.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from engines.market.schedule import TradingSchedule


class SettingsError(ValueError):
    """Raised when settings are missing or unsafe for paper mode."""


@dataclass(frozen=True)
class AssetSettings:
    active_id: Optional[Any]
    symbol: str
    display_name: str = ""
    #: Optional per-asset stake override; ``None`` uses ``execution.stake``.
    stake: Optional[float] = None
    #: Optional per-asset payout for paper settlement; ``None`` uses
    #: ``execution.payout``. The broker's quoted payout differs per instrument.
    payout: Optional[float] = None
    #: Optional weekly market-hours schedule (UTC offset + per-day windows).
    schedule: Optional[TradingSchedule] = None


@dataclass(frozen=True)
class SignalSettings:
    engine: str
    calibration_path: Path


@dataclass(frozen=True)
class LaneSettings:
    """One asset and the signal engine that trades it.

    A lane is the unit ``runner.py`` fans out: its own tick subscription, signal
    runtime, observation grid, and execution engine. Account-level state (the
    bridge, the client, the guard, the ledger) stays shared.
    """

    asset: AssetSettings
    signal: SignalSettings

    @property
    def symbol(self) -> str:
        return self.asset.symbol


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
    #: Concurrent positions allowed on any single asset.
    max_open_trades_per_asset: int = 1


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
    lanes: Tuple[LaneSettings, ...]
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

    # -- lanes -------------------------------------------------------------

    @property
    def symbols(self) -> Tuple[str, ...]:
        return tuple(lane.symbol for lane in self.lanes)

    @property
    def lane_count(self) -> int:
        return len(self.lanes)

    def lane(self, symbol: str) -> LaneSettings:
        for lane in self.lanes:
            if lane.symbol == symbol:
                return lane
        raise SettingsError(f"{symbol!r} is not a configured lane")

    def with_lane(self, symbol: str) -> "Settings":
        """This document viewed as one lane.

        Every engine reads ``settings.asset`` and ``settings.signal``, so a
        per-lane view is enough to run the existing single-asset code once per
        lane. Account-level sections are shared unchanged.
        """

        lane = self.lane(symbol)
        execution = self.execution
        if lane.asset.stake is not None:
            execution = replace(execution, stake=float(lane.asset.stake))
        if lane.asset.payout is not None:
            execution = replace(execution, payout=float(lane.asset.payout))
        return replace(
            self,
            asset=lane.asset,
            signal=lane.signal,
            execution=execution,
        )

    def validate_for_mode(self) -> None:
        if not self.lanes:
            raise SettingsError("settings must define at least one asset lane")
        seen_symbols: set[str] = set()
        seen_ids: set[str] = set()
        for lane in self.lanes:
            if not lane.asset.symbol:
                raise SettingsError("every lane requires asset.symbol")
            if lane.asset.symbol in seen_symbols:
                raise SettingsError(
                    f"asset.symbol {lane.asset.symbol!r} is configured twice; "
                    "one lane per asset"
                )
            seen_symbols.add(lane.asset.symbol)
            if lane.asset.active_id is not None:
                key = str(lane.asset.active_id)
                if key in seen_ids:
                    raise SettingsError(
                        f"asset.active_id {key} is configured twice; one lane "
                        "per asset"
                    )
                seen_ids.add(key)
            calibration = self.resolve(lane.signal.calibration_path)
            if not calibration.is_file():
                raise SettingsError(
                    f"signal.calibration_path is missing for {lane.asset.symbol}: "
                    f"{calibration}"
                )
        if self.mode == "paper":
            missing_payout = [
                lane.symbol
                for lane in self.lanes
                if self.execution.payout is None and lane.asset.payout is None
            ]
            if self.execution.payout is None and missing_payout:
                raise SettingsError(
                    "execution.payout is required for paper settlement on "
                    f"{', '.join(missing_payout)}; set the current payout in "
                    "settings.json (top level or per lane)"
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

    def validate_for_paper(self) -> None:
        """Backwards-compatible alias; validates the configured mode."""

        self.validate_for_mode()

    def settings_hash(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.source_path.read_bytes())
        for lane in self.lanes:
            calibration = self.resolve(lane.signal.calibration_path)
            if calibration.is_file():
                digest.update(calibration.read_bytes())
        return digest.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["repo_root"] = str(self.repo_root)
        payload["source_path"] = str(self.source_path)
        for key in ("calibration_path",):
            payload["signal"][key] = str(payload["signal"][key])
        for lane in payload["lanes"]:
            lane["signal"]["calibration_path"] = str(
                lane["signal"]["calibration_path"]
            )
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


def _lane_settings(
    asset_raw: Mapping[str, Any],
    default_signal: Mapping[str, Any],
    root: Path,
) -> LaneSettings:
    """One asset plus the signal engine that trades it.

    The signal block is optional per lane: it falls back to the document's
    top-level ``signal``. Two assets can share one calibration file, which is
    how five ``event_driven`` manual lanes are configured.
    """

    symbol = str(asset_raw.get("symbol", asset_raw.get("pocket_asset", ""))).strip()
    if not symbol:
        raise SettingsError("asset.symbol is required")
    active_id = asset_raw.get("active_id")
    if active_id is not None and not isinstance(active_id, (str, int)):
        raise SettingsError("asset.active_id must be a string, integer, or null")

    stake_raw = asset_raw.get("stake")
    stake = (
        None
        if stake_raw is None
        else _positive_float(stake_raw, f"assets[{symbol}].stake")
    )
    payout_raw = asset_raw.get("payout")
    payout = None
    if payout_raw is not None:
        payout = _positive_float(payout_raw, f"assets[{symbol}].payout")
        if payout >= 5.0:
            raise SettingsError(f"assets[{symbol}].payout must be less than 5.0")

    schedule_raw = asset_raw.get("schedule")
    schedule = None
    if schedule_raw is not None:
        try:
            schedule = TradingSchedule.from_mapping(
                _mapping(schedule_raw, f"assets[{symbol}].schedule")
            )
        except ValueError as exc:
            raise SettingsError(f"assets[{symbol}].schedule: {exc}") from exc

    signal_raw = asset_raw.get("signal")
    if signal_raw is None:
        signal_raw = default_signal
    signal_raw = _mapping(signal_raw, f"assets[{symbol}].signal")
    engine = str(signal_raw.get("engine", "cycle_driven")).strip()
    if engine not in ("event_driven", "cycle_driven"):
        raise SettingsError(
            "signal.engine must be 'event_driven' or 'cycle_driven'"
        )
    calibration_path = str(signal_raw.get("calibration_path", "")).strip()
    if not calibration_path:
        raise SettingsError("signal.calibration_path is required")

    return LaneSettings(
        asset=AssetSettings(
            active_id=active_id,
            symbol=symbol,
            display_name=str(asset_raw.get("display_name", "")),
            stake=stake,
            payout=payout,
            schedule=schedule,
        ),
        signal=SignalSettings(
            engine=engine,
            calibration_path=storage_path_like(calibration_path, root),
        ),
    )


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
    if schema_version not in (3, 4):
        raise SettingsError("settings.schema_version must be 3 or 4")
    mode = str(payload.get("mode", "")).strip()
    if mode not in ("paper", "demo", "live"):
        raise SettingsError(
            "settings.mode must be 'paper', 'demo', or 'live'"
        )

    # ``signal`` at the top level is the default for every lane; a lane may
    # override it so five assets can run different engines or packages.
    signal_raw = _mapping(payload.get("signal") or {}, "signal")
    assets_raw = payload.get("assets")
    if assets_raw is None:
        lanes = [
            _lane_settings(_mapping(payload.get("asset"), "asset"), signal_raw, root)
        ]
    else:
        if payload.get("asset") is not None:
            raise SettingsError(
                "settings.asset and settings.assets are mutually exclusive; "
                "list every traded asset under 'assets'"
            )
        if not isinstance(assets_raw, list) or not assets_raw:
            raise SettingsError("settings.assets must be a non-empty list")
        lanes = [
            _lane_settings(_mapping(entry, "assets[]"), signal_raw, root)
            for entry in assets_raw
        ]

    primary = lanes[0]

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
    if max_open_trades < 1:
        raise SettingsError("execution.max_open_trades must be at least 1")
    if max_open_trades > len(lanes):
        raise SettingsError(
            f"execution.max_open_trades is {max_open_trades} but only "
            f"{len(lanes)} lane(s) are configured; one position per lane"
        )
    try:
        max_per_asset = int(execution_raw.get("max_open_trades_per_asset", 1))
    except (TypeError, ValueError) as exc:
        raise SettingsError(
            "execution.max_open_trades_per_asset must be an integer"
        ) from exc
    if max_per_asset < 1:
        raise SettingsError("execution.max_open_trades_per_asset must be at least 1")
    if max_per_asset > max_open_trades:
        raise SettingsError(
            "execution.max_open_trades_per_asset cannot exceed "
            "execution.max_open_trades"
        )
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
        schema_version=int(schema_version),
        mode=mode,
        asset=primary.asset,
        signal=primary.signal,
        lanes=tuple(lanes),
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
            max_open_trades_per_asset=max_per_asset,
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
