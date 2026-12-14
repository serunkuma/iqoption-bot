"""Persistent UTC-day record of live settlements.

The live lane has no loss cap by explicit owner decision. This ledger is the
record that decision depends on: every settled real trade is folded into one
file per UTC day, so a restart cannot erase what happened and the daily numbers
survive the process.

It is write-only bookkeeping. It never blocks an order and never sizes one.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

LEDGER_SCHEMA_VERSION = 1


def utc_day(timestamp: Optional[float] = None) -> str:
    moment = (
        datetime.now(timezone.utc)
        if timestamp is None
        else datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
    )
    return moment.strftime("%Y-%m-%d")


def _empty(day: str, stake: Optional[float]) -> Dict[str, Any]:
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "day": day,
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "net_pnl": 0.0,
        "stake": stake,
        "by_asset": {},
        "updated_at": None,
        "last_trade_id": None,
    }


def _empty_asset(stake: Optional[float]) -> Dict[str, Any]:
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "net_pnl": 0.0,
        "stake": stake,
        "last_trade_id": None,
    }


def _fold(target: Dict[str, Any], outcome: str, profit: float, trade_id: str) -> None:
    target["trades"] = int(target.get("trades", 0)) + 1
    label = str(outcome or "").lower()
    if label == "win":
        target["wins"] = int(target.get("wins", 0)) + 1
    elif label in ("loose", "loss"):
        target["losses"] = int(target.get("losses", 0)) + 1
    else:
        target["draws"] = int(target.get("draws", 0)) + 1
    try:
        target["net_pnl"] = round(float(target.get("net_pnl", 0.0)) + float(profit), 6)
    except (TypeError, ValueError):
        pass
    target["last_trade_id"] = trade_id


class LiveDayLedger:
    """Fold live settlements into ``{root}/{UTC-day}.json``."""

    def __init__(self, root: Path | str, *, stake: Optional[float] = None) -> None:
        self.root = Path(root)
        self.stake = float(stake) if stake is not None else None

    def path_for(self, day: Optional[str] = None) -> Path:
        return self.root / f"{day or utc_day()}.json"

    def load(self, day: Optional[str] = None) -> Dict[str, Any]:
        target = self.path_for(day)
        if not target.is_file():
            return _empty(target.stem, self.stake)
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _empty(target.stem, self.stake)
        if not isinstance(payload, dict):
            return _empty(target.stem, self.stake)
        base = _empty(target.stem, self.stake)
        base.update(payload)
        return base

    def record(
        self,
        *,
        trade_id: str,
        outcome: str,
        profit: float,
        stake: Optional[float] = None,
        at: Optional[float] = None,
        asset: Optional[str] = None,
    ) -> Dict[str, Any]:
        day = utc_day(at)
        payload = self.load(day)
        _fold(payload, outcome, profit, trade_id)
        if stake is not None:
            payload["stake"] = float(stake)
        if asset:
            by_asset = payload.get("by_asset")
            if not isinstance(by_asset, dict):
                by_asset = {}
            bucket = by_asset.get(asset)
            if not isinstance(bucket, dict):
                bucket = _empty_asset(stake)
            _fold(bucket, outcome, profit, trade_id)
            if stake is not None:
                bucket["stake"] = float(stake)
            by_asset[asset] = bucket
            payload["by_asset"] = by_asset
        payload["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._write(self.path_for(day), payload)
        return payload

    def snapshot(self, day: Optional[str] = None) -> Dict[str, Any]:
        return self.load(day)

    def _write(self, target: Path, payload: Dict[str, Any]) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, target)


__all__ = ["LEDGER_SCHEMA_VERSION", "LiveDayLedger", "utc_day"]
