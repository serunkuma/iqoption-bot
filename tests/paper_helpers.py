"""Shared helpers for IQ paper runtime tests."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from settings import Settings, load_settings
from engines.contracts import Signal


def _existing_calibration_mode(root: Path, value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "manual"
    if isinstance(payload, dict) and payload.get("mode") in ("manual", "trained"):
        return str(payload["mode"])
    return "manual"


def write_settings(
    root: Path,
    *,
    active_id: Any = 1,
    payout: Any = 0.86,
    mode: str = "paper",
    engine: str = "cycle_driven",
    calibration_path: str = "config/test_event.json",
    **overrides: Any,
) -> Settings:
    asset_override = dict(overrides.pop("asset", {}) or {})
    signal_override = dict(overrides.pop("signal", {}) or {})
    execution = dict(overrides.pop("execution", {}) or {})
    bridge = dict(overrides.pop("bridge", {}) or {})
    manual = dict(overrides.pop("manual", {}) or {})
    playbook = overrides.pop("playbook", None)
    reporting = overrides.pop(
        "reporting", {"enabled": False, "markdown": False, "html": False}
    )
    telemetry = overrides.pop("telemetry", {"heartbeat_seconds": 5.0})
    storage_override = dict(overrides.pop("storage", {}) or {})
    storage = {
        "data_root": "data",
        "run_root": "data/runs",
        "ledger_root": "data/event_ledger",
        "model_root": "data/signal_models",
        "manifest_root": "data/models",
    }
    storage.update(storage_override)

    symbol = str(asset_override.get("symbol", "BTCUSD_otc"))
    display_name = str(asset_override.get("display_name", "BTC/USD OTC"))
    lane_active_id = asset_override.get("active_id", active_id)
    lane: dict[str, Any] = {
        "symbol": symbol,
        "active_id": lane_active_id,
        "display_name": display_name,
    }
    for key in ("min_tick_size", "pip_size", "schedule"):
        if asset_override.get(key) is not None:
            lane[key] = asset_override[key]

    signal_engine = str(signal_override.get("engine", engine))
    signal_calibration = str(
        signal_override.get("calibration_path", calibration_path)
    )
    manual_enabled = bool(manual.get("enabled", False))
    signal_sets: dict[str, Any] = {}
    accounts_signal_set = "test"
    if manual_enabled:
        profiles = dict(manual.get("profiles") or {})
        if not profiles:
            profile_path = str(
                manual.get("profile_path")
                or manual.get("calibration_path")
                or "config/manual/XAUUSD_op/balanced.json"
            )
            profiles = {symbol: profile_path}
        signal_sets["manual"] = {
            "engine": "event_driven",
            "mode": "manual",
            "profiles": profiles,
        }
        accounts_signal_set = "manual"
    else:
        if signal_engine == "event_driven":
            signal_mode = _existing_calibration_mode(root, signal_calibration)
        else:
            signal_mode = "rule"
        signal_sets["test"] = {
            "engine": signal_engine,
            "mode": signal_mode,
            "calibration_path": signal_calibration,
        }
        if signal_mode == "trained":
            signal_sets["test"]["risk_profiles"] = {
                symbol: str(
                    Path(__file__).resolve().parents[1]
                    / "config"
                    / "risk"
                    / "XAUUSD_op"
                    / "risk-v1.json"
                )
            }
        if signal_override.get("reentry_chain") is not None:
            signal_sets["test"]["reentry_chain"] = signal_override["reentry_chain"]
        if signal_override.get("signal_cooldown_seconds") is not None:
            signal_sets["test"]["signal_cooldown_seconds"] = signal_override[
                "signal_cooldown_seconds"
            ]

    kind = "live" if mode == "live" else "demo"
    stake = float(execution.pop("stake", 1.0))
    martingale = execution.pop("martingale", None)
    dynamic_stake = execution.pop("dynamic_stake", None)
    if mode == "live":
        balance_id = execution.pop("live_balance_id", None)
    else:
        balance_id = execution.pop("demo_balance_id", 108121381)
    if balance_id is None and kind == "live":
        # Let the account parser fail closed: a live account must pin a balance.
        balance_id = None
    live_journal = execution.pop(
        "live_journal_path", "data/trade/live-orders.jsonl"
    )
    demo_journal = execution.pop("demo_journal_path", "data/trade/orders.jsonl")
    live_ledger = execution.pop("live_ledger_root", "data/trade/live-ledger")
    signal_only = bool(execution.pop("signal_only", False))
    max_open = execution.pop("max_open_trades", 1)
    max_per_asset = execution.pop("max_open_trades_per_asset", 1)
    demo_only = execution.pop("demo_only", None)
    if mode == "paper":
        payout_for_doc = payout
    else:
        payout_for_doc = payout
    top_execution: dict[str, Any] = {
        "payout": payout_for_doc,
        "min_payout": execution.pop("min_payout", 86),
        "settlement_grace_seconds": execution.pop("settlement_grace_seconds", 5.0),
        "cooldown_seconds": execution.pop("cooldown_seconds", 0.0),
        "settlement_timeout_seconds": execution.pop("settlement_timeout_seconds", 180.0),
        "shutdown_settle_seconds": execution.pop("shutdown_settle_seconds", 180.0),
        "payout_refresh_seconds": execution.pop("payout_refresh_seconds", 0.0),
        "payout_max_age_seconds": execution.pop("payout_max_age_seconds", 90.0),
        "kill_switch_path": execution.pop(
            "kill_switch_path", str(root / "data" / "trade" / "KILL")
        ),
    }
    # Any remaining execution keys are rejected by the schema; surface them.
    top_execution.update(execution)
    account: dict[str, Any] = {
        "kind": kind,
        "balance_id": balance_id,
        "bridge_port": int(bridge.get("port", 8766)),
        "signal_set": accounts_signal_set,
        "stake": stake,
        "max_open_trades": max_open,
        "max_open_trades_per_asset": max_per_asset,
    }
    if kind == "live":
        account["journal_path"] = live_journal
        account["day_ledger_root"] = live_ledger
    else:
        account["journal_path"] = demo_journal
        account["day_ledger_root"] = "data/trade/demo-ledger"
    if martingale is not None:
        account["martingale"] = martingale
    if dynamic_stake is not None:
        account["dynamic_stake"] = dynamic_stake
    payload: dict[str, Any] = {
        "schema_version": 5,
        "lanes": [lane],
        "signal_sets": signal_sets,
        "accounts": {"test": account},
        "bridge": {"host": str(bridge.get("host", "127.0.0.1"))},
        "execution": top_execution,
        "storage": storage,
        "telemetry": telemetry,
        "reporting": reporting,
    }
    if playbook is not None:
        payload["playbook"] = playbook
    path = root / "settings.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    settings = load_settings(
        path,
        account="test",
        repo_root=root,
        paper=(mode == "paper"),
        signal_only=False,
    )
    if signal_only:
        settings = replace(
            settings,
            execution=replace(settings.execution, signal_only=True),
        )
    return settings


def make_signal(
    *,
    direction: str = "CALL",
    entry_price: float = 100.0,
    duration_seconds: int = 60,
    signal_expires_at: float = 0.0,
    **overrides: Any,
) -> Signal:
    values = {
        "direction": direction,
        "asset": "BTCUSD_otc",
        "entry_price": entry_price,
        "duration_seconds": duration_seconds,
        "confidence": 0.7,
        "probability": 0.7,
        "risk_score": 0.3,
        "risk_adjusted_edge": 0.2,
        "setup_type": "CALL_CONTINUATION",
        "trigger_context": "test",
        "signal_valid_for_seconds": 8,
        "signal_expires_at": signal_expires_at,
        "trade_type": "continuation",
    }
    values.update(overrides)
    return Signal(**values)
