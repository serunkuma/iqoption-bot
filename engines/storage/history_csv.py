"""Read stored broker candles for warm-up seeding.

Candles are canonical in ``data/history``; this reader returns the most recent
contiguous minute bars as ``CandleSnapshot`` values with ``source=broker_seed``
and no ticks. It never fabricates a tick distribution.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import List, Optional

from engines.data.candles import CandleSnapshot


def safe_asset_name(asset: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(asset)).strip().rstrip(".")
    return cleaned or "asset"


def candles_path(root: Path | str, asset: str, size: int = 60) -> Path:
    return Path(root) / safe_asset_name(asset) / f"candles-{int(size)}s.csv"


def read_candles(
    path: Path | str,
    *,
    size: int = 60,
    limit: Optional[int] = 75,
) -> List[CandleSnapshot]:
    path = Path(path)
    if not path.is_file() or (limit is not None and limit <= 0):
        return []
    candles: List[CandleSnapshot] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                if int(float(row.get("size", size))) != int(size):
                    continue
                candles.append(
                    CandleSnapshot(
                        start_timestamp=float(row["start"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        tick_count=0,
                        ticks=(),
                        source="broker_seed",
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    candles.sort(key=lambda candle: candle.start_timestamp)
    deduped: List[CandleSnapshot] = []
    for candle in candles:
        if deduped and candle.start_timestamp == deduped[-1].start_timestamp:
            continue
        deduped.append(candle)
    return deduped if limit is None else deduped[-int(limit):]


__all__ = ["candles_path", "read_candles", "safe_asset_name"]
