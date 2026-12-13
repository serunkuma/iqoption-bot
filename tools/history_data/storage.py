"""Candle and derived-tick storage.

Candles are the canonical artifact: everything else can be rebuilt from them.
Derived ticks are a compatibility view produced by :func:`derive_ticks`.

Both are written atomically and merged with what is already on disk, so running
harvest twice cannot duplicate rows.
"""

from __future__ import annotations

import csv
import os
from pathlib import Path
from typing import Iterable, Optional

from .dates import format_utc
from .models import (
    CANDLE_COLUMNS,
    DERIVED_COLUMNS,
    Candle,
    DerivedTick,
)


#: Characters Windows forbids in a path segment.
INVALID_PATH_CHARS = frozenset('<>:"/\\|?*')


def safe_name(asset: str) -> str:
    """Filesystem-safe folder name for an asset.

    Broker names can contain ``:`` (``US2000:N``), which Windows rejects. The
    directory is sanitised; the rows keep the real name.
    """

    cleaned = "".join(
        "_" if (char in INVALID_PATH_CHARS or ord(char) < 32) else char
        for char in str(asset)
    )
    cleaned = cleaned.strip().rstrip(".")
    return cleaned or "asset"


def asset_dir(root: Path | str, asset: str) -> Path:
    return Path(root) / safe_name(asset)


def candles_path(root: Path | str, asset: str, size: int) -> Path:
    return asset_dir(root, asset) / f"candles-{int(size)}s.csv"


def derived_path(root: Path | str, asset: str) -> Path:
    return asset_dir(root, asset) / "derived-ticks.csv"


def _atomic_write(path: Path, header: Iterable[str], rows: Iterable[Iterable[object]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow(row)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
    return path


def read_candles(path: Path | str) -> list[Candle]:
    path = Path(path)
    if not path.is_file():
        return []
    candles: list[Candle] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                candles.append(
                    Candle(
                        asset=row["asset"],
                        size=int(row["size"]),
                        start=int(row["start"]),
                        end=int(row["end"]),
                        open=float(row["open"]),
                        high=float(row["high"]),
                        low=float(row["low"]),
                        close=float(row["close"]),
                        volume=float(row.get("volume") or 0.0),
                        candle_id=row.get("candle_id") or None,
                        provenance=row.get("provenance") or "broker_seed",
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return candles


def write_candles(path: Path | str, candles: Iterable[Candle]) -> tuple[Path, int]:
    """Merge ``candles`` into ``path``. Returns ``(path, total_rows)``."""

    path = Path(path)
    merged: dict[tuple[int, int], Candle] = {
        (candle.start, candle.size): candle for candle in read_candles(path)
    }
    for candle in candles:
        merged[(candle.start, candle.size)] = candle
    ordered = sorted(merged.values(), key=lambda candle: (candle.start, candle.size))
    _atomic_write(
        path,
        CANDLE_COLUMNS,
        (candle.as_csv_row() for candle in ordered),
    )
    return path, len(ordered)


def read_derived(path: Path | str) -> list[DerivedTick]:
    path = Path(path)
    if not path.is_file():
        return []
    ticks: list[DerivedTick] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                ticks.append(
                    DerivedTick(
                        timestamp_ms=int(row["timestamp_ms"]),
                        price=float(row["price"]),
                        asset=row.get("asset", ""),
                        size=int(row.get("size") or 0),
                        candle_start=int(row.get("candle_start") or 0),
                        expansion=row.get("expansion") or "",
                        provenance=row.get("provenance") or "candle_derived",
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return ticks


def write_derived(path: Path | str, ticks: Iterable[DerivedTick]) -> tuple[Path, int]:
    """Merge ``ticks`` into ``path``. Returns ``(path, total_rows)``."""

    path = Path(path)
    merged: dict[tuple[int, float], DerivedTick] = {
        (tick.timestamp_ms, tick.price): tick for tick in read_derived(path)
    }
    for tick in ticks:
        merged[(tick.timestamp_ms, tick.price)] = tick
    ordered = sorted(merged.values())
    _atomic_write(
        path,
        DERIVED_COLUMNS,
        (tick.as_csv_row() for tick in ordered),
    )
    return path, len(ordered)


def _candle_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("candles-*s.csv"))


def describe(root: Path | str) -> list[str]:
    """Summarise everything stored under ``root``."""

    root = Path(root)
    lines: list[str] = [f"history root : {root}"]
    if not root.is_dir():
        lines.append("assets       : none (run `history_data harvest`)")
        return lines

    asset_dirs = sorted(path for path in root.iterdir() if path.is_dir())
    if not asset_dirs:
        lines.append("assets       : none (run `history_data harvest`)")
        return lines

    for directory in asset_dirs:
        files = _candle_files(directory)
        by_file = {path: read_candles(path) for path in files}
        asset_name = next(
            (candle.asset for candles in by_file.values() for candle in candles),
            directory.name,
        )
        lines.append("")
        lines.append(f"asset        : {asset_name}")
        if not files:
            lines.append("  candles    : none")
        for path, candles in by_file.items():
            size = path.stem.replace("candles-", "").replace("s", "")
            if candles:
                first = min(candle.start for candle in candles)
                last = max(candle.start for candle in candles)
                span = last - first + int(size)
                lines.append(
                    f"  candles    : {size}s  count={len(candles)}  "
                    f"{format_utc(first)} -> {format_utc(last)}  span={span // 3600}h"
                )
            else:
                lines.append(f"  candles    : {size}s  empty")
        derived = read_derived(derived_path(root, directory.name))
        if derived:
            first_ms = derived[0].timestamp_ms
            last_ms = derived[-1].timestamp_ms
            lines.append(
                f"  derived    : {len(derived)} ticks  "
                f"{format_utc(first_ms // 1000)} -> {format_utc(last_ms // 1000)}"
            )
        else:
            lines.append("  derived    : none")
    return lines


def coverage(root: Path | str, asset: str, size: int) -> Optional[tuple[int, int, int]]:
    """``(count, first_start, last_start)`` for one asset/size, or ``None``."""

    candles = read_candles(candles_path(root, asset, size))
    if not candles:
        return None
    return (
        len(candles),
        min(candle.start for candle in candles),
        max(candle.start for candle in candles),
    )


def oldest_stored_id(root: Path | str, asset: str, size: int) -> Optional[int]:
    """Smallest broker candle id already stored for one asset/size."""

    ids = []
    for candle in read_candles(candles_path(root, asset, size)):
        try:
            ids.append(int(candle.candle_id))
        except (TypeError, ValueError):
            continue
    return min(ids) if ids else None
