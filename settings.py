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
from dataclasses import asdict, dataclass, field, replace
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
class MartingaleSettings:
    """Payout-aware recovery ladder configuration (disabled by default)."""

    enabled: bool = False
    payout_rate: float = 0.86
    max_level: int = 3
    amounts: Tuple[float, ...] = ()
    on_bust: str = "reset"
    halt_scope: str = "lane"

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("martingale.enabled must be a boolean")
        try:
            payout = float(self.payout_rate)
        except (TypeError, ValueError) as exc:
            raise ValueError("martingale.payout_rate must be numeric") from exc
        if not 0.0 < payout < 1.0:
            raise ValueError("martingale.payout_rate must be between 0 and 1")
        if isinstance(self.max_level, bool) or not isinstance(self.max_level, int):
            raise ValueError("martingale.max_level must be an integer")
        if self.max_level < 1:
            raise ValueError("martingale.max_level must be >= 1")
        on_bust = str(self.on_bust).strip().lower()
        if on_bust not in ("halt", "reset"):
            raise ValueError("martingale.on_bust must be 'halt' or 'reset'")
        object.__setattr__(self, "on_bust", on_bust)
        halt_scope = str(self.halt_scope).strip().lower()
        if halt_scope not in ("lane", "account"):
            raise ValueError("martingale.halt_scope must be 'lane' or 'account'")
        object.__setattr__(self, "halt_scope", halt_scope)
        values: list[float] = []
        for index, raw in enumerate(self.amounts, start=1):
            if isinstance(raw, bool):
                raise ValueError(f"martingale.amounts level_{index} must be numeric")
            try:
                value = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"martingale.amounts level_{index} must be numeric"
                ) from exc
            if value <= 0:
                raise ValueError(f"martingale.amounts level_{index} must be positive")
            values.append(value)
        if values:
            if len(values) != self.max_level:
                raise ValueError(
                    "martingale.amounts must define every level from level_1 "
                    f"through level_{self.max_level}"
                )
            for previous, current in zip(values, values[1:]):
                if current <= previous:
                    raise ValueError("martingale.amounts must be strictly increasing")
        if self.enabled and not values:
            raise ValueError("martingale is enabled but amounts are not configured")
        object.__setattr__(self, "amounts", tuple(values))

    def amount_map(self) -> Dict[str, float]:
        return {
            f"level_{index}": float(value)
            for index, value in enumerate(self.amounts, start=1)
        }


@dataclass(frozen=True)
class DynamicStakeSettings:
    """Conviction-scaled stake policy (disabled by default; base is the floor)."""

    enabled: bool = False
    max_multiplier: float = 2.0
    max_stake: Optional[float] = None
    max_stake_pct_balance: float = 0.0
    stake_step: float = 0.01

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("dynamic_stake.enabled must be a boolean")
        try:
            multiplier = float(self.max_multiplier)
        except (TypeError, ValueError) as exc:
            raise ValueError("dynamic_stake.max_multiplier must be numeric") from exc
        if multiplier < 1.0:
            raise ValueError("dynamic_stake.max_multiplier must be >= 1.0")
        object.__setattr__(self, "max_multiplier", multiplier)
        if self.max_stake is not None:
            try:
                max_stake = float(self.max_stake)
            except (TypeError, ValueError) as exc:
                raise ValueError("dynamic_stake.max_stake must be numeric") from exc
            if max_stake <= 0:
                raise ValueError("dynamic_stake.max_stake must be positive")
            object.__setattr__(self, "max_stake", max_stake)
        try:
            percentage = float(self.max_stake_pct_balance)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "dynamic_stake.max_stake_pct_balance must be numeric"
            ) from exc
        if not 0.0 <= percentage <= 1.0:
            raise ValueError(
                "dynamic_stake.max_stake_pct_balance must be between 0 and 1"
            )
        object.__setattr__(self, "max_stake_pct_balance", percentage)
        try:
            step = float(self.stake_step)
        except (TypeError, ValueError) as exc:
            raise ValueError("dynamic_stake.stake_step must be numeric") from exc
        if step <= 0:
            raise ValueError("dynamic_stake.stake_step must be positive")
        object.__setattr__(self, "stake_step", step)


@dataclass(frozen=True)
class PlaybookSettings:
    """Static matcher configuration snapshotted at run start."""

    enabled: bool = False
    version: str = "v1"
    mode: str = "off"
    policy_path: Path = Path("config/playbooks/matcher-policy.json")
    scorecard_path: Optional[Path] = None
    allow_statuses: Tuple[str, ...] = ("validated",)

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("playbook.enabled must be a boolean")
        mode = str(self.mode or "off").strip().lower()
        if mode not in ("off", "shadow", "enforce"):
            raise ValueError("playbook.mode must be 'off', 'shadow', or 'enforce'")
        if self.enabled and mode == "off":
            raise ValueError("playbook.enabled requires mode 'shadow' or 'enforce'")
        if not self.enabled:
            mode = "off"
        object.__setattr__(self, "mode", mode)
        version = str(self.version or "").strip()
        if not version:
            raise ValueError("playbook.version is required")
        object.__setattr__(self, "version", version)
        statuses = tuple(str(item).strip().lower() for item in self.allow_statuses)
        if not statuses or any(
            item not in ("validated", "watch", "excluded") for item in statuses
        ):
            raise ValueError(
                "playbook.allow_statuses must contain validated/watch/excluded"
            )
        object.__setattr__(self, "allow_statuses", statuses)
        if self.scorecard_path is not None:
            object.__setattr__(self, "scorecard_path", Path(self.scorecard_path))


@dataclass(frozen=True)
class ManualSettings:
    """Preloaded manual calibration profiles and deterministic selector."""

    enabled: bool = False
    profiles_path: Path = Path("config/manual_profiles.json")
    active_profile: Optional[str] = None
    auto_route: bool = False
    hysteresis_seconds: float = 300.0

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("manual.enabled must be a boolean")
        if not isinstance(self.auto_route, bool):
            raise ValueError("manual.auto_route must be a boolean")
        path = Path(self.profiles_path)
        if not str(path).strip():
            raise ValueError("manual.profiles_path is required")
        object.__setattr__(self, "profiles_path", path)
        if self.active_profile is not None:
            value = str(self.active_profile).strip()
            object.__setattr__(self, "active_profile", value or None)
        try:
            hysteresis = float(self.hysteresis_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("manual.hysteresis_seconds must be numeric") from exc
        if hysteresis < 0:
            raise ValueError("manual.hysteresis_seconds must be non-negative")
        object.__setattr__(self, "hysteresis_seconds", hysteresis)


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
    #: Optional demo-balance pin; when None the first type-4 balance is used.
    demo_balance_id: Optional[int] = None
    #: Demo-order journal; defaults to data/trade/orders.jsonl.
    demo_journal_path: Optional[Path] = None
    #: Concurrent positions allowed on any single asset.
    max_open_trades_per_asset: int = 1
    #: Optional payout-aware recovery ladder; disabled keeps fixed stake.
    martingale: MartingaleSettings = field(default_factory=MartingaleSettings)
    #: Optional conviction-scaled stake; mutually exclusive with martingale.
    dynamic_stake: DynamicStakeSettings = field(
        default_factory=DynamicStakeSettings
    )
    #: Emit and journal signals without placing paper/demo/live orders.
    signal_only: bool = False

    @property
    def stake_mode(self) -> str:
        if self.dynamic_stake.enabled:
            return "dynamic"
        if self.martingale.enabled:
            return "martingale"
        return "fixed"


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
    decision_root: Path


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
    #: Static matcher configuration; snapshotted at run start.
    playbook: PlaybookSettings = field(default_factory=PlaybookSettings)
    #: Preloaded manual calibration profiles; static snapshot for the run.
    manual: ManualSettings = field(default_factory=ManualSettings)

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
        if self.execution.dynamic_stake.enabled and not (
            self.playbook.enabled and self.playbook.mode in ("shadow", "enforce")
        ):
            raise SettingsError(
                "execution.dynamic_stake requires playbook.enabled with "
                "playbook.mode 'shadow' or 'enforce'"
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
            "demo_journal_path",
        ):
            value = payload["execution"].get(key)
            if value is not None:
                payload["execution"][key] = str(value)
        for key, value in payload["storage"].items():
            payload["storage"][key] = str(value)
        playbook = payload.get("playbook")
        if isinstance(playbook, dict):
            for key in ("policy_path", "scorecard_path"):
                value = playbook.get(key)
                if value is not None:
                    playbook[key] = str(value)
        manual = payload.get("manual")
        if isinstance(manual, dict):
            value = manual.get("profiles_path")
            if value is not None:
                manual["profiles_path"] = str(value)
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
    demo_balance_raw = execution_raw.get("demo_balance_id")
    if demo_balance_raw is None:
        demo_balance_id = None
    else:
        try:
            demo_balance_id = int(demo_balance_raw)
        except (TypeError, ValueError) as exc:
            raise SettingsError(
                "execution.demo_balance_id must be an integer"
            ) from exc
        if demo_balance_id <= 0:
            raise SettingsError("execution.demo_balance_id must be positive")
    live_journal_value = str(
        execution_raw.get("live_journal_path", "data/trade/live-orders.jsonl")
    ).strip()
    demo_journal_value = str(
        execution_raw.get("demo_journal_path", "data/trade/orders.jsonl")
    ).strip()
    if not demo_journal_value:
        raise SettingsError("execution.demo_journal_path is required")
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
    martingale = _parse_martingale(execution_raw.get("martingale"))
    dynamic_stake = _parse_dynamic_stake(execution_raw.get("dynamic_stake"))
    signal_only = execution_raw.get("signal_only", False)
    if not isinstance(signal_only, bool):
        raise SettingsError("execution.signal_only must be a boolean")
    if martingale.enabled and dynamic_stake.enabled:
        raise SettingsError(
            "execution.martingale and execution.dynamic_stake are mutually "
            "exclusive; enable at most one stake mode"
        )
    if dynamic_stake.enabled and dynamic_stake.max_stake is not None:
        if float(dynamic_stake.max_stake) + 1e-9 < float(stake):
            raise SettingsError(
                "execution.dynamic_stake.max_stake must be at least execution.stake"
            )
    if martingale.amounts:
        if abs(float(martingale.amounts[0]) - float(stake)) > 1e-9:
            raise SettingsError(
                "execution.martingale.amounts.level_1 must equal execution.stake"
            )
    if martingale.enabled:
        payout_cap = float(min_payout) / 100.0
        if payout is not None:
            payout_cap = min(payout_cap, float(payout))
        if float(martingale.payout_rate) > payout_cap + 1e-9:
            raise SettingsError(
                "execution.martingale.payout_rate must not exceed the effective "
                f"payout floor ({payout_cap:.4f})"
            )
        for lane in lanes:
            lane_stake = (
                float(lane.asset.stake)
                if lane.asset.stake is not None
                else float(stake)
            )
            if abs(lane_stake - float(martingale.amounts[0])) > 1e-9:
                raise SettingsError(
                    "execution.martingale is enabled but lane "
                    f"{lane.symbol!r} stake {lane_stake:g} differs from "
                    f"level_1 {float(martingale.amounts[0]):g}"
                )

    playbook = _parse_playbook(payload.get("playbook"), root)
    manual = _parse_manual(payload.get("manual"), root)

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
            demo_balance_id=demo_balance_id,
            demo_journal_path=storage_path_like(demo_journal_value, root),
            max_open_trades_per_asset=max_per_asset,
            martingale=martingale,
            dynamic_stake=dynamic_stake,
            signal_only=signal_only,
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
            decision_root=storage_path("decision_root", "data/decisions"),
        ),
        telemetry=TelemetrySettings(heartbeat_seconds=heartbeat),
        reporting=ReportingSettings(
            enabled=bool(enabled),
            markdown=bool(markdown),
            html=bool(html),
        ),
        repo_root=root,
        source_path=source_path,
        playbook=playbook,
        manual=manual,
    )


def _parse_martingale(raw: Any) -> MartingaleSettings:
    if raw is None:
        return MartingaleSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError("execution.martingale must be an object")
    allowed = {
        "enabled",
        "payout_rate",
        "max_level",
        "amounts",
        "on_bust",
        "halt_scope",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(
            f"unknown execution.martingale keys: {sorted(unknown)}"
        )
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError("execution.martingale.enabled must be a boolean")
    try:
        payout_rate = float(raw.get("payout_rate", 0.86))
    except (TypeError, ValueError) as exc:
        raise SettingsError("execution.martingale.payout_rate must be numeric") from exc
    max_level_raw = raw.get("max_level", 3)
    if isinstance(max_level_raw, bool):
        raise SettingsError("execution.martingale.max_level must be an integer")
    if isinstance(max_level_raw, float) and not float(max_level_raw).is_integer():
        raise SettingsError("execution.martingale.max_level must be an integer")
    try:
        max_level = int(max_level_raw)
    except (TypeError, ValueError) as exc:
        raise SettingsError("execution.martingale.max_level must be an integer") from exc
    amounts_raw = raw.get("amounts")
    values: list[float] = []
    if amounts_raw is not None:
        if isinstance(amounts_raw, Mapping):
            keyed: list[tuple[int, float]] = []
            for key, value in amounts_raw.items():
                text = str(key)
                if not text.startswith("level_"):
                    raise SettingsError(
                        "execution.martingale.amounts keys must be level_1..level_N"
                    )
                try:
                    level = int(text[6:])
                except ValueError as exc:
                    raise SettingsError(
                        "execution.martingale.amounts keys must be level_1..level_N"
                    ) from exc
                if level < 1:
                    raise SettingsError("execution.martingale.amounts levels start at 1")
                if isinstance(value, bool):
                    raise SettingsError(
                        f"execution.martingale.amounts.{text} must be numeric"
                    )
                try:
                    keyed.append((level, float(value)))
                except (TypeError, ValueError) as exc:
                    raise SettingsError(
                        f"execution.martingale.amounts.{text} must be numeric"
                    ) from exc
            keyed.sort(key=lambda item: item[0])
            levels = [level for level, _ in keyed]
            if levels != list(range(1, len(keyed) + 1)):
                raise SettingsError(
                    "execution.martingale.amounts levels must be contiguous "
                    "from level_1"
                )
            values = [value for _, value in keyed]
        elif isinstance(amounts_raw, (list, tuple)):
            for value in amounts_raw:
                if isinstance(value, bool):
                    raise SettingsError("execution.martingale.amounts must be numeric")
                try:
                    values.append(float(value))
                except (TypeError, ValueError) as exc:
                    raise SettingsError(
                        "execution.martingale.amounts must be numeric"
                    ) from exc
        else:
            raise SettingsError(
                "execution.martingale.amounts must be an object or list"
            )
    try:
        return MartingaleSettings(
            enabled=enabled,
            payout_rate=payout_rate,
            max_level=max_level,
            amounts=tuple(values),
            on_bust=str(raw.get("on_bust", "reset")),
            halt_scope=str(raw.get("halt_scope", "lane")),
        )
    except ValueError as exc:
        raise SettingsError(f"execution.martingale: {exc}") from exc


def _parse_dynamic_stake(raw: Any) -> DynamicStakeSettings:
    if raw is None:
        return DynamicStakeSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError("execution.dynamic_stake must be an object")
    allowed = {
        "enabled",
        "max_multiplier",
        "max_stake",
        "max_stake_pct_balance",
        "stake_step",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(
            f"unknown execution.dynamic_stake keys: {sorted(unknown)}"
        )
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError("execution.dynamic_stake.enabled must be a boolean")
    try:
        return DynamicStakeSettings(
            enabled=enabled,
            max_multiplier=float(raw.get("max_multiplier", 2.0)),
            max_stake=(
                None
                if raw.get("max_stake") is None
                else float(raw.get("max_stake"))
            ),
            max_stake_pct_balance=float(
                raw.get("max_stake_pct_balance", 0.0)
            ),
            stake_step=float(raw.get("stake_step", 0.01)),
        )
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"execution.dynamic_stake: {exc}") from exc


def _parse_playbook(raw: Any, root: Path) -> PlaybookSettings:
    if raw is None:
        return PlaybookSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError("playbook must be an object")
    allowed = {
        "enabled",
        "version",
        "mode",
        "policy_path",
        "scorecard_path",
        "allow_statuses",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(f"unknown playbook keys: {sorted(unknown)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError("playbook.enabled must be a boolean")
    mode = str(raw.get("mode", "shadow" if enabled else "off")).strip().lower()
    version = str(raw.get("version", "v1")).strip()
    policy_value = str(
        raw.get("policy_path", "config/playbooks/matcher-policy.json")
    ).strip()
    if not policy_value:
        raise SettingsError("playbook.policy_path is required")
    scorecard_raw = raw.get("scorecard_path")
    scorecard_value = None
    if scorecard_raw is not None:
        scorecard_value = str(scorecard_raw).strip()
        if not scorecard_value:
            raise SettingsError("playbook.scorecard_path must be non-empty")
    statuses_raw = raw.get("allow_statuses", ["validated"])
    if isinstance(statuses_raw, str) or not isinstance(statuses_raw, (list, tuple)):
        raise SettingsError("playbook.allow_statuses must be a list")
    try:
        return PlaybookSettings(
            enabled=enabled,
            version=version,
            mode=mode,
            policy_path=storage_path_like(policy_value, root),
            scorecard_path=(
                None
                if scorecard_value is None
                else storage_path_like(scorecard_value, root)
            ),
            allow_statuses=tuple(str(item) for item in statuses_raw),
        )
    except ValueError as exc:
        raise SettingsError(f"playbook: {exc}") from exc


def _parse_manual(raw: Any, root: Path) -> ManualSettings:
    if raw is None:
        return ManualSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError("manual must be an object")
    allowed = {
        "enabled",
        "profiles_path",
        "active_profile",
        "auto_route",
        "hysteresis_seconds",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(f"unknown manual keys: {sorted(unknown)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError("manual.enabled must be a boolean")
    profiles_value = str(raw.get("profiles_path", "config/manual_profiles.json")).strip()
    if not profiles_value:
        raise SettingsError("manual.profiles_path is required")
    try:
        return ManualSettings(
            enabled=enabled,
            profiles_path=storage_path_like(profiles_value, root),
            active_profile=raw.get("active_profile"),
            auto_route=raw.get("auto_route", False),
            hysteresis_seconds=float(raw.get("hysteresis_seconds", 300.0)),
        )
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"manual: {exc}") from exc


def storage_path_like(value: str, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path
