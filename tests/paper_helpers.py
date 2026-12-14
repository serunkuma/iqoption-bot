"""Shared helpers for IQ paper runtime tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from settings import Settings, load_settings
from engines.contracts import Signal


def write_settings(
    root: Path,
    *,
    active_id: Any = 1,
    payout: Any = 0.87,
    mode: str = "paper",
    engine: str = "cycle_driven",
    calibration_path: str = "config/test_event.json",
    **overrides: Any,
) -> Settings:
    payload = {
        "schema_version": 3,
        "mode": mode,
        "asset": {
            "active_id": active_id,
            "symbol": "BTCUSD_otc",
            "display_name": "BTC/USD OTC",
        },
        "signal": {"engine": engine, "calibration_path": calibration_path},
        "bridge": {"host": "127.0.0.1", "port": 8766},
        "execution": {
            "stake": 1.0,
            "payout": payout,
            "max_open_trades": 1,
            "settlement_grace_seconds": 5.0,
            "cooldown_seconds": 0.0,
            "settlement_timeout_seconds": 180.0,
            "shutdown_settle_seconds": 180.0,
            "min_payout": 85,
            "demo_only": True,
            "kill_switch_path": str(root / "data" / "trade" / "KILL"),
            "payout_refresh_seconds": 0.0,
        },
        "storage": {
            "data_root": "data",
            "run_root": "data/runs",
            "ledger_root": "data/event_ledger",
            "chain_root": "data/event_memory",
            "model_root": "data/signal_models",
            "manifest_root": "data/models",
        },
        "telemetry": {"heartbeat_seconds": 5.0},
        "reporting": {"enabled": False, "markdown": False, "html": False},
    }
    for key, value in overrides.items():
        if key in payload and isinstance(payload[key], dict) and isinstance(value, dict):
            payload[key].update(value)
        else:
            payload[key] = value
    path = root / "settings.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return load_settings(path, repo_root=root)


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
