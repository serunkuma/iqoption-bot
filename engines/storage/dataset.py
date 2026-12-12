"""Append-only CSV capture of accepted ticks.

The store answers one question: *what has this asset actually done?* It is
deliberately separate from run journals, because a run is a session and a
dataset is an asset's history.

Layout::

    data/history/{asset}/{YYYY-MM-DD}/part-0000.csv

Rules:

1. Append-only. A part is written once and never rewritten.
2. Each part carries a header row exactly once.
3. A part is written to ``.tmp``, flushed and fsynced, then renamed, so a crash
   can never expose a partial part.
4. Duplicate ``(run_id, sequence)`` pairs are skipped; repeated accepted events
   with distinct sequence identities are preserved.
5. ``provenance`` says where the row came from: ``live`` or ``broker_seed``.
"""

from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

SCHEMA_VERSION = 1

#: Column order for every part. Kept short and readable for manual inspection.
CAPTURE_COLUMNS = (
    "timestamp_ms",
    "price",
    "sequence",
    "asset",
    "active_id",
    "provenance",
    "run_id",
    "schema_version",
)

PART_PREFIX = "part-"
PART_SUFFIX = ".csv"
TEMP_SUFFIX = ".csv.tmp"

PROVENANCE_LIVE = "live"
PROVENANCE_BROKER = "broker_seed"


class DatasetError(ValueError):
    """A capture row or configuration that cannot be written."""


def utc_date(timestamp_ms: int) -> str:
    """Return the UTC ``YYYY-MM-DD`` partition for an epoch-millisecond stamp."""

    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )


@dataclass(frozen=True)
class CaptureRow:
    timestamp_ms: int
    price: float
    sequence: int
    asset: str
    active_id: str
    provenance: str = PROVENANCE_LIVE
    run_id: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp_ms, int) or self.timestamp_ms <= 0:
            raise DatasetError("timestamp_ms must be a positive integer")
        if not isinstance(self.price, (int, float)) or self.price <= 0:
            raise DatasetError("price must be positive")
        if not isinstance(self.sequence, int) or self.sequence <= 0:
            raise DatasetError("sequence must be a positive integer")
        if not self.asset:
            raise DatasetError("asset is required")
        if self.provenance not in (PROVENANCE_LIVE, PROVENANCE_BROKER):
            raise DatasetError(f"unknown provenance: {self.provenance!r}")

    @property
    def date(self) -> str:
        return utc_date(self.timestamp_ms)

    def as_csv_row(self) -> tuple[Any, ...]:
        return (
            self.timestamp_ms,
            self.price,
            self.sequence,
            self.asset,
            self.active_id,
            self.provenance,
            self.run_id,
            self.schema_version,
        )

    def as_dict(self) -> dict[str, Any]:
        return dict(zip(CAPTURE_COLUMNS, self.as_csv_row()))


@dataclass(frozen=True)
class PartInfo:
    path: Path
    date: str
    rows: int
    first_timestamp_ms: Optional[int]
    last_timestamp_ms: Optional[int]


@dataclass(frozen=True)
class DatasetStatus:
    parts: int
    rows: int
    assets: Mapping[str, int]
    first_timestamp_ms: Optional[int]
    last_timestamp_ms: Optional[int]

    def describe(self) -> list[str]:
        span = 0.0
        if self.first_timestamp_ms and self.last_timestamp_ms:
            span = (self.last_timestamp_ms - self.first_timestamp_ms) / 1000.0
        lines = [
            f"parts      : {self.parts}",
            f"rows       : {self.rows}",
            f"span_hours : {span / 3600.0:.2f}",
        ]
        if self.assets:
            for asset, rows in sorted(self.assets.items()):
                lines.append(f"asset      : {asset} rows={rows}")
        else:
            lines.append("asset      : none")
        return lines


def _part_paths(root: Path, asset: str) -> list[Path]:
    return sorted((root / asset).glob(f"*/{PART_PREFIX}*{PART_SUFFIX}"))


def _count_part(path: Path) -> tuple[int, Optional[int], Optional[int]]:
    """Return ``(rows, first_timestamp_ms, last_timestamp_ms)`` for one part."""

    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return 0, None, None
        index = header.index("timestamp_ms") if "timestamp_ms" in header else 0
        rows = 0
        first: Optional[int] = None
        last: Optional[int] = None
        for record in reader:
            if not record:
                continue
            rows += 1
            if first is None:
                try:
                    first = int(record[index])
                except (IndexError, ValueError):
                    first = None
            if first is not None:
                try:
                    last = int(record[index])
                except (IndexError, ValueError):
                    pass
    return rows, first, last


def read_status(root: Path | str) -> DatasetStatus:
    """Summarise every part under ``root`` without mutating anything."""

    root = Path(root)
    parts = 0
    rows = 0
    assets: dict[str, int] = {}
    first: Optional[int] = None
    last: Optional[int] = None
    if not root.is_dir():
        return DatasetStatus(0, 0, {}, None, None)

    for asset_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        asset_rows = 0
        for path in sorted(asset_dir.glob(f"*/{PART_PREFIX}*{PART_SUFFIX}")):
            count, part_first, part_last = _count_part(path)
            parts += 1
            rows += count
            asset_rows += count
            if part_first is not None and (first is None or part_first < first):
                first = part_first
            if part_last is not None and (last is None or part_last > last):
                last = part_last
        if asset_rows:
            assets[asset_dir.name] = asset_rows
    return DatasetStatus(parts, rows, assets, first, last)


@dataclass
class DatasetWriter:
    """Buffer accepted ticks and flush them to atomic CSV parts."""

    root: Path
    asset: str
    run_id: str
    flush_rows: int = 10_000
    flush_seconds: float = 60.0
    provenance: str = PROVENANCE_LIVE
    _buffer: list[CaptureRow] = field(default_factory=list, repr=False)
    _seen: set[tuple[str, int]] = field(default_factory=set, repr=False)
    _duplicates: int = 0
    _written_rows: int = 0
    _parts: list[Path] = field(default_factory=list, repr=False)
    _last_flush: float = field(default_factory=time.monotonic, repr=False)
    _closed: bool = False

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if not self.asset:
            raise DatasetError("asset is required")
        if self.flush_rows < 1:
            raise DatasetError("flush_rows must be at least 1")
        if self.flush_seconds <= 0:
            raise DatasetError("flush_seconds must be positive")
        if self.provenance not in (PROVENANCE_LIVE, PROVENANCE_BROKER):
            raise DatasetError(f"unknown provenance: {self.provenance!r}")

    @property
    def duplicates_skipped(self) -> int:
        return self._duplicates

    @property
    def written_rows(self) -> int:
        return self._written_rows

    @property
    def buffered_rows(self) -> int:
        return len(self._buffer)

    @property
    def parts(self) -> list[Path]:
        return list(self._parts)

    def write(
        self,
        *,
        timestamp_ms: int,
        price: float,
        sequence: int,
        active_id: Any,
    ) -> bool:
        """Buffer one row. Returns ``False`` when the row was a duplicate."""

        if self._closed:
            raise DatasetError("dataset writer is closed")
        key = (self.run_id, int(sequence))
        if key in self._seen:
            self._duplicates += 1
            return False
        row = CaptureRow(
            timestamp_ms=int(timestamp_ms),
            price=float(price),
            sequence=int(sequence),
            asset=self.asset,
            active_id=str(active_id),
            provenance=self.provenance,
            run_id=self.run_id,
        )
        self._seen.add(key)
        self._buffer.append(row)
        if len(self._buffer) >= self.flush_rows:
            self.flush()
        elif time.monotonic() - self._last_flush >= self.flush_seconds:
            self.flush()
        return True

    def flush(self) -> list[Path]:
        """Write every buffered row. Safe to call with an empty buffer."""

        if not self._buffer:
            self._last_flush = time.monotonic()
            return []

        grouped: dict[str, list[CaptureRow]] = {}
        for row in self._buffer:
            grouped.setdefault(row.date, []).append(row)
        self._buffer.clear()
        self._last_flush = time.monotonic()

        written: list[Path] = []
        for date, rows in sorted(grouped.items()):
            path = self._write_part(date, rows)
            self._parts.append(path)
            self._written_rows += len(rows)
            written.append(path)
        return written

    def close(self) -> list[Path]:
        if self._closed:
            return []
        written = self.flush()
        self._closed = True
        return written

    # -- internals ---------------------------------------------------------

    def _next_index(self, directory: Path) -> int:
        highest = -1
        for path in directory.glob(f"{PART_PREFIX}*{PART_SUFFIX}"):
            stem = path.name[len(PART_PREFIX) : -len(PART_SUFFIX)]
            try:
                highest = max(highest, int(stem))
            except ValueError:
                continue
        return highest + 1

    def _write_part(self, date: str, rows: Iterable[CaptureRow]) -> Path:
        directory = self.root / self.asset / date
        directory.mkdir(parents=True, exist_ok=True)
        index = self._next_index(directory)
        final_path = directory / f"{PART_PREFIX}{index:04d}{PART_SUFFIX}"
        temp_path = directory / f"{PART_PREFIX}{index:04d}{TEMP_SUFFIX}"
        materialised = list(rows)

        with temp_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(CAPTURE_COLUMNS)
            for row in materialised:
                writer.writerow(row.as_csv_row())
            handle.flush()
            os.fsync(handle.fileno())

        os.replace(temp_path, final_path)
        self._update_manifest(directory, date, final_path.name, len(materialised))
        return final_path

    def _update_manifest(
        self,
        directory: Path,
        date: str,
        filename: str,
        row_count: int,
    ) -> None:
        """Record the part in the partition manifest. Best effort."""

        manifest_path = directory / "MANIFEST.json"
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "asset": self.asset,
            "date": date,
            "parts": {},
        }
        try:
            if manifest_path.is_file():
                existing = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and isinstance(existing.get("parts"), dict):
                    payload = existing
        except (OSError, json.JSONDecodeError):
            pass

        parts = payload.setdefault("parts", {})
        parts[filename] = {"rows": row_count}
        payload["rows"] = sum(
            int(entry.get("rows", 0))
            for entry in parts.values()
            if isinstance(entry, dict)
        )

        temp_path = manifest_path.with_suffix(".json.tmp")
        try:
            temp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temp_path, manifest_path)
        except OSError:
            # A manifest failure must never lose captured ticks.
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> "DatasetWriter":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def iter_rows(root: Path | str, asset: str | None = None) -> Iterator[dict[str, Any]]:
    """Yield captured rows as dictionaries. Skips temporary files."""

    root = Path(root)
    asset_dirs = [root / asset] if asset else sorted(
        p for p in root.iterdir() if p.is_dir()
    ) if root.is_dir() else []
    for asset_dir in asset_dirs:
        if not asset_dir.is_dir():
            continue
        for path in sorted(asset_dir.glob(f"*/{PART_PREFIX}*{PART_SUFFIX}")):
            with path.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    yield row
