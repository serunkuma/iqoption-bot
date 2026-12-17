"""Append-only live tick corpus.

The run journal keeps ticks for one run; this store is the canonical training
corpus. One CSV per asset per UTC day, with a local receipt timestamp, the
normalized price, and ``provenance=live``. Derived ticks never enter this store.
"""

from __future__ import annotations

import csv
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, TextIO

from engines.contracts import TickData
from engines.data.candles import CandleSnapshot, PriceTick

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

    def __init__(
        self,
        root: Path | str,
        asset: str,
        *,
        lease: Optional[Any] = None,
        write_enabled: bool = True,
    ) -> None:
        if not asset:
            raise ValueError("TickStore asset is required")
        self.root = Path(root)
        self.asset = str(asset)
        self.lease = lease
        self.write_enabled = bool(write_enabled)
        self.directory = self.root / _safe_asset(self.asset)
        self._day: Optional[str] = None
        self._handle: Optional[TextIO] = None
        self._writer: Optional[csv.writer] = None
        self._last: Optional[tuple[int, float, float, float]] = None
        self.written = 0
        self.skipped = 0

    def record(self, tick: TickData) -> bool:
        """Append one normalized tick. Returns True when a row was written."""

        if not self.write_enabled:
            self.skipped += 1
            return False
        if self.lease is not None and not bool(
            getattr(self.lease, "is_leader", False)
        ):
            self.skipped += 1
            return False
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



def recent_live_candles(
    root: Path | str,
    asset: str,
    *,
    now: Optional[float] = None,
    count: int = 8,
    size: int = 60,
) -> list[CandleSnapshot]:
    """Build recent completed live candles from the tick store for warm-start.

    Only *completed* one-minute buckets from stored live ticks of the same asset
    are used.  The selected buckets must be contiguous and end immediately
    before the current UTC minute; otherwise an empty list is returned and the
    normal live warm-up path applies.  This is a resume of recorded live ticks,
    not synthetic or replayed history.
    """
    if count < 1 or size < 1:
        return []
    moment = time.time() if now is None else float(now)
    bucket_now = int(moment // size) * size
    wanted = [bucket_now - size * (count - offset) for offset in range(count)]
    wanted_set = set(wanted)
    day = datetime.fromtimestamp(moment, tz=timezone.utc).date()
    directory = Path(root) / _safe_asset(asset)
    if not directory.is_dir():
        return []
    buckets: dict[int, list[PriceTick]] = {bucket: [] for bucket in wanted}
    # Read today's and enough prior days to cover a midnight boundary.
    days = [day]
    offset = 1
    while len(days) < max(2, (count * size) // 86400 + 2):
        days.append(day - timedelta(days=offset))
        offset += 1
    for candidate_day in reversed(days):
        path = directory / f"{candidate_day.isoformat()}.csv"
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    try:
                        stamp_ms = int(float(row["received_at_ms"]))
                        price = float(row["price"])
                        sequence = int(float(row.get("sequence", 0) or 0))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if stamp_ms <= 0 or stamp_ms > int((moment + 1.0) * 1000):
                        continue
                    stamp = stamp_ms / 1000.0
                    bucket = int(stamp // size) * size
                    if bucket not in wanted_set:
                        continue
                    if not math.isfinite(price) or price <= 0:
                        continue
                    buckets[bucket].append(PriceTick(timestamp=stamp, price=price, sequence=sequence))
        except OSError:
            continue
    candles: list[CandleSnapshot] = []
    for bucket in wanted:
        ticks = sorted(buckets.get(bucket) or [], key=lambda item: (item.timestamp, item.sequence))
        if not ticks:
            return []
        prices = [tick.price for tick in ticks]
        candles.append(
            CandleSnapshot(
                start_timestamp=float(bucket),
                open=prices[0],
                high=max(prices),
                low=min(prices),
                close=prices[-1],
                tick_count=len(ticks),
                ticks=tuple(ticks),
                source="live",
            )
        )
    return candles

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
    "recent_live_candles",
]
