"""Persist quoted payout readings to daily JSONL files.

The demo lane re-quotes on a schedule and writes each reading here: one row per
reading, grouped by asset and UTC day, so payout-timed analysis has real data
instead of an assumed constant.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, List, Optional


@dataclass(frozen=True)
class PayoutReading:
    timestamp: float
    asset: str
    payout_rate: float
    is_open: bool = True
    source: str = "live"

    def to_dict(self) -> dict:
        return {
            "timestamp": float(self.timestamp),
            "iso": datetime.fromtimestamp(
                float(self.timestamp), tz=timezone.utc
            ).isoformat(),
            "asset": self.asset,
            "payout_rate": float(self.payout_rate),
            "is_open": bool(self.is_open),
            "source": self.source,
        }


class PayoutLogger:
    """Append payout readings to ``{root}/{asset}/{UTC-day}.jsonl``."""

    def __init__(
        self,
        root: str | Path,
        *,
        source: str = "live",
        dedupe_seconds: float = 60.0,
    ) -> None:
        if dedupe_seconds < 0:
            raise ValueError("dedupe_seconds must be non-negative")
        self.root = Path(root)
        self.source = source
        self.dedupe_seconds = float(dedupe_seconds)
        self._last: dict[str, tuple[float, float]] = {}

    def path_for(self, reading: PayoutReading) -> Path:
        day = datetime.fromtimestamp(
            float(reading.timestamp), tz=timezone.utc
        ).strftime("%Y-%m-%d")
        return self.root / reading.asset / f"{day}.jsonl"

    def record(self, reading: PayoutReading) -> bool:
        """Write one reading. Returns True when a row was written."""

        last = self._last.get(reading.asset)
        if (
            last is not None
            and reading.timestamp - last[0] < self.dedupe_seconds
            and abs(reading.payout_rate - last[1]) < 1e-12
        ):
            return False
        path = self.path_for(reading)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(reading.to_dict(), allow_nan=False) + "\n"
            )
        self._last[reading.asset] = (
            float(reading.timestamp),
            float(reading.payout_rate),
        )
        return True

    def record_many(self, readings: Iterable[PayoutReading]) -> int:
        written = 0
        for reading in readings:
            written += 1 if self.record(reading) else 0
        return written


def read_readings(path: str | Path) -> List[PayoutReading]:
    readings: List[PayoutReading] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            readings.append(
                PayoutReading(
                    timestamp=float(row["timestamp"]),
                    asset=str(row["asset"]),
                    payout_rate=float(row["payout_rate"]),
                    is_open=bool(row.get("is_open", True)),
                    source=str(row.get("source", "live")),
                )
            )
    return readings


def iter_readings(root: str | Path, asset: Optional[str] = None) -> Iterator[PayoutReading]:
    base = Path(root)
    pattern = f"{asset}/*.jsonl" if asset else "*/*.jsonl"
    for path in sorted(base.glob(pattern)):
        for reading in read_readings(path):
            yield reading


__all__ = [
    "PayoutLogger",
    "PayoutReading",
    "iter_readings",
    "read_readings",
]
