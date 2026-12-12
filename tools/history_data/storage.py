"""Storage for fetched broker history: range CSVs, checkpoints, coverage."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

from .dates import format_filename, format_utc, window_for_day
from .models import PROVENANCE_BROKER, FetchResult, Tick

HISTORY_COLUMNS = ("timestamp", "price", "asset", "provenance")


def asset_dir(root: Path | str, asset: str) -> Path:
    """Per-asset history directory."""

    return Path(root) / asset


def range_filename(asset: str, start: int, end: int) -> str:
    return f"{asset}_{format_filename(start)}_{format_filename(end)}_ticks.csv"


def merged_filename(asset: str, start: int, end: int) -> str:
    return f"{asset}_merged_{format_filename(start)}_{format_filename(end)}_ticks.csv"


def range_path(root: Path | str, asset: str, start: int, end: int) -> Path:
    return asset_dir(root, asset) / range_filename(asset, start, end)


def merged_path(root: Path | str, asset: str, start: int, end: int) -> Path:
    return asset_dir(root, asset) / merged_filename(asset, start, end)


def write_history_csv(
    path: Path | str,
    ticks: Sequence[Tick],
    *,
    asset: str,
    provenance: str = PROVENANCE_BROKER,
) -> Path:
    """Write one range file atomically. A crash cannot leave a partial file."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".csv.tmp")
    with temp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(HISTORY_COLUMNS)
        for tick in ticks:
            writer.writerow((tick.timestamp, tick.price, asset, provenance))
        handle.flush()
    temp.replace(path)
    return path


def read_history_csv(path: Path | str) -> list[Tick]:
    path = Path(path)
    ticks: list[Tick] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            try:
                ticks.append(
                    Tick(
                        timestamp=int(float(row["timestamp"])),
                        price=float(row["price"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    return ticks


def checkpoint_path(root: Path | str, asset: str) -> Path:
    return asset_dir(root, asset) / "checkpoint.json"


def load_checkpoint(root: Path | str, asset: str) -> dict:
    path = checkpoint_path(root, asset)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_checkpoint(root: Path | str, asset: str, **fields: object) -> Path:
    path = checkpoint_path(root, asset)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = load_checkpoint(root, asset)
    payload.update({key: value for key, value in fields.items() if value is not None})
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


@dataclass(frozen=True)
class Coverage:
    ticks: int
    first: Optional[int]
    last: Optional[int]
    duplicates: int
    max_gap_seconds: int

    @property
    def span_seconds(self) -> int:
        if self.first is None or self.last is None:
            return 0
        return max(0, self.last - self.first)

    def to_dict(self) -> dict:
        return {
            "ticks": self.ticks,
            "first": self.first,
            "last": self.last,
            "span_seconds": self.span_seconds,
            "duplicates": self.duplicates,
            "max_gap_seconds": self.max_gap_seconds,
        }


def coverage_summary(ticks: Iterable[Tick]) -> Coverage:
    ordered = sorted(ticks)
    if not ordered:
        return Coverage(0, None, None, 0, 0)
    duplicates = 0
    max_gap = 0
    previous: Optional[Tick] = None
    for tick in ordered:
        if previous is not None:
            if (tick.timestamp, tick.price) == (previous.timestamp, previous.price):
                duplicates += 1
            else:
                max_gap = max(max_gap, tick.timestamp - previous.timestamp)
        previous = tick
    return Coverage(
        ticks=len(ordered),
        first=ordered[0].timestamp,
        last=ordered[-1].timestamp,
        duplicates=duplicates,
        max_gap_seconds=max_gap,
    )


def session_manifest_path(root: Path | str, asset: str, start: int, end: int) -> Path:
    return asset_dir(root, asset) / "sessions" / f"{format_filename(start)}_{format_filename(end)}.json"


def write_session_manifest(
    path: Path | str,
    result: FetchResult,
    *,
    page_size: int,
    pace_seconds: float,
    window: str,
    extra: Optional[Mapping[str, object]] = None,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "asset": result.asset,
        "requested_start": result.requested_start,
        "requested_start_utc": format_utc(result.requested_start),
        "requested_end": result.requested_end,
        "requested_end_utc": format_utc(result.requested_end),
        "page_size": page_size,
        "pace_seconds": pace_seconds,
        "session_window": window,
        "result": result.to_dict(),
        "coverage": coverage_summary(result.ticks).to_dict(),
    }
    if extra:
        payload.update(dict(extra))
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    return path


def iter_range_files(root: Path | str, asset: str) -> list[Path]:
    """Source range files only. Derived merged files are excluded, so reading
    the corpus can never double-count."""

    return sorted(
        path
        for path in asset_dir(root, asset).glob(f"{asset}_*_ticks.csv")
        if "_merged_" not in path.name
    )


def merge_history_files(
    root: Path | str,
    asset: str,
    start: int,
    end: int,
    *,
    output_path: Optional[Path] = None,
) -> tuple[Path, int]:
    """Merge every range file overlapping ``[start, end)``, deduped and sorted."""

    merged: dict[tuple[int, float], Tick] = {}
    for path in iter_range_files(root, asset):
        for tick in read_history_csv(path):
            if start <= tick.timestamp < end:
                merged[(tick.timestamp, tick.price)] = tick

    ticks = sorted(merged.values())
    target = output_path or merged_path(root, asset, start, end)
    write_history_csv(target, ticks, asset=asset)
    return target, len(ticks)


def split_history_by_day(
    root: Path | str,
    asset: str,
    start: int,
    end: int,
    *,
    destination: Optional[Path] = None,
) -> list[dict]:
    """Write one CSV per UTC day. Returns a row per written day."""

    buckets: dict[int, list[Tick]] = {}
    for path in iter_range_files(root, asset):
        for tick in read_history_csv(path):
            if start <= tick.timestamp < end:
                day_start, _ = window_for_day(tick.timestamp)
                buckets.setdefault(day_start, []).append(tick)

    target_dir = Path(destination) if destination else asset_dir(root, asset) / "sessions"
    target_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    for day_start in sorted(buckets):
        ticks = sorted(buckets[day_start])
        path = target_dir / f"{asset}_{format_filename(day_start)}_ticks.csv"
        write_history_csv(path, ticks, asset=asset)
        rows.append(
            {
                "day": format_utc(day_start)[:10],
                "ticks": len(ticks),
                "path": str(path),
            }
        )
    return rows


def describe_history(root: Path | str, asset: str) -> list[str]:
    """Human-readable coverage for one asset."""

    directory = asset_dir(root, asset)
    checkpoint = load_checkpoint(root, asset)
    files = iter_range_files(root, asset)
    ticks: list[Tick] = []
    for path in files:
        ticks.extend(read_history_csv(path))
    coverage = coverage_summary(ticks)

    lines = [
        f"asset      : {asset}",
        f"files      : {len(files)}",
        f"rows       : {coverage.ticks}",
        f"first      : {format_utc(coverage.first) if coverage.first else '-'}",
        f"last       : {format_utc(coverage.last) if coverage.last else '-'}",
        f"duplicates : {coverage.duplicates}",
    ]
    if checkpoint.get("last_successful_anchor"):
        lines.append(
            "checkpoint : " + format_utc(int(checkpoint["last_successful_anchor"]))
        )
    if checkpoint.get("earliest_available"):
        lines.append(
            "retention  : " + format_utc(int(checkpoint["earliest_available"]))
        )
    if checkpoint.get("last_error"):
        lines.append("last_error : " + str(checkpoint["last_error"]))
    if not directory.is_dir():
        lines.append("note       : asset directory does not exist yet")
    return lines
