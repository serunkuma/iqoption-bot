"""Typed IQ Option settings (schema 5: accounts + signal sets).

One tracked ``settings.json`` describes the whole repository:

- ``lanes``: the traded assets (identity, tick sizes, weekly schedule). The same
  lanes are used by every account.
- ``signal_sets``: named signal-engine configurations. A trained set lists the
  package manifest per lane; a manual set points at the manual profile
  registry.
- ``accounts``: named trading environments. The account name is the runner
  command (``runner.py demo``, ``runner.py live1``); it selects the account
  kind, pinned balance id, bridge port, signal set, stake/risk mode, and
  broker order journal / day ledger.

Resolving an account produces the existing single-run ``Settings`` view:
``mode`` (paper/demo/live), ``lanes`` with their calibration, ``execution``
with account risk, and ``bridge`` with the account port. ``load_settings``
resolves the explicit ``account`` argument; tools that do not need an account
default to the first declared account.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from engines.market.schedule import TradingSchedule


class SettingsError(ValueError):
    """Raised when settings are missing or unsafe for the selected mode."""


@dataclass(frozen=True)
class AssetSettings:
    active_id: Optional[Any]
    symbol: str
    display_name: str = ""
    #: Optional per-asset stake override; retained for compatibility only.
    stake: Optional[float] = None
    #: Optional per-asset payout for paper settlement; ``None`` uses
    #: ``execution.payout``.
    payout: Optional[float] = None
    #: Optional weekly market-hours schedule (UTC offset + per-day windows).
    schedule: Optional[TradingSchedule] = None
    #: Smallest positive price step measured from the lane's tick store.
    min_tick_size: Optional[float] = None
    #: Display/score scale for the lane (a round multiple of min_tick_size).
    pip_size: Optional[float] = None


@dataclass(frozen=True)
class SignalSettings:
    engine: str
    calibration_path: Optional[Path] = None
    #: manual | trained | rule (empty when a legacy file decides)
    mode: str = "manual"
    payout_floor: float = 0.86
    reentry_chain: Optional[str] = None
    signal_cooldown_seconds: Optional[float] = None
    trained_manifest: Optional[Path] = None
    manual_profiles_path: Optional[Path] = None
    manual_scoring_path: Optional[Path] = None
    signal_set: str = ""


@dataclass(frozen=True)
class LaneSettings:
    """One asset and the resolved signal configuration that trades it.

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
    """Static matcher configuration snapshotted at run start (global)."""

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
    profiles_path: Path = Path("config/manual/profiles.json")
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
class SignalSetSettings:
    """Named signal configuration resolvable per lane."""

    name: str
    engine: str
    mode: str
    payout_floor: float = 0.86
    reentry_chain: Optional[str] = None
    signal_cooldown_seconds: Optional[float] = None
    packages: Mapping[str, Path] = field(default_factory=dict)
    calibration_path: Optional[Path] = None
    profiles_path: Optional[Path] = None
    scoring_path: Optional[Path] = None
    active_profile: Optional[str] = None
    auto_route: Optional[bool] = None
    hysteresis_seconds: Optional[float] = None


@dataclass(frozen=True)
class AccountSettings:
    """One named trading environment (demo or live account)."""

    name: str
    kind: str
    balance_id: int
    bridge_port: int
    signal_set: str
    stake: float
    stake_mode: str
    max_open_trades: int
    max_open_trades_per_asset: int
    journal_path: Path
    day_ledger_root: Path
    kill_switch_path: Optional[Path] = None
    martingale: MartingaleSettings = field(default_factory=MartingaleSettings)
    dynamic_stake: DynamicStakeSettings = field(
        default_factory=DynamicStakeSettings
    )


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
    #: Resolved account and signal-set metadata.
    account_name: str = ""
    account_kind: str = ""
    signal_set_name: str = ""
    global_kill_switch_path: Optional[Path] = None
    signal_sets: Mapping[str, SignalSetSettings] = field(default_factory=dict)
    accounts: Mapping[str, AccountSettings] = field(default_factory=dict)
    #: Files hashed into settings.settings_hash() besides the source document.
    calibration_files: Tuple[Path, ...] = ()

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

    def account(self, name: str) -> AccountSettings:
        try:
            return self.accounts[name]
        except KeyError as exc:
            known = ", ".join(sorted(self.accounts)) or "none"
            raise SettingsError(
                f"unknown account {name!r}; known accounts: {known}"
            ) from exc

    def with_lane(self, symbol: str) -> "Settings":
        """This document viewed as one lane.

        Every engine reads ``settings.asset`` and ``settings.signal``, so a
        per-lane view is enough to run the existing single-asset code once per
        lane. Account-level sections are shared unchanged.
        """

        lane = self.lane(symbol)
        return replace(
            self,
            asset=lane.asset,
            signal=lane.signal,
        )

    def validate_for_mode(self) -> None:
        if not self.lanes:
            raise SettingsError("settings must define at least one asset lane")
        seen_symbols: set[str] = set()
        seen_ids: set[str] = set()
        for lane in self.lanes:
            if not lane.asset.symbol:
                raise SettingsError("every lane requires symbol")
            if lane.asset.symbol in seen_symbols:
                raise SettingsError(
                    f"lane symbol {lane.asset.symbol!r} is configured twice; "
                    "one lane per asset"
                )
            seen_symbols.add(lane.asset.symbol)
            if lane.asset.active_id is not None:
                key = str(lane.asset.active_id)
                if key in seen_ids:
                    raise SettingsError(
                        f"lane active_id {key} is configured twice; one lane "
                        "per asset"
                    )
                seen_ids.add(key)
            signal = lane.signal
            if signal.mode == "trained":
                if signal.calibration_path is not None:
                    calibration = self.resolve(signal.calibration_path)
                    if not calibration.is_file():
                        raise SettingsError(
                            f"trained calibration is missing for "
                            f"{lane.asset.symbol}: {calibration}"
                        )
                elif signal.trained_manifest is None:
                    raise SettingsError(
                        f"signal set defines no trained package for "
                        f"{lane.asset.symbol}"
                    )
                else:
                    manifest = self.resolve(signal.trained_manifest)
                    if not manifest.is_file():
                        raise SettingsError(
                            f"trained package manifest is missing for "
                            f"{lane.asset.symbol}: {manifest}"
                        )
            elif signal.mode == "manual":
                if signal.manual_profiles_path is not None:
                    profiles = self.resolve(signal.manual_profiles_path)
                    if not profiles.is_file():
                        raise SettingsError(
                            f"manual profiles registry is missing: {profiles}"
                        )
                if signal.calibration_path is not None:
                    calibration = self.resolve(signal.calibration_path)
                    if not calibration.is_file():
                        raise SettingsError(
                            f"signal calibration is missing for "
                            f"{lane.asset.symbol}: {calibration}"
                        )
            elif signal.calibration_path is not None:
                calibration = self.resolve(signal.calibration_path)
                if not calibration.is_file():
                    raise SettingsError(
                        f"signal.calibration_path is missing for "
                        f"{lane.asset.symbol}: {calibration}"
                    )
        if self.execution.dynamic_stake.enabled and not (
            self.playbook.enabled and self.playbook.mode in ("shadow", "enforce")
        ):
            raise SettingsError(
                "dynamic_stake requires playbook.enabled with playbook.mode "
                "'shadow' or 'enforce'"
            )
        if self.execution.martingale.enabled and self.execution.dynamic_stake.enabled:
            raise SettingsError(
                "martingale and dynamic_stake are mutually exclusive; enable "
                "at most one stake mode"
            )
        if self.mode == "paper":
            if self.execution.payout is None:
                raise SettingsError(
                    "execution.payout is required for paper settlement; set the "
                    "current payout in settings.json"
                )
        elif self.mode == "demo":
            if not self.execution.demo_only:
                raise SettingsError("demo_only must be true for a demo account")
            if not 1 <= self.execution.min_payout < 100:
                raise SettingsError("execution.min_payout must be a percent")
        elif self.mode == "live":
            if self.execution.demo_only:
                raise SettingsError("demo_only must be false for a live account")
            if self.execution.live_balance_id is None:
                raise SettingsError(
                    "a live account requires balance_id; real orders must name "
                    "the exact balance"
                )
            if self.execution.stake <= 0:
                raise SettingsError("account stake must be positive")
            if not 1 <= self.execution.min_payout < 100:
                raise SettingsError("execution.min_payout must be a percent")
            if not str(self.execution.kill_switch_path):
                raise SettingsError("execution.kill_switch_path is required in live mode")

    def validate_for_paper(self) -> None:
        """Backwards-compatible alias; validates the configured mode."""

        self.validate_for_mode()

    def settings_hash(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.source_path.read_bytes())
        for extra in self.calibration_files:
            path = self.resolve(extra)
            if path.is_file():
                digest.update(path.read_bytes())
        return digest.hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = _jsonable(asdict(self))
        payload["repo_root"] = str(self.repo_root)
        payload["source_path"] = str(self.source_path)
        return payload


def _jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SettingsError(f"{label} must be an object")
    return value


def _positive_float(value: Any, label: str, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool):
        raise SettingsError(f"{label} must be numeric")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{label} must be numeric") from exc
    if parsed < 0 or (parsed == 0 and not allow_zero):
        raise SettingsError(f"{label} must be positive")
    return parsed


def _lane_settings(lane_raw: Mapping[str, Any], root: Path) -> LaneSettings:
    """One global lane: asset identity, tick sizes, and market schedule."""

    symbol = str(lane_raw.get("symbol", "")).strip()
    if not symbol:
        raise SettingsError("lane.symbol is required")
    known = {
        "symbol",
        "active_id",
        "display_name",
        "min_tick_size",
        "pip_size",
        "schedule",
    }
    unknown = set(lane_raw) - known
    if unknown:
        raise SettingsError(f"unknown lane keys for {symbol!r}: {sorted(unknown)}")
    active_id = lane_raw.get("active_id")
    if active_id is not None and not isinstance(active_id, (str, int)):
        raise SettingsError("lane.active_id must be a string, integer, or null")
    min_tick_raw = lane_raw.get("min_tick_size")
    min_tick_size = (
        None
        if min_tick_raw is None
        else _positive_float(min_tick_raw, f"lane[{symbol}].min_tick_size")
    )
    pip_raw = lane_raw.get("pip_size")
    pip_size = (
        None
        if pip_raw is None
        else _positive_float(pip_raw, f"lane[{symbol}].pip_size")
    )
    schedule_raw = lane_raw.get("schedule")
    schedule = None
    if schedule_raw is not None:
        try:
            schedule = TradingSchedule.from_mapping(
                _mapping(schedule_raw, f"lane[{symbol}].schedule")
            )
        except ValueError as exc:
            raise SettingsError(f"lane[{symbol}].schedule: {exc}") from exc
    return LaneSettings(
        asset=AssetSettings(
            active_id=active_id,
            symbol=symbol,
            display_name=str(lane_raw.get("display_name", "")),
            schedule=schedule,
            min_tick_size=min_tick_size,
            pip_size=pip_size,
        ),
        signal=SignalSettings(engine="event_driven"),
    )


def _parse_signal_set(
    name: str,
    raw: Any,
    root: Path,
    lane_symbols: Tuple[str, ...],
) -> SignalSetSettings:
    if not isinstance(raw, Mapping):
        raise SettingsError(f"signal_sets.{name} must be an object")
    allowed = {
        "engine",
        "mode",
        "payout_floor",
        "reentry_chain",
        "signal_cooldown_seconds",
        "packages",
        "calibration_path",
        "profiles_path",
        "scoring_path",
        "active_profile",
        "auto_route",
        "hysteresis_seconds",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(
            f"unknown signal_sets.{name} keys: {sorted(unknown)}"
        )
    engine = str(raw.get("engine", "event_driven")).strip()
    if engine not in ("event_driven", "cycle_driven"):
        raise SettingsError(
            "signal_sets.engine must be 'event_driven' or 'cycle_driven'"
        )
    mode = str(raw.get("mode", "manual")).strip()
    if mode not in ("manual", "trained", "rule"):
        raise SettingsError(
            "signal_sets.mode must be 'manual', 'trained', or 'rule'"
        )
    payout_floor = _positive_float(
        raw.get("payout_floor", 0.86), f"signal_sets.{name}.payout_floor"
    )
    if not 0.0 < payout_floor < 1.0:
        raise SettingsError(
            f"signal_sets.{name}.payout_floor must be between 0 and 1"
        )
    reentry_chain_raw = raw.get("reentry_chain")
    reentry_chain = (
        None if reentry_chain_raw is None else str(reentry_chain_raw).strip() or None
    )
    cooldown_raw = raw.get("signal_cooldown_seconds")
    cooldown = (
        None
        if cooldown_raw is None
        else _positive_float(
            cooldown_raw,
            f"signal_sets.{name}.signal_cooldown_seconds",
            allow_zero=True,
        )
    )
    packages_raw = raw.get("packages")
    packages: dict[str, Path] = {}
    if packages_raw is not None:
        packages_map = _mapping(packages_raw, f"signal_sets.{name}.packages")
        for symbol, value in packages_map.items():
            text = str(value or "").strip()
            if not text:
                raise SettingsError(
                    f"signal_sets.{name}.packages.{symbol} must be a manifest path"
                )
            packages[str(symbol)] = storage_path_like(text, root)
    cal_raw = raw.get("calibration_path")
    calibration_path = (
        None
        if cal_raw is None or not str(cal_raw).strip()
        else storage_path_like(str(cal_raw).strip(), root)
    )
    if mode == "trained" and engine == "event_driven" and calibration_path is None:
        missing = [symbol for symbol in lane_symbols if symbol not in packages]
        if missing:
            raise SettingsError(
                f"trained signal set {name!r} is missing package manifests for: "
                f"{', '.join(missing)}"
            )
    profiles_raw = raw.get("profiles_path")
    profiles_path = (
        None
        if profiles_raw is None or not str(profiles_raw).strip()
        else storage_path_like(str(profiles_raw).strip(), root)
    )
    scoring_raw = raw.get("scoring_path")
    scoring_path = (
        None
        if scoring_raw is None or not str(scoring_raw).strip()
        else storage_path_like(str(scoring_raw).strip(), root)
    )
    if (
        mode == "manual"
        and engine == "event_driven"
        and profiles_path is None
        and calibration_path is None
    ):
        raise SettingsError(
            f"manual signal set {name!r} requires profiles_path or calibration_path"
        )
    if (
        mode == "trained"
        and engine == "event_driven"
        and calibration_path is None
        and not packages
    ):
        raise SettingsError(
            f"trained signal set {name!r} requires packages"
        )
    active = raw.get("active_profile")
    auto_route_raw = raw.get("auto_route")
    auto_route = None if auto_route_raw is None else bool(auto_route_raw)
    hysteresis_raw = raw.get("hysteresis_seconds")
    hysteresis = (
        None
        if hysteresis_raw is None
        else float(hysteresis_raw)
    )
    return SignalSetSettings(
        name=name,
        engine=engine,
        mode=mode,
        payout_floor=payout_floor,
        reentry_chain=reentry_chain,
        signal_cooldown_seconds=cooldown,
        packages=packages,
        calibration_path=calibration_path,
        profiles_path=profiles_path,
        scoring_path=scoring_path,
        active_profile=(str(active).strip() if active else None),
        auto_route=auto_route,
        hysteresis_seconds=hysteresis,
    )


def _parse_martingale(raw: Any, label: str = "account") -> MartingaleSettings:
    if raw is None:
        return MartingaleSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError(f"{label}.martingale must be an object")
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
        raise SettingsError(f"unknown {label}.martingale keys: {sorted(unknown)}")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError(f"{label}.martingale.enabled must be a boolean")
    try:
        payout_rate = float(raw.get("payout_rate", 0.86))
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{label}.martingale.payout_rate must be numeric") from exc
    max_level_raw = raw.get("max_level", 3)
    if isinstance(max_level_raw, bool):
        raise SettingsError(f"{label}.martingale.max_level must be an integer")
    if isinstance(max_level_raw, float) and not float(max_level_raw).is_integer():
        raise SettingsError(f"{label}.martingale.max_level must be an integer")
    try:
        max_level = int(max_level_raw)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{label}.martingale.max_level must be an integer") from exc
    amounts_raw = raw.get("amounts")
    values: list[float] = []
    if amounts_raw is not None:
        if isinstance(amounts_raw, Mapping):
            keyed: list[tuple[int, float]] = []
            for key, value in amounts_raw.items():
                text = str(key)
                if not text.startswith("level_"):
                    raise SettingsError(
                        f"{label}.martingale.amounts keys must be level_1..level_N"
                    )
                try:
                    level = int(text[6:])
                except ValueError as exc:
                    raise SettingsError(
                        f"{label}.martingale.amounts keys must be level_1..level_N"
                    ) from exc
                if level < 1:
                    raise SettingsError(
                        f"{label}.martingale.amounts levels start at 1"
                    )
                if isinstance(value, bool):
                    raise SettingsError(
                        f"{label}.martingale.amounts.{text} must be numeric"
                    )
                try:
                    keyed.append((level, float(value)))
                except (TypeError, ValueError) as exc:
                    raise SettingsError(
                        f"{label}.martingale.amounts.{text} must be numeric"
                    ) from exc
            keyed.sort(key=lambda item: item[0])
            levels = [level for level, _ in keyed]
            if levels != list(range(1, len(keyed) + 1)):
                raise SettingsError(
                    f"{label}.martingale.amounts levels must be contiguous "
                    "from level_1"
                )
            values = [value for _, value in keyed]
        elif isinstance(amounts_raw, (list, tuple)):
            for value in amounts_raw:
                if isinstance(value, bool):
                    raise SettingsError(
                        f"{label}.martingale.amounts must be numeric"
                    )
                try:
                    values.append(float(value))
                except (TypeError, ValueError) as exc:
                    raise SettingsError(
                        f"{label}.martingale.amounts must be numeric"
                    ) from exc
        else:
            raise SettingsError(
                f"{label}.martingale.amounts must be an object or list"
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
        raise SettingsError(f"{label}.martingale: {exc}") from exc


def _parse_dynamic_stake(raw: Any, label: str = "account") -> DynamicStakeSettings:
    if raw is None:
        return DynamicStakeSettings()
    if not isinstance(raw, Mapping):
        raise SettingsError(f"{label}.dynamic_stake must be an object")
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
            f"unknown {label}.dynamic_stake keys: {sorted(unknown)}"
        )
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise SettingsError(f"{label}.dynamic_stake.enabled must be a boolean")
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
        raise SettingsError(f"{label}.dynamic_stake: {exc}") from exc


def _parse_account(
    name: str,
    raw: Any,
    root: Path,
    signal_sets: Mapping[str, SignalSetSettings],
    *,
    payout: Optional[float],
    min_payout: int,
    global_kill_switch: Path,
) -> AccountSettings:
    if not isinstance(raw, Mapping):
        raise SettingsError(f"accounts.{name} must be an object")
    allowed = {
        "kind",
        "balance_id",
        "bridge_port",
        "signal_set",
        "stake",
        "stake_mode",
        "max_open_trades",
        "max_open_trades_per_asset",
        "journal_path",
        "day_ledger_root",
        "kill_switch_path",
        "martingale",
        "dynamic_stake",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise SettingsError(f"unknown accounts.{name} keys: {sorted(unknown)}")
    kind = str(raw.get("kind", "")).strip().lower()
    if kind not in ("demo", "live"):
        raise SettingsError(f"accounts.{name}.kind must be 'demo' or 'live'")
    balance_raw = raw.get("balance_id")
    if balance_raw is None:
        raise SettingsError(
            f"accounts.{name}.balance_id is required; every account pins the "
            "exact balance it trades"
        )
    if isinstance(balance_raw, bool):
        raise SettingsError(f"accounts.{name}.balance_id must be an integer")
    try:
        balance_id = int(balance_raw)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"accounts.{name}.balance_id must be an integer") from exc
    if balance_id <= 0:
        raise SettingsError(f"accounts.{name}.balance_id must be positive")
    try:
        port = int(raw.get("bridge_port", 0))
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"accounts.{name}.bridge_port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SettingsError(
            f"accounts.{name}.bridge_port must be between 1 and 65535"
        )
    signal_set = str(raw.get("signal_set", "")).strip()
    if not signal_set:
        raise SettingsError(f"accounts.{name}.signal_set is required")
    if signal_set not in signal_sets:
        raise SettingsError(
            f"accounts.{name}.signal_set {signal_set!r} is not in signal_sets"
        )
    stake = _positive_float(raw.get("stake"), f"accounts.{name}.stake")
    try:
        max_open = int(raw.get("max_open_trades", 1))
    except (TypeError, ValueError) as exc:
        raise SettingsError(
            f"accounts.{name}.max_open_trades must be an integer"
        ) from exc
    if max_open < 1:
        raise SettingsError(f"accounts.{name}.max_open_trades must be at least 1")
    try:
        max_per_asset = int(raw.get("max_open_trades_per_asset", 1))
    except (TypeError, ValueError) as exc:
        raise SettingsError(
            f"accounts.{name}.max_open_trades_per_asset must be an integer"
        ) from exc
    if max_per_asset < 1:
        raise SettingsError(
            f"accounts.{name}.max_open_trades_per_asset must be at least 1"
        )
    if max_per_asset > max_open:
        raise SettingsError(
            f"accounts.{name}.max_open_trades_per_asset cannot exceed "
            f"max_open_trades"
        )
    journal_value = str(
        raw.get("journal_path", f"data/trade/{name}-orders.jsonl")
    ).strip()
    if not journal_value:
        raise SettingsError(f"accounts.{name}.journal_path is required")
    ledger_value = str(
        raw.get("day_ledger_root", f"data/trade/{name}-ledger")
    ).strip()
    if not ledger_value:
        raise SettingsError(f"accounts.{name}.day_ledger_root is required")
    kill_raw = raw.get("kill_switch_path")
    kill_path = (
        storage_path_like(str(kill_raw).strip(), root)
        if kill_raw is not None and str(kill_raw).strip()
        else None
    )
    martingale = _parse_martingale(raw.get("martingale"), f"accounts.{name}")
    dynamic_stake = _parse_dynamic_stake(raw.get("dynamic_stake"), f"accounts.{name}")
    if martingale.enabled and dynamic_stake.enabled:
        raise SettingsError(
            f"accounts.{name}.martingale and accounts.{name}.dynamic_stake are "
            "mutually exclusive; enable at most one stake mode"
        )
    if dynamic_stake.enabled and dynamic_stake.max_stake is not None:
        if float(dynamic_stake.max_stake) + 1e-9 < float(stake):
            raise SettingsError(
                f"accounts.{name}.dynamic_stake.max_stake must be at least stake"
            )
    if martingale.amounts:
        if abs(float(martingale.amounts[0]) - float(stake)) > 1e-9:
            raise SettingsError(
                f"accounts.{name}.martingale.amounts.level_1 must equal stake"
            )
    if martingale.enabled:
        payout_cap = float(min_payout) / 100.0
        if payout is not None:
            payout_cap = min(payout_cap, float(payout))
        if float(martingale.payout_rate) > payout_cap + 1e-9:
            raise SettingsError(
                f"accounts.{name}.martingale.payout_rate must not exceed the "
                f"effective payout floor ({payout_cap:.4f})"
            )
    stake_mode_raw = raw.get("stake_mode")
    if stake_mode_raw is not None:
        stake_mode = str(stake_mode_raw).strip().lower()
        if stake_mode not in ("fixed", "martingale", "dynamic"):
            raise SettingsError(
                f"accounts.{name}.stake_mode must be 'fixed', 'martingale', "
                "or 'dynamic'"
            )
    else:
        if dynamic_stake.enabled:
            stake_mode = "dynamic"
        elif martingale.enabled:
            stake_mode = "martingale"
        else:
            stake_mode = "fixed"
    expected_mode = (
        "dynamic"
        if dynamic_stake.enabled
        else "martingale"
        if martingale.enabled
        else "fixed"
    )
    if stake_mode != expected_mode:
        raise SettingsError(
            f"accounts.{name}.stake_mode {stake_mode!r} conflicts with the "
            f"configured martingale/dynamic_stake blocks (expected "
            f"{expected_mode!r})"
        )
    return AccountSettings(
        name=name,
        kind=kind,
        balance_id=balance_id,
        bridge_port=port,
        signal_set=signal_set,
        stake=stake,
        stake_mode=stake_mode,
        max_open_trades=max_open,
        max_open_trades_per_asset=max_per_asset,
        journal_path=storage_path_like(journal_value, root),
        day_ledger_root=storage_path_like(ledger_value, root),
        kill_switch_path=kill_path,
        martingale=martingale,
        dynamic_stake=dynamic_stake,
    )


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


def _read_manual_registry(
    profiles_path: Path, scoring_path: Optional[Path], root: Path
) -> tuple[Optional[str], dict[str, Any], Optional[Path]]:
    """Read the profile registry so the manual signal set resolves its default."""

    try:
        payload = json.loads(profiles_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(f"cannot read manual profiles {profiles_path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise SettingsError("manual profiles registry must be a JSON object")
    profiles = payload.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        raise SettingsError("manual profiles registry requires profiles")
    default_profile = str(
        (payload.get("router") or {}).get("default")
        or payload.get("default_profile")
        or ""
    ).strip() or next(iter(profiles))
    resolved_scoring = scoring_path
    if resolved_scoring is None:
        scoring_value = str(payload.get("scoring_path") or "").strip()
        if scoring_value:
            resolved_scoring = storage_path_like(scoring_value, root)
    return default_profile, dict(payload), resolved_scoring


def _manual_profile_path(
    payload: Mapping[str, Any], profile_id: str, root: Path
) -> Optional[Path]:
    profiles = payload.get("profiles") if isinstance(payload.get("profiles"), Mapping) else {}
    entry = profiles.get(profile_id)
    if not isinstance(entry, Mapping):
        return None
    value = str(entry.get("calibration_path") or "").strip()
    if not value:
        return None
    return storage_path_like(value, root)


def _resolved_signal_settings(
    signal_set: SignalSetSettings,
    lane: AssetSettings,
    root: Path,
) -> SignalSettings:
    if signal_set.engine == "event_driven" and signal_set.mode == "trained":
        manifest = signal_set.packages.get(lane.symbol)
        if signal_set.calibration_path is not None:
            return SignalSettings(
                engine=signal_set.engine,
                calibration_path=signal_set.calibration_path,
                mode="trained",
                payout_floor=signal_set.payout_floor,
                reentry_chain=signal_set.reentry_chain,
                signal_cooldown_seconds=signal_set.signal_cooldown_seconds,
                trained_manifest=manifest,
                signal_set=signal_set.name,
            )
        return SignalSettings(
            engine=signal_set.engine,
            calibration_path=None,
            mode="trained",
            payout_floor=signal_set.payout_floor,
            reentry_chain=signal_set.reentry_chain,
            signal_cooldown_seconds=signal_set.signal_cooldown_seconds,
            trained_manifest=manifest,
            signal_set=signal_set.name,
        )
    if signal_set.engine == "event_driven" and signal_set.mode == "manual":
        profiles_path = signal_set.profiles_path
        if profiles_path is None:
            return SignalSettings(
                engine=signal_set.engine,
                calibration_path=signal_set.calibration_path,
                mode="manual",
                payout_floor=signal_set.payout_floor,
                reentry_chain=signal_set.reentry_chain,
                signal_cooldown_seconds=signal_set.signal_cooldown_seconds,
                signal_set=signal_set.name,
            )
        default_profile, payload, scoring = _read_manual_registry(
            profiles_path, signal_set.scoring_path, root
        )
        chosen = signal_set.active_profile or default_profile
        calibration_path = _manual_profile_path(payload, chosen, root)
        if calibration_path is None:
            calibration_path = _manual_profile_path(payload, default_profile, root)
        return SignalSettings(
            engine=signal_set.engine,
            calibration_path=calibration_path,
            mode="manual",
            payout_floor=signal_set.payout_floor,
            reentry_chain=signal_set.reentry_chain,
            signal_cooldown_seconds=signal_set.signal_cooldown_seconds,
            manual_profiles_path=profiles_path,
            manual_scoring_path=scoring,
            signal_set=signal_set.name,
        )
    return SignalSettings(
        engine=signal_set.engine,
        calibration_path=signal_set.calibration_path,
        mode=signal_set.mode,
        payout_floor=signal_set.payout_floor,
        reentry_chain=signal_set.reentry_chain,
        signal_cooldown_seconds=signal_set.signal_cooldown_seconds,
        signal_set=signal_set.name,
    )


def _manual_settings_for(
    signal_set: SignalSetSettings,
    root: Path,
) -> ManualSettings:
    if not (
        signal_set.engine == "event_driven"
        and signal_set.mode == "manual"
        and signal_set.profiles_path is not None
    ):
        return ManualSettings(
            enabled=False, profiles_path=Path("config/manual/profiles.json")
        )
    default_profile, payload, _ = _read_manual_registry(
        signal_set.profiles_path, signal_set.scoring_path, root
    )
    auto_route_raw = signal_set.auto_route
    if auto_route_raw is None:
        auto_route_raw = bool(payload.get("auto_route", False))
    hysteresis_raw = signal_set.hysteresis_seconds
    if hysteresis_raw is None:
        router = payload.get("router") if isinstance(payload.get("router"), Mapping) else {}
        hysteresis_raw = router.get("hysteresis_seconds", payload.get("hysteresis_seconds", 300.0))
    active = signal_set.active_profile
    if active is None:
        active = payload.get("active_profile")
        if active is not None and not str(active).strip():
            active = None
    if active is None and not auto_route_raw:
        active = default_profile
    return ManualSettings(
        enabled=True,
        profiles_path=signal_set.profiles_path,
        active_profile=(str(active).strip() if active else None),
        auto_route=bool(auto_route_raw),
        hysteresis_seconds=float(hysteresis_raw),
    )


def load_settings(
    path: str | Path = "settings.json",
    *,
    account: Optional[str] = None,
    repo_root: Optional[Path] = None,
    paper: bool = False,
    signal_only: bool = False,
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

    allowed_top = {
        "schema_version",
        "lanes",
        "signal_sets",
        "accounts",
        "bridge",
        "execution",
        "playbook",
        "storage",
        "telemetry",
        "reporting",
    }
    unknown_top = set(payload) - allowed_top
    if unknown_top:
        raise SettingsError(
            "unknown settings keys: "
            f"{sorted(unknown_top)}; schema 5 uses lanes, signal_sets, accounts"
        )
    schema_version = payload.get("schema_version")
    if schema_version != 5:
        raise SettingsError(
            "settings.schema_version must be 5 (accounts + signal_sets); "
            "old single-account settings files are no longer supported"
        )
    lanes_raw = payload.get("lanes")
    if not isinstance(lanes_raw, list) or not lanes_raw:
        raise SettingsError("settings.lanes must be a non-empty list")
    lanes = [
        _lane_settings(_mapping(entry, "lanes[]"), root) for entry in lanes_raw
    ]
    lane_symbols = tuple(lane.symbol for lane in lanes)

    signal_sets_raw = _mapping(payload.get("signal_sets"), "signal_sets")
    if not signal_sets_raw:
        raise SettingsError("settings.signal_sets must define at least one set")
    signal_sets: dict[str, SignalSetSettings] = {}
    for name, entry in signal_sets_raw.items():
        set_name = str(name).strip()
        if not set_name:
            raise SettingsError("signal set names must be non-empty")
        signal_sets[set_name] = _parse_signal_set(
            set_name, entry, root, lane_symbols
        )

    bridge_raw = _mapping(payload.get("bridge"), "bridge")
    host = str(bridge_raw.get("host", "")).strip()
    if not host:
        raise SettingsError("bridge.host is required")
    bridge_unknown = set(bridge_raw) - {"host"}
    if bridge_unknown:
        raise SettingsError(
            f"unknown bridge keys: {sorted(bridge_unknown)}; bridge ports are "
            "per account (accounts.<name>.bridge_port)"
        )

    execution_raw = _mapping(payload.get("execution"), "execution")
    allowed_execution = {
        "payout",
        "min_payout",
        "settlement_grace_seconds",
        "cooldown_seconds",
        "settlement_timeout_seconds",
        "shutdown_settle_seconds",
        "payout_refresh_seconds",
        "payout_max_age_seconds",
        "kill_switch_path",
    }
    unknown_execution = set(execution_raw) - allowed_execution
    if unknown_execution:
        raise SettingsError(
            "unknown/shared-moved execution keys: "
            f"{sorted(unknown_execution)}; stake, risk modes, balances, "
            "journals and ledgers live under accounts.<name>"
        )
    payout_value = execution_raw.get("payout")
    payout = (
        None
        if payout_value is None
        else _positive_float(payout_value, "execution.payout")
    )
    if payout is not None and payout >= 5.0:
        raise SettingsError("execution.payout must be less than 5.0")
    try:
        min_payout = int(execution_raw.get("min_payout", 85))
    except (TypeError, ValueError) as exc:
        raise SettingsError("execution.min_payout must be an integer percent") from exc
    if not 1 <= min_payout < 100:
        raise SettingsError("execution.min_payout must be between 1 and 99")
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
    payout_refresh = _positive_float(
        execution_raw.get("payout_refresh_seconds", 30.0),
        "execution.payout_refresh_seconds",
        allow_zero=True,
    )
    payout_max_age = _positive_float(
        execution_raw.get("payout_max_age_seconds", 90.0),
        "execution.payout_max_age_seconds",
    )
    kill_switch_value = str(
        execution_raw.get("kill_switch_path", "data/trade/KILL")
    ).strip()
    if not kill_switch_value:
        raise SettingsError("execution.kill_switch_path is required")
    global_kill_switch = storage_path_like(kill_switch_value, root)

    accounts_raw = _mapping(payload.get("accounts"), "accounts")
    if not accounts_raw:
        raise SettingsError("settings.accounts must declare at least one account")
    accounts: dict[str, AccountSettings] = {}
    for name, entry in accounts_raw.items():
        account_name = str(name).strip()
        if not account_name:
            raise SettingsError("account names must be non-empty")
        accounts[account_name] = _parse_account(
            account_name,
            entry,
            root,
            signal_sets,
            payout=payout,
            min_payout=min_payout,
            global_kill_switch=global_kill_switch,
        )
    for name, account_entry in accounts.items():
        if account_entry.max_open_trades > len(lanes):
            raise SettingsError(
                f"accounts.{name}.max_open_trades is "
                f"{account_entry.max_open_trades} but only {len(lanes)} lane(s) "
                "are configured; one position per lane"
            )
    if account is None:
        account_name = next(iter(accounts))
    else:
        account_name = str(account).strip()
        if account_name not in accounts:
            known = ", ".join(accounts)
            raise SettingsError(
                f"unknown account {account_name!r}; known accounts: {known}"
            )
    selected = accounts[account_name]
    selected_set = signal_sets[selected.signal_set]

    resolved_lanes = tuple(
        LaneSettings(
            asset=lane.asset,
            signal=_resolved_signal_settings(selected_set, lane.asset, root),
        )
        for lane in lanes
    )
    primary = resolved_lanes[0]

    # ``--paper`` switches to local settlement; ``--signal-only`` journals
    # without orders while keeping the account's kind/lanes/risk.
    if paper:
        if signal_only:
            raise SettingsError("--paper and --signal-only are mutually exclusive")
        mode = "paper"
    else:
        mode = selected.kind
    demo_only = selected.kind == "demo"
    live_balance_id = selected.balance_id if selected.kind == "live" else None
    demo_balance_id = selected.balance_id if selected.kind == "demo" else None
    live_journal_path = (
        selected.journal_path
        if selected.kind == "live"
        else storage_path_like("data/trade/live-orders.jsonl", root)
    )
    demo_journal_path = (
        selected.journal_path
        if selected.kind == "demo"
        else storage_path_like("data/trade/orders.jsonl", root)
    )
    live_ledger_root = (
        selected.day_ledger_root
        if selected.kind == "live"
        else storage_path_like("data/trade/live-ledger", root)
    )
    # In paper mode the adapter is local, but the journal/balance should still
    # point at the resolved account's records so run metadata names them.
    if mode == "paper":
        if selected.kind == "live":
            live_journal_path = selected.journal_path
            live_ledger_root = selected.day_ledger_root
        else:
            demo_journal_path = selected.journal_path

    playbook = _parse_playbook(payload.get("playbook"), root)
    manual = _manual_settings_for(selected_set, root)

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

    calibration_files: list[Path] = []
    for lane in resolved_lanes:
        signal = lane.signal
        if signal.trained_manifest is not None:
            calibration_files.append(signal.trained_manifest)
        if signal.calibration_path is not None:
            calibration_files.append(signal.calibration_path)
    if resolved_lanes:
        signal = resolved_lanes[0].signal
        if signal.manual_profiles_path is not None:
            calibration_files.append(signal.manual_profiles_path)
        if signal.manual_scoring_path is not None:
            calibration_files.append(signal.manual_scoring_path)

    effective_kill = selected.kill_switch_path or global_kill_switch
    return Settings(
        schema_version=int(schema_version),
        mode=mode,
        asset=primary.asset,
        signal=primary.signal,
        lanes=resolved_lanes,
        bridge=BridgeSettings(host=host, port=selected.bridge_port),
        execution=ExecutionSettings(
            stake=float(selected.stake),
            payout=payout,
            max_open_trades=selected.max_open_trades,
            settlement_grace_seconds=grace,
            cooldown_seconds=cooldown,
            settlement_timeout_seconds=settlement_timeout,
            shutdown_settle_seconds=shutdown_settle,
            min_payout=min_payout,
            demo_only=demo_only,
            kill_switch_path=effective_kill,
            payout_refresh_seconds=payout_refresh,
            payout_max_age_seconds=payout_max_age,
            live_balance_id=live_balance_id,
            live_journal_path=live_journal_path,
            live_ledger_root=live_ledger_root,
            demo_balance_id=demo_balance_id,
            demo_journal_path=demo_journal_path,
            max_open_trades_per_asset=selected.max_open_trades_per_asset,
            martingale=selected.martingale,
            dynamic_stake=selected.dynamic_stake,
            signal_only=bool(signal_only),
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
        account_name=selected.name,
        account_kind=selected.kind,
        signal_set_name=selected.signal_set,
        global_kill_switch_path=global_kill_switch,
        signal_sets=signal_sets,
        accounts=accounts,
        calibration_files=tuple(calibration_files),
    )


def available_accounts(
    path: str | Path = "settings.json", *, repo_root: Optional[Path] = None
) -> Tuple[str, ...]:
    """Return the account names declared by a settings document."""

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    root = root.resolve()
    source = Path(path)
    if not source.is_absolute():
        source = root / source
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SettingsError(f"Cannot read {source}: {exc}") from exc
    accounts = raw.get("accounts") if isinstance(raw, Mapping) else None
    if not isinstance(accounts, Mapping):
        return ()
    return tuple(str(name) for name in accounts)


def storage_path_like(value: str, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


__all__ = [
    "AccountSettings",
    "AssetSettings",
    "BridgeSettings",
    "DynamicStakeSettings",
    "ExecutionSettings",
    "LaneSettings",
    "ManualSettings",
    "MartingaleSettings",
    "PlaybookSettings",
    "ReportingSettings",
    "Settings",
    "SettingsError",
    "SignalSetSettings",
    "SignalSettings",
    "StorageSettings",
    "TelemetrySettings",
    "available_accounts",
    "load_settings",
    "storage_path_like",
]
