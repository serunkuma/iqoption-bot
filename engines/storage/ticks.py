"""Append-only live tick corpus.

The run journal keeps ticks for one run; this store is the canonical training
corpus. One CSV per asset per UTC day, with a local receipt timestamp, the
normalized price, and ``provenance=live``. Derived ticks never enter this store.
"""

from __future__ import annotations

import csv
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, TextIO

from engines.contracts import TickData

TICK_COLUMNS = (
    "received_at_ms",
    "price",
    "bid",
    "ask",
    "sequence",
    "provenance",
)
PROVENANCE_LIVE = "live"


def _safe_asset(asset: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(asset)).strip().rstrip(".")
    return cleaned or "asset"


class TickStore:
    """Write normalized live ticks to ``{root}/{asset}/{UTC-day}.csv``."""

    def __init__(self, root: Path | str, asset: str) -> None:
        if not asset:
            raise ValueError("TickStore asset is required")
        self.root = Path(root)
        self.asset = str(asset)
        self.directory = self.root / _safe_asset(self.asset)
        self._day: Optional[str] = None
        self._handle: Optional[TextIO] = None
        self._writer: Optional[csv.writer] = None
        self._last: Optional[tuple[int, float, float, float]] = None
        self.written = 0
        self.skipped = 0

    def record(self, tick: TickData) -> bool:
        """Append one normalized tick. Returns True when a row was written."""

        received_at_ms = int(tick.timestamp_ms)
        if received_at_ms <= 0 or tick.current_price <= 0:
            self.skipped += 1
            return False
        price = float(tick.current_price)
        bid = float(tick.bid or price)
        ask = float(tick.ask or price)
        fingerprint = (received_at_ms, price, bid, ask)
        if self._last == fingerprint:
            self.skipped += 1
            return False
        day = datetime.fromtimestamp(
            received_at_ms / 1000.0, tz=timezone.utc
        ).strftime("%Y-%m-%d")
        if day != self._day:
            self._open(day)
        assert self._writer is not None
        self._writer.writerow(
            (received_at_ms, price, bid, ask, int(tick.sequence), PROVENANCE_LIVE)
        )
        self._last = fingerprint
        self.written += 1
        return True

    def flush(self) -> None:
        if self._handle is not None:
            self._handle.flush()
            os.fsync(self._handle.fileno())

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self.flush()
        finally:
            self._handle.close()
            self._handle = None
            self._writer = None

    def _open(self, day: str) -> None:
        self.close()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{day}.csv"
        fresh = not path.exists() or path.stat().st_size == 0
        self._handle = path.open("a", encoding="utf-8", newline="")
        self._writer = csv.writer(self._handle, lineterminator="\n")
        if fresh:
            self._writer.writerow(TICK_COLUMNS)
        self._day = day

    def path_for(self, day: str) -> Path:
        return self.directory / f"{day}.csv"


def describe_ticks(root: Path | str) -> list[str]:
    base = Path(root)
    if not base.is_dir():
        return [f"live ticks : none at {base}"]
    lines = [f"live ticks : {base}"]
    for asset_dir in sorted(path for path in base.iterdir() if path.is_dir()):
        files = sorted(asset_dir.glob("*.csv"))
        rows = 0
        for path in files:
            with path.open("r", encoding="utf-8") as handle:
                rows += max(0, sum(1 for _ in handle) - 1)
        lines.append(
            f"  {asset_dir.name:<20} files={len(files):>3} rows={rows:>8}"
        )
    return lines


__all__ = [
    "TickStore",
    "TICK_COLUMNS",
    "PROVENANCE_LIVE",
    "describe_ticks",
]
